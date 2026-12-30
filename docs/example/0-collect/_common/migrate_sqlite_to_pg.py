"""
0-collect/_common/migrate_sqlite_to_pg.py

One-time migration helper: copies existing legacy SQLite records
(`.data/_meta.sqlite` and `.data/0-raw/*/detail_cache.sqlite`) into PostgreSQL,
then removes the legacy `.sqlite` files.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from detail_cache import DetailCache
from pg_store import get_conn, init_schema

BASE_DIR = Path(__file__).resolve().parents[2]


def migrate() -> None:
    init_schema()

    # 1. Migrate legacy _meta.sqlite -> pipeline_runs (idempotent)
    meta_db = BASE_DIR / ".data" / "_meta.sqlite"
    if meta_db.exists():
        sconn = sqlite3.connect(meta_db)
        try:
            rows = list(
                sconn.execute(
                    "SELECT batch_id, stage, source_id, status, duration_ms, summary_json, executed_at FROM pipeline_runs"
                )
            )
        finally:
            sconn.close()
        with get_conn() as pconn:
            with pconn.cursor() as cur:
                existing_batches = {
                    r[0] for r in cur.execute("SELECT DISTINCT batch_id FROM pipeline_runs").fetchall()
                }
                new_rows = [r for r in rows if r[0] not in existing_batches]
                if new_rows:
                    cur.executemany(
                        """
                        INSERT INTO pipeline_runs (batch_id, stage, source_id, status, duration_ms, summary_json, executed_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        new_rows,
                    )
        meta_db.unlink()
        print(f"Migrated {len(new_rows)} new rows from _meta.sqlite -> PostgreSQL `pipeline_runs` and removed _meta.sqlite")

    # 2. Migrate legacy detail_cache.sqlite -> detail_cache
    legacy_caches = [
        ("meituan_jobs", BASE_DIR / ".data" / "0-raw" / "meituan_jobs" / "detail_cache.sqlite", "job_details", "job_union_id", "refresh_time"),
        ("pingan_jobs", BASE_DIR / ".data" / "0-raw" / "pingan_jobs" / "detail_cache.sqlite", "position_details", "position_id", "updated_date"),
    ]
    for sid, db_path, tbl, id_col, ver_col in legacy_caches:
        if not db_path.exists():
            continue
        sconn = sqlite3.connect(db_path)
        try:
            raw_rows = list(sconn.execute(f"SELECT {id_col}, {ver_col}, detail_json, fetched_at FROM {tbl}"))
        finally:
            sconn.close()
        parsed = [(str(iid), str(ver or ""), json.loads(djson), str(ts)) for iid, ver, djson, ts in raw_rows]
        count = DetailCache(sid).upsert_many(parsed)
        db_path.unlink()
        print(f"Migrated {count} detail cache rows for `{sid}` -> PostgreSQL `detail_cache` and removed {db_path.name}")


if __name__ == "__main__":
    migrate()
