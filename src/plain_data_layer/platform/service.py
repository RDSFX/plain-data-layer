"""Platform service: source versions, dual-entry verify, switch/rollback, run, provenance, manual revision."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from ..agents.config import load_llm_config, save_llm_config, validate_llm_config
from ..agents.prompts import PromptManager
from ..agents.templates import TemplateLibrary
from ..agents.workbench import Workbench
from ..runner.engine import replay, run
from ..runner.packager import export_package_zip, verify_package_manifest
from ..runner.utils import read_json, read_jsonl, sha256_file, utc_now_iso
from .cron import BEIJING, CronScheduler, next_cron
from .singbox import SingBoxManager, make_node_id, next_free_port, parse_proxy_uris
from .store import PlatformStore


def _strip_volatile_clean_fields(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        item = {
            k: v
            for k, v in r.items()
            if k not in ("collected_at", "run_id", "raw_refs", "field_sources")
        }
        out.append(item)
    out.sort(key=lambda x: str(x.get("record_id", "")))
    return out


class PlatformService:
    """Core platform operations adhering strictly to B-stage boundaries (A01-A20)."""

    def __init__(self, project_root: str | Path, data_dir: str | Path | None = None) -> None:
        self.root = Path(project_root).resolve()
        self.data_dir = Path(data_dir).resolve() if data_dir else (self.root / "data")
        self.store = PlatformStore(self.root, self.data_dir)
        self.workbench = Workbench(self.root, self.data_dir)
        self.prompts = PromptManager(self.root)
        self.templates = TemplateLibrary(self.root)
        self.singbox = SingBoxManager(self.data_dir)
        self.llm_config_path = self.root / "config" / "agents" / "llm.yaml"
        self.scheduler = CronScheduler(
            get_schedules=lambda: self.store.read().get("schedules", []),
            on_trigger=self._trigger_schedule,
        )

    # ---------------- Sources & Version Management (A09, A10) ----------------
    def register_package_version(
        self,
        package_dir: str | Path,
        *,
        activate: bool = False,
        dual_verify_report: dict[str, Any] | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        src_pkg = Path(package_dir).resolve()
        check = verify_package_manifest(src_pkg)
        if not check["valid"]:
            raise ValueError(f"Package manifest invalid: {check}")

        manifest = read_json(src_pkg / "manifest.json")
        target = read_json(src_pkg / "target.json")
        source_id = target["source_id"]
        version = manifest["flow_version"]

        dst_pkg = self.store.packages_dir / source_id / version
        if dst_pkg.exists():
            shutil.rmtree(dst_pkg)
        shutil.copytree(src_pkg, dst_pkg)

        ver_entry = {
            "version": version,
            "target_version": target.get("target_version", 1),
            "package_dir": str(dst_pkg),
            "manifest_sha256": sha256_file(dst_pkg / "manifest.json"),
            "required_capabilities": manifest.get("required_capabilities", ["http"]),
            "template_versions": manifest.get("template_versions", {}),
            "dual_verify": dual_verify_report,
            "status": "accepted" if (dual_verify_report is None or dual_verify_report.get("passed")) else "candidate",
            "note": note,
            "registered_at": utc_now_iso(),
        }

        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            src = st["sources"].setdefault(
                source_id,
                {
                    "source_id": source_id,
                    "name": target.get("name") or source_id,
                    "domain": target.get("domain", "recruitment"),
                    "url": target.get("url", ""),
                    "active_version": None,
                    "active_batch_id": None,
                    "versions": {},
                    "version_history": [],
                },
            )
            if target.get("name"):
                src["name"] = target["name"]
            src["domain"] = target.get("domain", src["domain"])
            src["url"] = target.get("url", src["url"])
            src["versions"][version] = ver_entry
            if activate or src["active_version"] is None:
                prev = src["active_version"]
                src["active_version"] = version
                src["version_history"].append(
                    {"action": "activate", "from": prev, "to": version, "at": utc_now_iso(), "note": note}
                )
            return src

        return self.store.mutate(_mut)

    def switch_version(self, source_id: str, target_version: str, *, note: str = "") -> dict[str, Any]:
        """Switch active version (or rollback to older version). Does NOT mutate in-flight batches (A10)."""
        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            src = st["sources"].get(source_id)
            if not src:
                raise KeyError(f"Source not found: {source_id}")
            if target_version not in src["versions"]:
                raise KeyError(f"Version '{target_version}' not found for source '{source_id}'")
            ver = src["versions"][target_version]
            if ver.get("status") != "accepted":
                raise ValueError(f"Version '{target_version}' is not accepted and cannot be activated.")
            prev = src["active_version"]
            src["active_version"] = target_version
            src["version_history"].append(
                {
                    "action": "switch" if prev != target_version else "noop",
                    "from": prev,
                    "to": target_version,
                    "at": utc_now_iso(),
                    "note": note,
                }
            )
            return {
                "source_id": source_id,
                "previous_version": prev,
                "active_version": target_version,
                "in_flight_unaffected": [
                    b for b in st["in_flight"].values() if b.get("source_id") == source_id
                ],
            }

        return self.store.mutate(_mut)

    def export_version(self, source_id: str, version: str | None = None) -> Path:
        st = self.store.read()
        src = st["sources"].get(source_id)
        if not src:
            raise KeyError(f"Source not found: {source_id}")
        ver = version or src["active_version"]
        vinfo = src["versions"][ver]
        zip_path = self.store.exports_dir / f"{source_id}-{ver}.zip"
        return export_package_zip(vinfo["package_dir"], zip_path)

    # ---------------- Execution & Replay (A01, A02, A08, A09, A10) ----------------
    def start_batch_handle(self, source_id: str, version: str | None = None) -> dict[str, Any]:
        """Pin version for an in-flight batch before execution begins (A10 isolation)."""
        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            src = st["sources"].get(source_id)
            if not src:
                raise KeyError(f"Source not found: {source_id}")
            pinned_ver = version or src["active_version"]
            if not pinned_ver or pinned_ver not in src["versions"]:
                raise ValueError(f"No valid version for source '{source_id}'")
            pbid = f"pb_{uuid.uuid4().hex[:10]}"
            handle = {
                "platform_batch_id": pbid,
                "source_id": source_id,
                "pinned_version": pinned_ver,
                "package_dir": src["versions"][pinned_ver]["package_dir"],
                "baseline_batch_id": src.get("active_batch_id"),
                "started_at": utc_now_iso(),
            }
            st["in_flight"][pbid] = handle
            return handle

        return self.store.mutate(_mut)

    def finish_batch_handle(
        self,
        handle: dict[str, Any],
        *,
        run_cfg: dict[str, Any] | None = None,
        mode: str = "run",
        batch_label: str | None = None,
        clean_overrides: dict[str, Any] | None = None,
        check_expected: bool | None = None,
    ) -> dict[str, Any]:
        """Execute a previously pinned batch handle via the unified runner. Zero automatic Agent triggers!"""
        st_snap = self.store.read()
        source_id = handle["source_id"]
        baseline_dir = None
        if handle.get("baseline_batch_id"):
            bmeta = st_snap["batches"].get(handle["baseline_batch_id"])
            if bmeta:
                baseline_dir = bmeta["batch_dir"]

        cfg = dict(run_cfg or {})
        enabled_nodes = [n for n in st_snap.get("nodes", []) if n.get("enabled")]
        if "proxy_url" not in cfg:
            site_json = Path(handle["package_dir"]) / "config" / "site.json"
            if site_json.exists():
                try:
                    sc_data = read_json(site_json)
                    pref_nid = sc_data.get("preferred_proxy_node_id")
                    if pref_nid:
                        for n in enabled_nodes:
                            if n.get("node_id") == pref_nid and (n.get("proxy_url") or n.get("endpoint")):
                                cfg["proxy_url"] = n.get("proxy_url") or n.get("endpoint")
                                break
                except Exception:
                    pass
        if "nodes" not in cfg:
            if enabled_nodes:
                cfg["nodes"] = enabled_nodes
                caps = set()
                for n in enabled_nodes:
                    caps.update(n.get("capabilities", []))
                cfg.setdefault("capabilities", sorted(caps) or ["http"])

        out_dir = self.store.runs_dir / source_id
        result = run(
            package=handle["package_dir"],
            config=cfg,
            output=out_dir,
            mode=mode,
            baseline_dir=baseline_dir,
            platform_batch_id=handle["platform_batch_id"],
            batch_label=batch_label,
            clean_overrides=clean_overrides,
            check_expected=check_expected,
        )
        quality = read_json(Path(result["batch_dir"]) / "quality.json")

        def _commit(st: dict[str, Any]) -> dict[str, Any]:
            st["in_flight"].pop(handle["platform_batch_id"], None)
            batch_rec = {
                **result,
                "pinned_version": handle["pinned_version"],
                "quality_summary": {
                    "exit_code": quality["exit_code"],
                    "gate_decision": quality["gate_decision"],
                    "unique_records": quality["unique_records"],
                    "clean_records": quality["clean_records"],
                    "completed_pages": quality["completed_pages"],
                    "global_coverage": quality["global_coverage"],
                    "reasons": quality["reasons"],
                    "source_missing": quality["source_missing"],
                    "clean_missing": quality["clean_missing"],
                    "changes": quality["changes"],
                },
            }
            st["batches"][result["run_id"]] = batch_rec
            # ONLY formal runs with exit_code == 0 update active_batch_id (never trial/replay or failed runs!)
            if mode == "run" and result["exit_code"] == 0:
                st["sources"][source_id]["active_batch_id"] = result["run_id"]
            # B-stage boundary: NEVER automatically invoke Agent on alert!
            return batch_rec

        return self.store.mutate(_commit)

    def run_source(
        self,
        source_id: str,
        *,
        version: str | None = None,
        run_cfg: dict[str, Any] | None = None,
        mode: str = "run",
        batch_label: str | None = None,
        clean_overrides: dict[str, Any] | None = None,
        check_expected: bool | None = None,
    ) -> dict[str, Any]:
        handle = self.start_batch_handle(source_id, version=version)
        return self.finish_batch_handle(
            handle,
            run_cfg=run_cfg,
            mode=mode,
            batch_label=batch_label,
            clean_overrides=clean_overrides,
            check_expected=check_expected,
        )

    def replay_batch(
        self,
        source_id: str,
        source_run_id: str,
        *,
        version: str | None = None,
        package_dir: str | Path | None = None,
        clean_overrides: dict[str, Any] | None = None,
        check_expected: bool | None = None,
    ) -> dict[str, Any]:
        st = self.store.read()
        src_batch = st["batches"].get(source_run_id)
        if not src_batch:
            raise KeyError(f"Batch not found: {source_run_id}")
        if package_dir is None:
            src = st["sources"][source_id]
            ver = version or src["active_version"]
            package_dir = src["versions"][ver]["package_dir"]

        out_dir = self.store.runs_dir / source_id
        result = replay(
            package=package_dir,
            input_dir=src_batch["batch_dir"],
            output=out_dir,
            clean_overrides=clean_overrides,
            check_expected=check_expected,
        )
        quality = read_json(Path(result["batch_dir"]) / "quality.json")

        def _commit(st_m: dict[str, Any]) -> dict[str, Any]:
            rec = {
                **result,
                "quality_summary": {
                    "exit_code": quality["exit_code"],
                    "gate_decision": quality["gate_decision"],
                    "unique_records": quality["unique_records"],
                    "clean_records": quality["clean_records"],
                    "reasons": quality["reasons"],
                    "source_missing": quality["source_missing"],
                    "clean_missing": quality["clean_missing"],
                },
            }
            st_m["batches"][result["run_id"]] = rec
            return rec

        return self.store.mutate(_commit)

    # ---------------- Dual-Entry Verification (A01, A02, B5) ----------------
    def dual_entry_verify(
        self,
        package_dir: str | Path,
        run_cfg: dict[str, Any],
        *,
        repeat: int = 1,
        allow_live_inventory_drift: float = 0.0,
    ) -> dict[str, Any]:
        """Verify the exact same package via BOTH platform runner and isolated standalone CLI (model & controller OFF)."""
        pkg = Path(package_dir).resolve()
        manifest_check = verify_package_manifest(pkg)
        pkg_checksum = sha256_file(pkg / "manifest.json")

        platform_runs: list[dict[str, Any]] = []
        cli_runs: list[dict[str, Any]] = []

        with tempfile.TemporaryDirectory(prefix="dual_verify_") as tmp:
            tmp_path = Path(tmp)
            cfg_file = tmp_path / "cli_config.json"
            cfg_file.write_text(json.dumps(run_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

            cli_bin = pkg / "bin" / ("flow.cmd" if os.name == "nt" else "flow")
            clean_env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "OPENAI_API_KEY")}

            for i in range(repeat):
                # Platform runner path
                p_out = tmp_path / "platform"
                p_res = run(pkg, run_cfg, p_out, mode="trial")
                p_dir = Path(p_res["batch_dir"])
                platform_runs.append(
                    {
                        "run": p_res,
                        "quality": read_json(p_dir / "quality.json"),
                        "clean": _strip_volatile_clean_fields(read_jsonl(p_dir / "clean.jsonl")),
                    }
                )

                # Standalone CLI path in clean isolated cwd
                c_out = tmp_path / "cli"
                proc = subprocess.run(
                    [str(cli_bin), "run", "--config", str(cfg_file), "--output", str(c_out)],
                    cwd=str(tmp_path),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=clean_env,
                    timeout=300,
                )
                c_res = json.loads(proc.stdout)
                c_dir = Path(c_res["batch_dir"])
                cli_runs.append(
                    {
                        "returncode": proc.returncode,
                        "run": c_res,
                        "quality": read_json(c_dir / "quality.json"),
                        "clean": _strip_volatile_clean_fields(read_jsonl(c_dir / "clean.jsonl")),
                    }
                )

        # Verify consistency across all runs & non-overwriting run_ids
        all_run_ids = [r["run"]["run_id"] for r in platform_runs] + [r["run"]["run_id"] for r in cli_runs]
        unique_run_dirs = len(set(all_run_ids)) == len(all_run_ids)

        ref_clean = platform_runs[0]["clean"]
        ref_by_id = {str(r.get("record_id")): r for r in ref_clean}
        ref_exit = platform_runs[0]["quality"]["exit_code"]
        ref_gate = platform_runs[0]["quality"]["gate_decision"]
        ref_missing = (platform_runs[0]["quality"]["source_missing"], platform_runs[0]["quality"]["clean_missing"])

        consistent = True
        zero_model_calls = True
        all_passed = ref_exit == 0

        for item in platform_runs + cli_runs:
            if item["run"].get("model_calls", 0) != 0:
                zero_model_calls = False
            if item["quality"]["exit_code"] != ref_exit or item["quality"]["gate_decision"] != ref_gate:
                consistent = False
            if item["quality"]["exit_code"] != 0:
                all_passed = False

            if allow_live_inventory_drift <= 0.0:
                if item["clean"] != ref_clean:
                    consistent = False
                if (item["quality"]["source_missing"], item["quality"]["clean_missing"]) != ref_missing:
                    consistent = False
            else:
                cur_by_id = {str(r.get("record_id")): r for r in item["clean"]}
                union_ids = set(ref_by_id.keys()) | set(cur_by_id.keys())
                inter_ids = set(ref_by_id.keys()) & set(cur_by_id.keys())
                jaccard = (len(inter_ids) / len(union_ids)) if union_ids else 1.0
                if jaccard < (1.0 - allow_live_inventory_drift):
                    consistent = False
                elif any(cur_by_id[rid] != ref_by_id[rid] for rid in inter_ids):
                    consistent = False

        passed = manifest_check["valid"] and unique_run_dirs and consistent and zero_model_calls and all_passed
        return {
            "passed": passed,
            "package_checksum": pkg_checksum,
            "manifest_valid": manifest_check["valid"],
            "unique_run_dirs": unique_run_dirs,
            "consistent_across_entries": consistent,
            "zero_model_calls": zero_model_calls,
            "repeat": repeat,
            "unique_records": len(ref_clean),
            "exit_code": ref_exit,
            "platform_run_ids": [r["run"]["run_id"] for r in platform_runs],
            "cli_run_ids": [r["run"]["run_id"] for r in cli_runs],
        }

    # ---------------- Provenance & Domain Aggregation (Section 08, 10) ----------------
    def get_batch_detail(self, run_id: str) -> dict[str, Any]:
        st = self.store.read()
        meta = st["batches"].get(run_id)
        if not meta:
            raise KeyError(f"Batch not found: {run_id}")
        bdir = Path(meta["batch_dir"])
        return {
            "run": read_json(bdir / "run.json"),
            "quality": read_json(bdir / "quality.json"),
            "tasks": read_jsonl(bdir / "tasks.jsonl"),
            "attempts": read_jsonl(bdir / "attempts.jsonl"),
            "clean": read_jsonl(bdir / "clean.jsonl"),
            "changes": read_jsonl(bdir / "changes.jsonl"),
        }

    def get_record_provenance(self, run_id: str, record_id: str) -> dict[str, Any]:
        """Jump from record/anomalous field -> raw_refs -> raw responses -> attempts (Section 10)."""
        st = self.store.read()
        meta = st["batches"].get(run_id)
        if not meta:
            raise KeyError(f"Batch not found: {run_id}")
        bdir = Path(meta["batch_dir"])
        clean_rows = read_jsonl(bdir / "clean.jsonl")
        rec = next((r for r in clean_rows if r.get("record_id") == record_id or r.get("job_id") == record_id or r.get("news_id") == record_id), None)
        if not rec:
            raise KeyError(f"Record '{record_id}' not found in batch '{run_id}'")

        raw_records = [r for r in read_jsonl(bdir / "records.jsonl") if r.get("record_id") == rec["record_id"]]
        task_ids = sorted({r["task_id"] for r in raw_records})
        tasks = [t for t in read_jsonl(bdir / "tasks.jsonl") if t["task_id"] in task_ids]
        attempts = [a for a in read_jsonl(bdir / "attempts.jsonl") if a["task_id"] in task_ids]

        raw_snippets: dict[str, str] = {}
        for a in attempts:
            rf = a.get("raw_file")
            if rf and (bdir / rf).exists():
                raw_snippets[rf] = (bdir / rf).read_text(encoding="utf-8")

        return {
            "run_id": run_id,
            "record": rec,
            "raw_records": raw_records,
            "tasks": tasks,
            "attempts": attempts,
            "raw_files": raw_snippets,
        }

    def get_domain_aggregation(self, domain: str) -> dict[str, Any]:
        """Aggregate ONLY released (active_batch_id with exit_code == 0) data for a domain."""
        st = self.store.read()
        records: list[dict[str, Any]] = []
        used_batches: list[dict[str, Any]] = []
        for sid, src in st["sources"].items():
            if src.get("domain") != domain:
                continue
            abid = src.get("active_batch_id")
            if not abid or abid not in st["batches"]:
                continue
            b = st["batches"][abid]
            if b.get("exit_code") != 0:
                continue
            bdir = Path(b["batch_dir"])
            rows = read_jsonl(bdir / "clean.jsonl")
            records.extend(rows)
            used_batches.append(
                {
                    "source_id": sid,
                    "flow_version": b.get("flow_version"),
                    "run_id": abid,
                    "record_count": len(rows),
                }
            )
        # B1: Compute cross-source aggregation dimensions
        by_source: dict[str, int] = {}
        by_city: dict[str, int] = {}
        by_keyword: dict[str, int] = {}
        for r in records:
            sid = str(r.get("source_id") or "unknown")
            by_source[sid] = by_source.get(sid, 0) + 1
            cities = r.get("cities") or r.get("locations") or []
            if isinstance(cities, list):
                for c in cities:
                    if c:
                        by_city[str(c)] = by_city.get(str(c), 0) + 1
            for kw in r.get("keywords") or []:
                by_keyword[str(kw)] = by_keyword.get(str(kw), 0) + 1

        return {
            "domain": domain,
            "used_batches": used_batches,
            "total_records": len(records),
            "dimensions": {
                "by_source": sorted(by_source.items(), key=lambda x: (-x[1], x[0])),
                "by_city": sorted(by_city.items(), key=lambda x: (-x[1], x[0]))[:20],
                "by_keyword": sorted(by_keyword.items(), key=lambda x: (-x[1], x[0]))[:20],
            },
            "records": records,
        }

    # ---------------- Manual Revision (A09) ----------------
    def initiate_manual_revision(
        self,
        *,
        source_id: str,
        batch_id: str,
        issue: str,
        initiated_by: str = "human",
    ) -> dict[str, Any]:
        """Human-initiated revision linked to a historical batch; old active version stays untouched."""
        st = self.store.read()
        src = st["sources"].get(source_id)
        if not src:
            raise KeyError(f"Source not found: {source_id}")
        batch = st["batches"].get(batch_id)
        if not batch:
            raise KeyError(f"Batch not found: {batch_id}")
        active_ver = src["active_version"]
        pkg_dir = Path(src["versions"][active_ver]["package_dir"])
        target = read_json(pkg_dir / "target.json")

        session = self.workbench.create_session(
            title=f"人工修正 · {source_id} · {batch_id}",
            target=target,
            raw_input={"issue": issue, "batch_id": batch_id, "source_id": source_id},
            kind="revision",
            linked_batch_id=batch_id,
            linked_batch_dir=batch["batch_dir"],
            base_flow_version=active_ver,
            initiated_by=initiated_by,
        )
        self.store.mutate(
            lambda s: s["agent_invocations"].append(
                {
                    "session_id": session["session_id"],
                    "source_id": source_id,
                    "batch_id": batch_id,
                    "trigger": "manual_revision",
                    "initiated_by": initiated_by,
                    "at": utc_now_iso(),
                }
            )
        )
        return session

    # ---------------- Nodes, sing-box URL Import & Chained Proxies (B2), Schedules (A6) ----------------
    def list_nodes(self) -> list[dict[str, Any]]:
        return self.store.read().get("nodes", [])

    def update_node(self, node_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            for n in st["nodes"]:
                if n["node_id"] == node_id:
                    for k in ("enabled", "max_concurrency", "rate_limit_rps", "capabilities", "name", "mode", "role", "proxy_url", "endpoint"):
                        if k in patch:
                            n[k] = patch[k]
                    return n
            raise KeyError(f"Node not found: {node_id}")

        updated = self.store.mutate(_mut)
        if updated.get("mode") in ("singbox", "chain"):
            self.singbox.reload(self.list_nodes())
        return updated

    def delete_node(self, node_id: str) -> dict[str, Any]:
        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            nodes = st["nodes"]
            target = next((n for n in nodes if n["node_id"] == node_id), None)
            if not target:
                raise KeyError(f"Node not found: {node_id}")
            # Prevent deleting a relay/exit currently referenced by a chain
            referencing = [
                n["node_id"]
                for n in nodes
                if n.get("mode") == "chain" and node_id in (n.get("relay_node_id"), n.get("exit_node_id"))
            ]
            if referencing:
                raise ValueError(f"该节点正被链式代理 {referencing} 引用，请先删除对应链式节点。")
            st["nodes"] = [n for n in nodes if n["node_id"] != node_id]
            return target

        removed = self.store.mutate(_mut)
        priv = self.singbox.load_private()
        if node_id in priv:
            priv.pop(node_id, None)
            self.singbox.save_private(priv)
        if removed.get("mode") in ("singbox", "chain"):
            self.singbox.reload(self.list_nodes())
        return {"deleted": node_id, "singbox": self.singbox.status()}

    def import_singbox_urls(
        self,
        uri_text: str,
        *,
        role: str = "relay",
        enabled: bool = True,
        start_port: int = 20801,
    ) -> dict[str, Any]:
        """Import one or more VLESS URIs into managed sing-box nodes (credentials stay private)."""
        if role not in ("relay", "exit"):
            raise ValueError("节点角色仅支持 relay（前置/直出）或 exit（落地）。")
        parsed_items = parse_proxy_uris(uri_text)
        private = self.singbox.load_private()
        imported: list[dict[str, Any]] = []

        def _mut(st: dict[str, Any]) -> list[dict[str, Any]]:
            nodes = st["nodes"]
            for label, outbound in parsed_items:
                nid = make_node_id(label, outbound)
                existing = next((n for n in nodes if n["node_id"] == nid), None)
                private[nid] = outbound
                server_hint = f"{outbound['server']}:{outbound['server_port']}"
                if existing:
                    existing["name"] = label
                    existing["role"] = role
                    existing["server_hint"] = server_hint
                    existing["enabled"] = enabled
                    imported.append(existing)
                else:
                    port = next_free_port(nodes, start_port=start_port)
                    endpoint = f"http://127.0.0.1:{port}"
                    rec = {
                        "node_id": nid,
                        "name": label,
                        "mode": "singbox",
                        "role": role,
                        "enabled": enabled,
                        "endpoint": endpoint,
                        "proxy_url": endpoint,
                        "server_hint": server_hint,
                        "capabilities": ["http", "http_session"],
                        "max_concurrency": 4,
                        "rate_limit_rps": 10,
                    }
                    nodes.append(rec)
                    imported.append(rec)
            return imported

        res_nodes = self.store.mutate(_mut)
        self.singbox.save_private(private)
        sb_status = self.singbox.reload(self.list_nodes())
        return {"imported": res_nodes, "singbox": sb_status}

    def create_chain_node(
        self,
        *,
        relay_node_id: str,
        exit_node_id: str,
        name: str = "",
        enabled: bool = True,
        start_port: int = 20801,
    ) -> dict[str, Any]:
        """Create a sing-box chained proxy node (relay -> exit via detour)."""
        if relay_node_id == exit_node_id:
            raise ValueError("前置节点与落地节点不能相同。")

        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            nodes = st["nodes"]
            relay = next((n for n in nodes if n["node_id"] == relay_node_id), None)
            exit_n = next((n for n in nodes if n["node_id"] == exit_node_id), None)
            if not relay or not exit_n:
                raise KeyError("所选前置节点或落地节点不存在。")
            if relay.get("mode") != "singbox" or exit_n.get("mode") != "singbox":
                raise ValueError("链式代理仅支持组合已通过 URL 导入的 sing-box 节点。")
            nid = f"chain_{relay_node_id}_{exit_node_id}"[:48]
            if any(n["node_id"] == nid for n in nodes):
                raise ValueError(f"链式节点 {nid} 已存在。")
            port = next_free_port(nodes, start_port=start_port)
            endpoint = f"http://127.0.0.1:{port}"
            rec = {
                "node_id": nid,
                "name": name.strip() or f"{relay['name']} → {exit_n['name']}",
                "mode": "chain",
                "role": "chain",
                "enabled": enabled,
                "endpoint": endpoint,
                "proxy_url": endpoint,
                "relay_node_id": relay_node_id,
                "exit_node_id": exit_node_id,
                "capabilities": ["http", "http_session"],
                "max_concurrency": 4,
                "rate_limit_rps": 10,
            }
            nodes.append(rec)
            return rec

        chain_rec = self.store.mutate(_mut)
        sb_status = self.singbox.reload(self.list_nodes())
        return {"node": chain_rec, "singbox": sb_status}

    def add_schedule(self, source_id: str, cron: str, name: str = "") -> dict[str, Any]:
        # Validate 5-field cron & compute next fire time in UTC+8 (A6)
        nxt = next_cron(cron.strip(), datetime.now(BEIJING))
        sched = {
            "schedule_id": f"sch_{uuid.uuid4().hex[:8]}",
            "source_id": source_id,
            "name": name or f"定时采集 · {source_id}",
            "cron": cron.strip(),
            "enabled": True,
            "next_run_at": nxt.isoformat(),
            "last_run_at": None,
            "last_exit_code": None,
            "created_at": utc_now_iso(),
        }
        self.store.mutate(lambda st: st["schedules"].append(sched))
        return sched

    def _trigger_schedule(self, sched: dict[str, Any]) -> None:
        res = self.run_source(sched["source_id"], mode="run")
        nxt = next_cron(sched["cron"], datetime.now(BEIJING))

        def _upd(st: dict[str, Any]) -> None:
            for s in st["schedules"]:
                if s["schedule_id"] == sched["schedule_id"]:
                    s["last_run_at"] = utc_now_iso()
                    s["last_exit_code"] = res.get("exit_code")
                    s["next_run_at"] = nxt.isoformat()
                    break

        self.store.mutate(_upd)

    def get_llm_status(self) -> dict[str, Any]:
        cfg = load_llm_config(self.llm_config_path)
        val = validate_llm_config(cfg)
        val["config_file"] = str(self.llm_config_path.relative_to(self.root).as_posix())
        return val

    def update_llm_config(self, updates: dict[str, dict[str, Any]]) -> dict[str, Any]:
        val = save_llm_config(self.llm_config_path, updates)
        val["config_file"] = str(self.llm_config_path.relative_to(self.root).as_posix())
        return val

    def get_pipeline_overview(self) -> dict[str, Any]:
        st = self.store.read()
        domains_map: dict[str, dict[str, Any]] = {
            "recruitment": {"domain": "recruitment", "name": "招聘职位", "sources": []},
            "news": {"domain": "news", "name": "新闻快讯", "sources": []},
        }
        for sid, src in st["sources"].items():
            dom = src.get("domain", "recruitment")
            domains_map.setdefault(dom, {"domain": dom, "name": dom, "sources": []})
            source_batches = [
                b for b in st["batches"].values() if b.get("source_id") == sid
            ]
            source_batches.sort(key=lambda x: x.get("started_at", ""), reverse=True)
            active_batch = st["batches"].get(src.get("active_batch_id")) if src.get("active_batch_id") else None
            latest_batch = source_batches[0] if source_batches else None
            domains_map[dom]["sources"].append(
                {
                    **src,
                    "active_batch": active_batch,
                    "latest_batch": latest_batch,
                    "recent_batches": source_batches[:10],
                }
            )
        return {
            "server_time": utc_now_iso(),
            "domains": list(domains_map.values()),
            "nodes": st.get("nodes", []),
            "singbox": self.singbox.status(),
            "schedules": st.get("schedules", []),
            "in_flight": list(st.get("in_flight", {}).values()),
            "agent_invocations": st.get("agent_invocations", []),
        }
