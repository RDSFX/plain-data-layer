"""PostgreSQL paginated read queries for batches, batch records, and domain records."""

from __future__ import annotations

import math
from typing import Any

from .pg_schema import _iso_from_db


def _literal_search(q: str) -> str:
    return "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class _PostgresQueryMixin:
    """Read-only paginated query helpers for PostgresStore."""

    def query_batches(
        self,
        *,
        source_id: str | None = None,
        exit_code: int | None = None,
        mode: str | None = None,
        q: str | None = None,
        page: int = 1,
        page_size: int = 10,
    ) -> dict[str, Any]:
        page = max(1, int(page))
        page_size = max(1, min(100, int(page_size)))
        where: list[str] = []
        params: list[Any] = []
        if source_id:
            where.append("source_id = %s")
            params.append(source_id)
        if exit_code is not None:
            where.append("exit_code = %s")
            params.append(int(exit_code))
        if mode:
            where.append("mode = %s")
            params.append(mode)
        if q:
            where.append("(run_id ILIKE %s OR source_id ILIKE %s OR COALESCE(batch_label,'') ILIKE %s)")
            like = _literal_search(q)
            params.extend([like, like, like])
        where_sql = f"WHERE {' AND '.join(where)}" if where else ""

        with self._connect() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            total = int(conn.execute(f"SELECT COUNT(*) AS cnt FROM pdl_batches {where_sql}", params).fetchone()["cnt"])
            stats_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_batches,
                    COUNT(*) FILTER (WHERE exit_code = 0) AS ok_batches,
                    COUNT(*) FILTER (WHERE exit_code = 2) AS warn_batches,
                    COUNT(*) FILTER (WHERE exit_code = 3) AS fail_batches,
                    COALESCE(SUM(unique_records), 0) AS total_records
                FROM pdl_batches
                """
            ).fetchone()
            offset = (page - 1) * page_size
            rows = conn.execute(
                f'SELECT * FROM pdl_batches {where_sql} ORDER BY started_at DESC, run_id COLLATE "C" DESC LIMIT %s OFFSET %s',
                [*params, page_size, offset],
            ).fetchall()

        items: list[dict[str, Any]] = []
        for r in rows:
            payload = dict(r["run_payload"]) if isinstance(r.get("run_payload"), dict) else {}
            payload["run_id"] = r["run_id"]
            payload["source_id"] = r["source_id"]
            payload["domain"] = r["domain"]
            payload["flow_version"] = r["flow_version"]
            payload["pinned_version"] = r["pinned_version"]
            payload["mode"] = r["mode"]
            payload["exit_code"] = r["exit_code"]
            payload["gate_decision"] = r["gate_decision"]
            payload["duration_ms"] = r["duration_ms"]
            payload["site_requests"] = r["site_requests"]
            payload["model_calls"] = r["model_calls"]
            payload["started_at"] = _iso_from_db(r.get("started_at"))
            payload["finished_at"] = _iso_from_db(r.get("finished_at"))
            payload["quality_summary"] = r.get("quality_summary") or payload.get("quality_summary") or {}
            items.append(payload)

        return {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": max(1, math.ceil(total / page_size)) if total else 1,
            "stats": {
                "total_batches": int(stats_row["total_batches"]),
                "ok_batches": int(stats_row["ok_batches"]),
                "warn_batches": int(stats_row["warn_batches"]),
                "fail_batches": int(stats_row["fail_batches"]),
                "total_records": int(stats_row["total_records"]),
            },
        }

    def query_batch_records(
        self,
        run_id: str,
        *,
        anomalies_only: bool = False,
        q: str | None = None,
        page: int = 1,
        page_size: int = 10,
    ) -> dict[str, Any]:
        page = max(1, int(page))
        page_size = max(1, min(100, int(page_size)))
        where = ["run_id = %s"]
        params: list[Any] = [run_id]
        if anomalies_only:
            where.append("has_anomalies = TRUE")
        if q:
            like = _literal_search(q)
            where.append("(record_id ILIKE %s OR title ILIKE %s OR record_json::text ILIKE %s)")
            params.extend([like, like, like])
        where_sql = f"WHERE {' AND '.join(where)}"

        with self._connect() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            total = int(conn.execute(f"SELECT COUNT(*) AS cnt FROM pdl_clean_records {where_sql}", params).fetchone()["cnt"])
            stats = conn.execute(
                "SELECT COUNT(*) AS indexed, COUNT(*) FILTER (WHERE has_anomalies) AS anomalies "
                "FROM pdl_clean_records WHERE run_id = %s",
                (run_id,),
            ).fetchone()
            offset = (page - 1) * page_size
            rows = conn.execute(
                f"SELECT record_json FROM pdl_clean_records {where_sql} ORDER BY has_anomalies DESC, record_id COLLATE \"C\" ASC LIMIT %s OFFSET %s",
                [*params, page_size, offset],
            ).fetchall()

        return {
            "items": [r["record_json"] for r in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": max(1, math.ceil(total / page_size)) if total else 1,
            "anomaly_count": int(stats["anomalies"]),
            "indexed_count": int(stats["indexed"]),
        }

    def load_domain_records(self, domain: str, run_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """Read dimensions and page input from a single snapshot, before any filtering."""
        grouped: dict[str, list[dict[str, Any]]] = {rid: [] for rid in run_ids}
        if run_ids:
            with self._connect() as conn:
                for row in conn.execute(
                    'SELECT run_id, record_json FROM pdl_clean_records WHERE domain = %s AND run_id = ANY(%s) '
                    'ORDER BY run_id, record_id COLLATE "C"',
                    (domain, run_ids),
                ):
                    grouped[row["run_id"]].append(row["record_json"])
        return grouped

    def query_domain_records(
        self,
        domain: str,
        run_ids: list[str],
        *,
        source_id: str | None = None,
        q: str | None = None,
        page: int = 1,
        page_size: int = 10,
    ) -> dict[str, Any]:
        page = max(1, int(page))
        page_size = max(1, min(100, int(page_size)))
        if not run_ids:
            return {"items": [], "total": 0, "page": page, "page_size": page_size, "total_pages": 1}
        where = ["domain = %s", "run_id = ANY(%s)"]
        params: list[Any] = [domain, run_ids]
        if source_id:
            where.append("source_id = %s")
            params.append(source_id)
        if q:
            like = _literal_search(q)
            where.append("(record_id ILIKE %s OR title ILIKE %s OR record_json::text ILIKE %s)")
            params.extend([like, like, like])
        where_sql = f"WHERE {' AND '.join(where)}"

        with self._connect() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            total = int(conn.execute(f"SELECT COUNT(*) AS cnt FROM pdl_clean_records {where_sql}", params).fetchone()["cnt"])
            offset = (page - 1) * page_size
            rows = conn.execute(
                f"SELECT record_json FROM pdl_clean_records {where_sql} ORDER BY source_id COLLATE \"C\" ASC, record_id COLLATE \"C\" ASC LIMIT %s OFFSET %s",
                [*params, page_size, offset],
            ).fetchall()

        return {
            "items": [r["record_json"] for r in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": max(1, math.ceil(total / page_size)) if total else 1,
        }
