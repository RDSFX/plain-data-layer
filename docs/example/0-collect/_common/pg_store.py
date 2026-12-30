"""
0-collect/_common/pg_store.py

Minimalist PostgreSQL connection & schema bootstrap helper for data-flow.
Reads `.config/database.yaml` (or `DATAFLOW_PG_DSN` env var) and ensures
core metadata and shared detail cache tables exist:
- `pipeline_runs`: execution lineage across stages 0 -> 1 -> 2 -> 3
- `detail_cache`: multi-source incremental detail cache (JSONB) keyed by
  `(source_id, item_id)` with `version_key` invalidation.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import psycopg
import yaml

BASE_DIR = Path(__file__).resolve().parents[2]
DB_CONFIG_PATH = BASE_DIR / ".config" / "database.yaml"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS pipeline_runs (
    id BIGSERIAL PRIMARY KEY,
    batch_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    source_id TEXT NOT NULL,
    status TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    summary_json TEXT,
    executed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    requires_receipt BOOLEAN
);

CREATE INDEX IF NOT EXISTS idx_pipeline_runs_source_stage
    ON pipeline_runs (source_id, stage, executed_at DESC);

CREATE TABLE IF NOT EXISTS detail_cache (
    source_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    version_key TEXT NOT NULL DEFAULT '',
    detail_json JSONB NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (source_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_detail_cache_source_fetched
    ON detail_cache (source_id, fetched_at DESC);
"""


def get_dsn() -> str:
    env_dsn = os.environ.get("DATAFLOW_PG_DSN", "").strip()
    if env_dsn:
        return env_dsn
    cfg = yaml.safe_load(DB_CONFIG_PATH.read_text(encoding="utf-8"))
    pg = cfg.get("postgres") or {}
    host = pg.get("host", "127.0.0.1")
    port = pg.get("port", 5432)
    dbname = pg.get("dbname", "data_flow")
    user = pg.get("user", "dataflow")
    password = pg.get("password", "")
    timeout = pg.get("connect_timeout", 5)
    return f"host={host} port={port} dbname={dbname} user={user} password={password} connect_timeout={timeout}"


@contextmanager
def get_conn() -> Iterator[psycopg.Connection[Any]]:
    conn = psycopg.connect(get_dsn())
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_schema(conn, *additional_schemas: str) -> None:
    """Install the requested schemas in the caller's transaction."""
    if additional_schemas:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('data-flow.bootstrap'), 1)")
    for schema in (SCHEMA_SQL, *additional_schemas):
        conn.execute(schema)


def init_schema(*additional_schemas: str) -> None:
    with get_conn() as conn:
        create_schema(conn, *additional_schemas)


def log_pipeline_run(
    batch_id: str,
    stage: str,
    source_id: str,
    status: str,
    duration_ms: int,
    summary_json: str,
    executed_at: str,
) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO pipeline_runs
                    (batch_id, stage, source_id, status, duration_ms, summary_json, executed_at, requires_receipt)
                VALUES (%s, %s, %s, %s, %s, %s, %s, true)
                """,
                (batch_id, stage, source_id, status, duration_ms, summary_json, executed_at),
            )
