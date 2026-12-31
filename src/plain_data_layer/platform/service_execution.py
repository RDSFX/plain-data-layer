"""Platform service mixin for version registry, batch execution, replay, and dual-entry verify."""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

from ..runner.utils import new_run_id, read_json, read_jsonl, sha256_file, utc_now_iso

logger = logging.getLogger(__name__)


def _svc_mod() -> Any:
    return sys.modules["plain_data_layer.platform.service"]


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


def _check_installed(package: Path, digest: str) -> None:
    if (not _svc_mod().verify_package_manifest(package)["valid"]
            or sha256_file(package / "manifest.json") != digest):
        raise ValueError("Invalid or changed package. Register changed contents as a new version.")


class _PlatformExecutionMixin:
    """Source version management, batch execution, replay, and dual-entry verification."""

    def register_package_version(
        self,
        package_dir: str | Path,
        *,
        activate: bool = False,
        trusted_sample: bool = False,
        dual_verify_report: dict[str, Any] | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Register verified content. Only local fixture setup may opt into trusted_sample."""
        src_pkg = Path(package_dir)
        check = _svc_mod().verify_package_manifest(src_pkg)
        if not check["valid"]:
            raise ValueError(f"Package manifest invalid: {check}")

        manifest = read_json(src_pkg / "manifest.json")
        target = read_json(src_pkg / "target.json")
        source_id = target["source_id"]
        version = manifest["flow_version"]

        dst_pkg = self.store.packages_dir / source_id / version
        if dst_pkg.parent.is_symlink() or dst_pkg.parent.resolve().parent != self.store.packages_dir.resolve():
            raise ValueError("Invalid package destination")
        digest = sha256_file(src_pkg / "manifest.json")
        accepted = (
            trusted_sample if dual_verify_report is None else
            dual_verify_report.get("passed") is True and dual_verify_report.get("package_checksum") == digest
        )
        ver_entry = {
            "version": version,
            "target_version": target.get("target_version", 1),
            "package_dir": str(dst_pkg),
            "manifest_sha256": digest,
            "required_capabilities": manifest.get("required_capabilities", ["http"]),
            "template_versions": manifest.get("template_versions", {}),
            "dual_verify": dual_verify_report,
            "status": "accepted" if accepted else "candidate",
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
            # Serialize the final rename and registry update under the store lock.
            # A failed commit may leave a complete, unreferenced package, safe to retry.
            old = src["versions"].get(version)
            if old and old.get("manifest_sha256") != digest:
                raise ValueError("Version already registered with different contents")
            if dst_pkg.exists():
                _check_installed(dst_pkg, digest)
            else:
                staged.rename(dst_pkg)
            if not old:
                src["versions"][version] = ver_entry
            elif accepted and old.get("status") != "accepted":
                old.update(status="accepted", dual_verify=dual_verify_report, note=note)

            if accepted and activate and src["active_version"] != version:
                src.update(name=target.get("name") or source_id, domain=target.get("domain", src["domain"]),
                           url=target.get("url", src["url"]))
                prev = src["active_version"]
                src["active_version"] = version
                src["version_history"].append(
                    {"action": "activate", "from": prev, "to": version, "at": utc_now_iso(), "note": note}
                )
            return src

        dst_pkg.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dst_pkg.parent) as temp:
            staged = Path(temp) / "package"
            shutil.copytree(src_pkg, staged, symlinks=True)
            _check_installed(staged, digest)
            if read_json(staged / "target.json") != target or read_json(staged / "manifest.json") != manifest:
                raise ValueError("Package changed during registration")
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
            package = Path(ver["package_dir"])
            _check_installed(package, ver["manifest_sha256"])
            target = read_json(package / "target.json")
            src.update(name=target.get("name") or source_id, domain=target.get("domain", src["domain"]),
                       url=target.get("url", src["url"]))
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
        _check_installed(Path(vinfo["package_dir"]), vinfo["manifest_sha256"])
        zip_path = self.store.exports_dir / f"{source_id}-{ver}.zip"
        return _svc_mod().export_package_zip(vinfo["package_dir"], zip_path)

    # ---------------- Execution & Replay (A01, A02, A08, A09, A10) ----------------
    def start_batch_handle(self, source_id: str, version: str | None = None, *, mode: str = "run") -> dict[str, Any]:
        """Pin version for an in-flight batch before execution begins (A10 isolation)."""
        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            src = st["sources"].get(source_id)
            if not src:
                raise KeyError(f"Source not found: {source_id}")
            pinned_ver = version or src["active_version"]
            if not pinned_ver or pinned_ver not in src["versions"]:
                raise ValueError(f"No valid version for source '{source_id}'")
            info = src["versions"][pinned_ver]
            if mode not in ("run", "trial"):
                raise ValueError("Expected run or trial")
            if mode == "run" and (info.get("status") != "accepted" or pinned_ver != src["active_version"]):
                raise ValueError("Formal runs require the active accepted version")
            pbid = f"pb_{uuid.uuid4().hex[:10]}"
            handle = {
                "platform_batch_id": pbid,
                "source_id": source_id,
                "pinned_version": pinned_ver,
                "package_dir": info["package_dir"],
                "manifest_sha256": info["manifest_sha256"],
                "mode": mode,
                "run_id": new_run_id("run"),
                "activation_epoch": len(src["version_history"]),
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
        pinned = st_snap["in_flight"].get(handle["platform_batch_id"])
        if not pinned or pinned != handle or pinned.get("mode") != mode:
            raise ValueError("Unknown, changed or completed batch handle")
        try:
            return self._execute_pinned(
                st_snap, pinned, run_cfg, mode, batch_label, clean_overrides, check_expected
            )
        except Exception as exc:
            try:
                self.store.fail_batch(pinned, type(exc).__name__)
            except Exception:
                logger.exception("Batch failure pending recovery: %s", pinned["platform_batch_id"])
            raise

    def _execute_pinned(
        self, st_snap: dict[str, Any], handle: dict[str, Any], run_cfg: dict[str, Any] | None,
        mode: str, batch_label: str | None, clean_overrides: dict[str, Any] | None, check_expected: bool | None,
    ) -> dict[str, Any]:
        source_id = handle["source_id"]
        _check_installed(Path(handle["package_dir"]), handle["manifest_sha256"])
        baseline_dir = None
        if handle.get("baseline_batch_id"):
            bmeta = st_snap["batches"].get(handle["baseline_batch_id"])
            if bmeta:
                baseline_dir = bmeta["batch_dir"]

        cfg = dict(run_cfg or {})
        src_meta = st_snap.get("sources", {}).get(source_id, {})
        if isinstance(src_meta.get("pagination_scheduling"), dict):
            src_ps = src_meta["pagination_scheduling"]
            if "pagination_scheduling" not in cfg:
                cfg["pagination_scheduling"] = {
                    k: v
                    for k, v in src_ps.items()
                    if k in ("min_parallel_pages", "request_delay_sec") and v is not None
                }
            if "page_nodes" not in cfg and isinstance(src_ps.get("page_nodes"), list) and src_ps["page_nodes"]:
                cfg["page_nodes"] = list(src_ps["page_nodes"])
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
                    logger.debug("Failed reading preferred_proxy_node_id from manifest for source_id=%s", source_id, exc_info=True)
        if "nodes" not in cfg:
            if enabled_nodes:
                cfg["nodes"] = enabled_nodes
                caps = set()
                for n in enabled_nodes:
                    caps.update(n.get("capabilities", []))
                cfg.setdefault("capabilities", sorted(caps) or ["http"])

        out_dir = self.store.runs_dir / source_id
        result = _svc_mod().run(
            package=handle["package_dir"],
            config=cfg,
            output=out_dir,
            mode=mode,
            baseline_dir=baseline_dir,
            run_id=handle["run_id"],
            platform_batch_id=handle["platform_batch_id"],
            batch_label=batch_label,
            clean_overrides=clean_overrides,
            check_expected=check_expected,
        )
        quality = read_json(Path(result["batch_dir"]) / "quality.json")

        def _commit(st: dict[str, Any]) -> dict[str, Any]:
            if (st["in_flight"].pop(handle["platform_batch_id"], None) != handle
                    or result["run_id"] != handle["run_id"] or result["source_id"] != source_id
                    or result["flow_version"] != handle["pinned_version"]
                    or result["package_checksum"] != handle["manifest_sha256"]):
                raise ValueError("Batch result does not match the pinned package")
            batch_rec = {
                **result,
                "pinned_version": handle["pinned_version"],
                "pagination_decision": result.get("pagination_decision"),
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
                    "pagination_decision": result.get("pagination_decision"),
                },
            }
            st["batches"][result["run_id"]] = batch_rec
            # Release formal runs with exit_code == 0 (allow) OR exit_code == 2 (allow_with_warning, non-empty).
            # Execution failures (exit_code == 3) and hard blocks never overwrite active_batch_id.
            src = st["sources"][source_id]
            info = src["versions"][handle["pinned_version"]]
            # First successful completion wins for a given baseline. Switching
            # away and back also invalidates publication of older handles.
            eligible = (
                mode == "run" and info["status"] == "accepted"
                and src["active_version"] == handle["pinned_version"]
                and len(src["version_history"]) == handle["activation_epoch"]
                and src.get("active_batch_id") == handle["baseline_batch_id"]
                and info["manifest_sha256"] == handle["manifest_sha256"]
                and quality["exit_code"] == result["exit_code"]
            )
            if eligible and (
                (result["exit_code"] == 0 and quality["gate_decision"] == "allow")
                or (
                    result["exit_code"] == 2
                    and quality.get("gate_decision") == "allow_with_warning"
                    and int(quality.get("unique_records") or 0) > 0
                )
            ):
                st["sources"][source_id]["active_batch_id"] = result["run_id"]
            # B-stage boundary: NEVER automatically invoke Agent on alert!
            return batch_rec

        clean_rows = read_jsonl(Path(result["batch_dir"]) / "clean.jsonl")
        if len(clean_rows) != quality["clean_records"]:
            raise ValueError("Batch record count does not match quality report")
        domain = str(st_snap["sources"][source_id].get("domain") or "")
        return self.store.mutate(_commit, clean_records=(result["run_id"], source_id, domain, clean_rows))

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
        handle = self.start_batch_handle(source_id, version=version, mode=mode)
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
        if not src_batch or src_batch["source_id"] != source_id:
            raise KeyError(f"Batch not found: {source_run_id}")
        if package_dir is None:
            src = st["sources"][source_id]
            ver = version or src["active_version"]
            package_dir = src["versions"][ver]["package_dir"]
            _check_installed(Path(package_dir), src["versions"][ver]["manifest_sha256"])

        out_dir = self.store.runs_dir / source_id
        result = _svc_mod().replay(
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

        clean_rows = read_jsonl(Path(result["batch_dir"]) / "clean.jsonl")
        if len(clean_rows) != quality["clean_records"]:
            raise ValueError("Batch record count does not match quality report")
        domain = str(st["sources"][source_id].get("domain") or "")
        return self.store.mutate(_commit, clean_records=(result["run_id"], source_id, domain, clean_rows))

    # ---------------- Dual-Entry Verification (A01, A02, B5) ----------------
    def dual_entry_verify(
        self,
        package_dir: str | Path,
        run_cfg: dict[str, Any],
        *,
        repeat: int = 1,
        allow_live_inventory_drift: float = 0.0,
        allow_quality_advisory: bool = False,
    ) -> dict[str, Any]:
        """Verify the exact same package via BOTH platform runner and isolated standalone CLI (model & controller OFF)."""
        manifest_check = _svc_mod().verify_package_manifest(package_dir)
        if not manifest_check["valid"]:
            raise ValueError("Invalid package manifest")
        pkg = Path(package_dir).resolve()
        pkg_checksum = sha256_file(pkg / "manifest.json")

        platform_runs: list[dict[str, Any]] = []
        cli_runs: list[dict[str, Any]] = []

        with tempfile.TemporaryDirectory(prefix="dual_verify_") as tmp:
            tmp_path = Path(tmp)
            cfg_file = tmp_path / "cli_config.json"
            cfg_file.write_text(json.dumps(run_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

            cli_bin = pkg / "bin" / ("flow.cmd" if os.name == "nt" else "flow")
            clean_env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "OPENAI_API_KEY")}

            clean_env["PYTHONDONTWRITEBYTECODE"] = "1"

            for i in range(repeat):
                # Platform runner path
                p_out = tmp_path / "platform"
                p_res = _svc_mod().run(pkg, run_cfg, p_out, mode="trial")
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
                proc = _svc_mod().subprocess.run(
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

        ref_quality = platform_runs[0]["quality"]
        ref_clean = platform_runs[0]["clean"]
        ref_by_id = {str(r.get("record_id")): r for r in ref_clean}
        ref_exit = ref_quality["exit_code"]
        ref_gate = ref_quality["gate_decision"]
        ref_missing = (ref_quality["source_missing"], ref_quality["clean_missing"])
        _src_miss = ref_quality.get("source_missing", 0)
        _cln_miss = ref_quality.get("clean_missing", 0)
        quality_feedback = {
            "exit_code": ref_exit,
            "gate_decision": ref_gate,
            "quality_reasons": list(ref_quality.get("reasons") or []),
            "source_missing_count": len(_src_miss) if isinstance(_src_miss, list) else int(_src_miss or 0),
            "clean_missing_count": len(_cln_miss) if isinstance(_cln_miss, list) else int(_cln_miss or 0),
            "field_stats": ref_quality.get("field_stats") or {},
            "advisory_only": bool(allow_quality_advisory and ref_exit == 2 and len(ref_clean) > 0),
        }

        consistent = True
        zero_model_calls = True
        acceptable_exits = (0, 2) if (allow_quality_advisory and len(ref_clean) > 0) else (0,)
        all_passed = ref_exit in acceptable_exits

        for item in platform_runs + cli_runs:
            if item["run"].get("model_calls", 0) != 0:
                zero_model_calls = False
            if item["quality"]["exit_code"] != ref_exit or item["quality"]["gate_decision"] != ref_gate:
                consistent = False
            if item["quality"]["exit_code"] not in acceptable_exits:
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
            "quality_advisory": bool(allow_quality_advisory and ref_exit == 2 and passed),
            "quality_feedback": quality_feedback,
            "platform_run_ids": [r["run"]["run_id"] for r in platform_runs],
            "cli_run_ids": [r["run"]["run_id"] for r in cli_runs],
        }
