"""Platform service mixin for batch/record queries, provenance, aggregation, pagination, and overview."""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any

from ..runner.pagination_scheduler import preview_source_pagination
from ..runner.utils import read_json, read_jsonl, utc_now_iso

logger = logging.getLogger(__name__)


def _expected_count(meta: dict[str, Any]) -> int | None:
    return (meta.get("quality_summary") or {}).get("clean_records")


def _disk_records(meta: dict[str, Any]) -> list[dict[str, Any]]:
    path = Path(meta["batch_dir"]) / "clean.jsonl"
    expected = _expected_count(meta)
    rows = read_jsonl(path)
    if meta.get("status") != "failed" and (
        (expected is None and not path.is_file()) or (expected is not None and expected != len(rows))
    ):
        raise RuntimeError(f"Incomplete clean record evidence for batch {meta.get('run_id')}")
    return rows


def _partial_evidence(path: Path, warnings: list[str]) -> Any:
    """A crash may leave a torn last line. Keep all preceding readable evidence."""
    if path.suffix == ".jsonl":
        rows = []
        if path.is_file():
            with path.open(encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    if line.strip():
                        try:
                            rows.append(json.loads(line))
                        except ValueError:
                            warnings.append(path.name)
                            break
        return rows
    try:
        return read_json(path) if path.is_file() else None
    except ValueError:
        warnings.append(path.name)
        return None


class _PlatformQueryMixin:
    """Read-only queries, pagination config/preview, and pipeline overview for PlatformService."""

    def get_batch_detail(self, run_id: str) -> dict[str, Any]:
        st = self.store.read()
        meta = st["batches"].get(run_id)
        if not meta:
            raise KeyError(f"Batch not found: {run_id}")
        bdir = Path(meta["batch_dir"])
        if meta.get("status") == "failed":
            warnings: list[str] = []
            run = _partial_evidence(bdir / "run.json", warnings)
            return {
                "run": {**(run if isinstance(run, dict) else {}), **meta},
                "quality": _partial_evidence(bdir / "quality.json", warnings) or meta.get("quality_summary", {}),
                "anomalies": _partial_evidence(bdir / "anomalies.json", warnings),
                "repair_log": None,
                **{key: _partial_evidence(bdir / f"{key}.jsonl", warnings)
                   for key in ("tasks", "attempts", "clean", "changes")},
                "incomplete_files": warnings,
            }
        run_data = read_json(bdir / "run.json")
        source_id = run_data.get("source_id", "")
        repair_log_path = self.data_dir / "repair_logs" / f"{source_id}.json"
        return {
            "run": run_data,
            "quality": read_json(bdir / "quality.json"),
            "anomalies": read_json(bdir / "anomalies.json") if (bdir / "anomalies.json").exists() else None,
            "repair_log": read_json(repair_log_path) if repair_log_path.exists() else None,
            "tasks": read_jsonl(bdir / "tasks.jsonl"),
            "attempts": read_jsonl(bdir / "attempts.jsonl"),
            "clean": _disk_records(meta),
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

    def get_domain_aggregation(
        self,
        domain: str,
        *,
        page: int | None = None,
        page_size: int = 10,
        source_id: str | None = None,
        q: str | None = None,
    ) -> dict[str, Any]:
        """Aggregate released (active_batch_id with allow or allow_with_warning) data for a domain."""
        st = self.store.read()
        records: list[dict[str, Any]] = []
        used_batches: list[dict[str, Any]] = []
        run_ids: list[str] = []
        for sid, src in st["sources"].items():
            if src.get("domain") != domain:
                continue
            abid = src.get("active_batch_id")
            if not abid or abid not in st["batches"]:
                continue
            b = st["batches"][abid]
            if b.get("exit_code") not in (0, 2) or b.get("gate_decision") == "block":
                continue
            run_ids.append(abid)
            used_batches.append(
                {
                    "source_id": sid,
                    "flow_version": b.get("flow_version"),
                    "run_id": abid,
                    "gate_decision": b.get("gate_decision") or ("allow" if b.get("exit_code") == 0 else "allow_with_warning"),
                }
            )
        # The response includes all records and dimensions. Page that same verified snapshot.
        grouped = None
        if self.store.pg_ready and run_ids:
            try:
                indexed = self.store.pg.load_domain_records(domain, run_ids)
                if all(len(indexed[rid]) == _expected_count(st["batches"][rid]) for rid in run_ids):
                    grouped = indexed
                else:
                    logger.warning("Incomplete PostgreSQL domain index; falling back to JSON")
            except Exception:
                logger.warning("PostgreSQL domain query failed; falling back to JSON")
        for batch in used_batches:
            rid = batch["run_id"]
            rows = grouped[rid] if grouped is not None else _disk_records(st["batches"][rid])
            batch["record_count"] = len(rows)
            records.extend(rows)
        records.sort(key=lambda r: (str(r.get("source_id", "")), str(r.get("record_id", ""))))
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

        out: dict[str, Any] = {
            "domain": domain,
            "backend": "postgresql" if grouped is not None else "json_fallback",
            "used_batches": used_batches,
            "total_records": len(records),
            "dimensions": {
                "by_source": sorted(by_source.items(), key=lambda x: (-x[1], x[0])),
                "by_city": sorted(by_city.items(), key=lambda x: (-x[1], x[0]))[:20],
                "by_keyword": sorted(by_keyword.items(), key=lambda x: (-x[1], x[0]))[:20],
            },
            "records": records,
        }
        if page is not None:
            pg_num = max(1, int(page))
            ps = max(1, min(100, int(page_size)))
            filtered = records
            if source_id:
                filtered = [r for r in filtered if str(r.get("source_id") or "") == source_id]
            if q:
                ql = q.strip().lower()
                filtered = [r for r in filtered if ql in json.dumps(r, ensure_ascii=False).lower()]
            total = len(filtered)
            start = (pg_num - 1) * ps
            out.update(
                {
                    "items": filtered[start : start + ps],
                    "total": total,
                    "page": pg_num,
                    "page_size": ps,
                    "total_pages": max(1, math.ceil(total / ps)) if total else 1,
                }
            )
        return out

    # ---------------- Paginated Queries (PGSQL SQL or In-Memory Fallback) ----------------
    def list_batches_paginated(
        self,
        *,
        source_id: str | None = None,
        exit_code: int | None = None,
        mode: str | None = None,
        q: str | None = None,
        page: int = 1,
        page_size: int = 10,
    ) -> dict[str, Any]:
        pg_num = max(1, int(page))
        ps = max(1, min(100, int(page_size)))
        if self.store.pg_ready:
            try:
                res = self.store.pg.query_batches(
                    source_id=source_id,
                    exit_code=exit_code,
                    mode=mode,
                    q=q,
                    page=pg_num,
                    page_size=ps,
                )
                res["backend"] = "postgresql"
                return res
            except Exception:
                logger.warning("PostgreSQL batch query failed; falling back to JSON", exc_info=True)

        st = self.store.read()
        all_batches = list(st.get("batches", {}).values())
        stats = {
            "total_batches": len(all_batches),
            "ok_batches": sum(1 for b in all_batches if b.get("exit_code") == 0),
            "warn_batches": sum(1 for b in all_batches if b.get("exit_code") == 2),
            "fail_batches": sum(1 for b in all_batches if b.get("exit_code") == 3),
            "total_records": sum(int((b.get("quality_summary") or {}).get("unique_records") or 0) for b in all_batches),
        }
        filtered = all_batches
        if source_id:
            filtered = [b for b in filtered if b.get("source_id") == source_id]
        if exit_code is not None:
            filtered = [b for b in filtered if b.get("exit_code") == int(exit_code)]
        if mode:
            filtered = [b for b in filtered if b.get("mode") == mode]
        if q:
            ql = q.strip().lower()
            filtered = [
                b
                for b in filtered
                if ql in str(b.get("run_id", "")).lower()
                or ql in str(b.get("source_id", "")).lower()
                or ql in str(b.get("batch_label") or "").lower()
            ]
        filtered.sort(key=lambda x: (str(x.get("started_at", "")), x.get("run_id", "")), reverse=True)
        total = len(filtered)
        start = (pg_num - 1) * ps
        return {
            "items": filtered[start : start + ps],
            "total": total,
            "page": pg_num,
            "page_size": ps,
            "total_pages": max(1, math.ceil(total / ps)) if total else 1,
            "stats": stats,
            "backend": "json_fallback",
        }

    def list_batch_records_paginated(
        self,
        run_id: str,
        *,
        anomalies_only: bool = False,
        q: str | None = None,
        page: int = 1,
        page_size: int = 10,
    ) -> dict[str, Any]:
        pg_num = max(1, int(page))
        ps = max(1, min(100, int(page_size)))
        st = self.store.read()
        meta = st.get("batches", {}).get(run_id)
        if not meta:
            raise KeyError(f"Batch not found: {run_id}")
        expected = _expected_count(meta)
        if self.store.pg_ready and expected is not None and meta.get("status") != "failed":
            try:
                res = self.store.pg.query_batch_records(
                    run_id,
                    anomalies_only=anomalies_only,
                    q=q,
                    page=pg_num,
                    page_size=ps,
                )
                if res.get("indexed_count") == expected and (anomalies_only or q or res["total"] == expected):
                    res["backend"] = "postgresql"
                    return res
                logger.warning("Incomplete PostgreSQL batch index; falling back to JSON")
            except Exception:
                logger.warning("PostgreSQL batch records query failed for run_id=%s; falling back to JSON", run_id)

        rows = _disk_records(meta)
        anom_cnt = sum(1 for r in rows if (r.get("anomalies") or []))
        filtered = rows
        if anomalies_only:
            filtered = [r for r in filtered if (r.get("anomalies") or [])]
        if q:
            ql = q.strip().lower()
            filtered = [r for r in filtered if ql in json.dumps(r, ensure_ascii=False).lower()]
        filtered.sort(key=lambda r: (0 if (r.get("anomalies") or []) else 1, str(r.get("record_id", ""))))
        total = len(filtered)
        start = (pg_num - 1) * ps
        return {
            "items": filtered[start : start + ps],
            "total": total,
            "page": pg_num,
            "page_size": ps,
            "total_pages": max(1, math.ceil(total / ps)) if total else 1,
            "anomaly_count": anom_cnt,
            "backend": "json_fallback",
        }

    # ---------------- Pagination Decision Preview & Config ----------------
    def preview_pagination_decision(self, source_id: str) -> dict[str, Any]:
        st = self.store.read()
        src = st.get("sources", {}).get(source_id)
        if not src:
            raise KeyError(f"Source not found: {source_id}")
        active_ver = src.get("active_version")
        vinfo = (src.get("versions") or {}).get(active_ver) or {}
        pkg_dir = Path(vinfo["package_dir"]) if vinfo.get("package_dir") else None
        if not pkg_dir or not pkg_dir.exists():
            raise FileNotFoundError(f"Active package missing for source: {source_id}")

        site_cfg = read_json(pkg_dir / "config" / "site.json")
        dispatch_cfg = read_json(pkg_dir / "config" / "dispatch.json")
        target = read_json(pkg_dir / "target.json")
        ps = dict(src.get("pagination_scheduling") or {})

        http_nodes = [
            n["node_id"]
            for n in st.get("nodes", [])
            if n.get("enabled") and ("http" in (n.get("capabilities") or ["http"]))
        ]
        bound = ps.get("page_nodes")
        if isinstance(bound, list) and bound:
            eff_nodes = [nid for nid in bound if nid in http_nodes] or http_nodes or ["local-direct"]
        else:
            eff_nodes = http_nodes or ["local-direct"]

        preview = preview_source_pagination(
            source_id=source_id,
            site_cfg=site_cfg,
            dispatch_cfg=dispatch_cfg,
            target=target,
            runs_dir=self.store.runs_dir / source_id,
            nodes=eff_nodes,
            scheduling=ps,
        )
        return {
            "source_id": source_id,
            "pagination_scheduling": ps,
            "available_nodes": http_nodes,
            "effective_nodes": eff_nodes,
            "preview": preview,
        }

    def update_source_pagination_config(self, source_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            src = st.get("sources", {}).get(source_id)
            if not src:
                raise KeyError(f"Source not found: {source_id}")
            cur = dict(src.get("pagination_scheduling") or {})
            if "min_parallel_pages" in patch:
                raw_min = patch["min_parallel_pages"]
                if raw_min in (None, ""):
                    cur.pop("min_parallel_pages", None)
                else:
                    val = int(raw_min)
                    if val < 1:
                        raise ValueError("min_parallel_pages 必须为正整数。")
                    cur["min_parallel_pages"] = val
            if "request_delay_sec" in patch:
                raw_delay = patch["request_delay_sec"]
                if raw_delay in (None, ""):
                    cur.pop("request_delay_sec", None)
                else:
                    dval = float(raw_delay)
                    if dval < 0 or dval > 60:
                        raise ValueError("request_delay_sec 必须在 0 到 60 秒之间。")
                    cur["request_delay_sec"] = round(dval, 2)
            if "page_nodes" in patch:
                raw_nodes = patch["page_nodes"]
                if raw_nodes is None or raw_nodes == []:
                    cur.pop("page_nodes", None)
                elif isinstance(raw_nodes, list):
                    valid_ids = {n["node_id"] for n in st.get("nodes", []) if n.get("enabled")}
                    cleaned = []
                    for nid in raw_nodes:
                        s = str(nid).strip()
                        if s and s in valid_ids and s not in cleaned:
                            cleaned.append(s)
                    if len(cleaned) > 8:
                        raise ValueError("单源最多绑定 8 个分页出口节点。")
                    if cleaned:
                        cur["page_nodes"] = cleaned
                    else:
                        cur.pop("page_nodes", None)
                else:
                    raise ValueError("page_nodes 必须为节点 ID 数组。")
            src["pagination_scheduling"] = cur
            return cur

        self.store.mutate(_mut)
        return self.preview_pagination_decision(source_id)

    def get_pipeline_overview(self) -> dict[str, Any]:
        st = self.store.read()
        domain_names: dict[str, str] = {
            "recruitment": "招聘职位",
            "news": "新闻快讯",
        }
        domains_dir = self.root / "config" / "domains"
        if domains_dir.exists():
            for df_path in sorted(domains_dir.glob("*.json")):
                try:
                    dd = read_json(df_path)
                    if isinstance(dd, dict) and dd.get("domain") and dd.get("name"):
                        domain_names[str(dd["domain"])] = str(dd["name"])
                except Exception:
                    logger.debug("Failed reading domain config %s", df_path, exc_info=True)
        domains_map: dict[str, dict[str, Any]] = {
            "recruitment": {"domain": "recruitment", "name": domain_names["recruitment"], "sources": []},
            "news": {"domain": "news", "name": domain_names["news"], "sources": []},
        }
        for sid, src in st["sources"].items():
            dom = src.get("domain", "recruitment")
            domains_map.setdefault(dom, {"domain": dom, "name": domain_names.get(dom, dom), "sources": []})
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
        domain_entries = list(domains_map.values())
        return {
            "server_time": utc_now_iso(),
            "domains": domain_entries,
            "total_batches": len(st.get("batches", {})),
            "nodes": st.get("nodes", []),
            "singbox": self.singbox.status(),
            "schedules": st.get("schedules", []),
            "in_flight": list(st.get("in_flight", {}).values()),
            "agent_invocations": st.get("agent_invocations", []),
            "database": self.get_db_status(),
        }
