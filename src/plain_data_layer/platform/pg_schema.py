"""PostgreSQL schema DDL, constants, optional psycopg import, and config/value helpers."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from ..runner.utils import _atomic_write_text

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb

    HAS_PSYCOPG = True
except ImportError:  # pragma: no cover - optional runtime dependency fallback
    psycopg = None  # type: ignore[assignment]
    dict_row = None  # type: ignore[assignment]
    Jsonb = None  # type: ignore[assignment]
    HAS_PSYCOPG = False

SCHEMA_VERSION = 2
_DISABLED_DSN_VALUES = {"disabled", "off", "none", "false", "0"}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS pdl_schema_meta (
    key TEXT PRIMARY KEY,
    value JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS pdl_sources (
    source_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    domain TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    active_version TEXT,
    active_batch_id TEXT,
    version_history JSONB NOT NULL DEFAULT '[]'::jsonb,
    meta JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pdl_sources_domain
    ON pdl_sources (domain, source_id);

CREATE TABLE IF NOT EXISTS pdl_source_versions (
    source_id TEXT NOT NULL REFERENCES pdl_sources(source_id) ON DELETE CASCADE,
    version TEXT NOT NULL,
    target_version INTEGER NOT NULL DEFAULT 1,
    package_dir TEXT NOT NULL,
    manifest_sha256 TEXT NOT NULL DEFAULT '',
    required_capabilities JSONB NOT NULL DEFAULT '["http"]'::jsonb,
    template_versions JSONB NOT NULL DEFAULT '{}'::jsonb,
    dual_verify JSONB,
    status TEXT NOT NULL DEFAULT 'accepted',
    note TEXT NOT NULL DEFAULT '',
    registered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (source_id, version)
);

CREATE TABLE IF NOT EXISTS pdl_batches (
    run_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT '',
    flow_version TEXT NOT NULL DEFAULT '',
    pinned_version TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'run',
    batch_label TEXT,
    batch_dir TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    gate_decision TEXT NOT NULL DEFAULT '',
    unique_records INTEGER NOT NULL DEFAULT 0,
    clean_records INTEGER NOT NULL DEFAULT 0,
    completed_pages INTEGER NOT NULL DEFAULT 0,
    global_coverage DOUBLE PRECISION,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    site_requests INTEGER NOT NULL DEFAULT 0,
    model_calls INTEGER NOT NULL DEFAULT 0,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    quality_summary JSONB NOT NULL DEFAULT '{}'::jsonb,
    run_payload JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_pdl_batches_started_at
    ON pdl_batches (started_at DESC);
CREATE INDEX IF NOT EXISTS idx_pdl_batches_source_started
    ON pdl_batches (source_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_pdl_batches_exit_started
    ON pdl_batches (exit_code, started_at DESC);

CREATE TABLE IF NOT EXISTS pdl_clean_records (
    run_id TEXT NOT NULL REFERENCES pdl_batches(run_id) ON DELETE CASCADE,
    record_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    cities JSONB NOT NULL DEFAULT '[]'::jsonb,
    keywords JSONB NOT NULL DEFAULT '[]'::jsonb,
    has_anomalies BOOLEAN NOT NULL DEFAULT FALSE,
    anomalies JSONB NOT NULL DEFAULT '[]'::jsonb,
    raw_refs JSONB NOT NULL DEFAULT '[]'::jsonb,
    record_json JSONB NOT NULL,
    collected_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (run_id, record_id)
);
CREATE INDEX IF NOT EXISTS idx_pdl_clean_records_source_run
    ON pdl_clean_records (source_id, run_id);
CREATE INDEX IF NOT EXISTS idx_pdl_clean_records_domain_run
    ON pdl_clean_records (domain, run_id);
CREATE INDEX IF NOT EXISTS idx_pdl_clean_records_run_anomalies
    ON pdl_clean_records (run_id, has_anomalies);

CREATE TABLE IF NOT EXISTS pdl_in_flight (
    platform_batch_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    pinned_version TEXT NOT NULL,
    package_dir TEXT NOT NULL,
    baseline_batch_id TEXT,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE pdl_in_flight ADD COLUMN IF NOT EXISTS payload JSONB NOT NULL DEFAULT '{}'::jsonb;

CREATE TABLE IF NOT EXISTS pdl_nodes (
    node_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    mode TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    endpoint TEXT NOT NULL DEFAULT '',
    proxy_url TEXT NOT NULL DEFAULT '',
    server_hint TEXT NOT NULL DEFAULT '',
    relay_node_id TEXT,
    exit_node_id TEXT,
    capabilities JSONB NOT NULL DEFAULT '[]'::jsonb,
    max_concurrency INTEGER NOT NULL DEFAULT 4,
    rate_limit_rps INTEGER NOT NULL DEFAULT 10,
    extra JSONB NOT NULL DEFAULT '{}'::jsonb,
    sort_order INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS pdl_schedules (
    schedule_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    name TEXT NOT NULL,
    cron TEXT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    next_run_at TIMESTAMPTZ,
    last_run_at TIMESTAMPTZ,
    last_exit_code INTEGER,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE pdl_schedules ADD COLUMN IF NOT EXISTS last_error TEXT;
CREATE INDEX IF NOT EXISTS idx_pdl_schedules_source
    ON pdl_schedules (source_id);

CREATE TABLE IF NOT EXISTS pdl_agent_invocations (
    id BIGSERIAL PRIMARY KEY,
    session_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    trigger TEXT NOT NULL,
    initiated_by TEXT NOT NULL,
    invoked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS pdl_agent_sessions (
    session_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'intake',
    initiated_by TEXT NOT NULL DEFAULT 'user',
    source_id TEXT NOT NULL DEFAULT '',
    domain TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'idle',
    active_role TEXT NOT NULL DEFAULT '',
    progress_message TEXT NOT NULL DEFAULT '',
    ticket_count INTEGER NOT NULL DEFAULT 0,
    decision_count INTEGER NOT NULL DEFAULT 0,
    meta JSONB NOT NULL DEFAULT '{}'::jsonb,
    target JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS pdl_agent_events (
    id BIGSERIAL PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES pdl_agent_sessions(session_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    ticket_id TEXT NOT NULL DEFAULT '',
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (session_id, seq)
);
"""

TABLE_NAMES = (
    "pdl_sources",
    "pdl_source_versions",
    "pdl_batches",
    "pdl_clean_records",
    "pdl_in_flight",
    "pdl_nodes",
    "pdl_schedules",
    "pdl_agent_invocations",
    "pdl_agent_sessions",
    "pdl_agent_events",
)

DEFAULT_PG_CONFIG: dict[str, Any] = {
    "enabled": True,
    "host": "127.0.0.1",
    "port": 5432,
    "dbname": "plain_data_layer",
    "user": "pdl",
    "password": "",
    "connect_timeout": 3,
    "sslmode": "prefer",
}

_KNOWN_BATCH_TOP_KEYS = {
    "run_id",
    "source_id",
    "domain",
    "flow_version",
    "pinned_version",
    "mode",
    "batch_label",
    "batch_dir",
    "exit_code",
    "gate_decision",
    "unique_records",
    "clean_records",
    "completed_pages",
    "global_coverage",
    "duration_ms",
    "site_requests",
    "model_calls",
    "started_at",
    "finished_at",
    "quality_summary",
}

_KNOWN_NODE_KEYS = {
    "node_id",
    "name",
    "mode",
    "role",
    "enabled",
    "endpoint",
    "proxy_url",
    "server_hint",
    "relay_node_id",
    "exit_node_id",
    "capabilities",
    "max_concurrency",
    "rate_limit_rps",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _ts_or_none(val: Any) -> str | None:
    if val is None or val == "":
        return None
    return str(val)


def _iso_from_db(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return str(val)


def _jsonb(val: Any) -> Any:
    if Jsonb is not None:
        return Jsonb(val)
    return json.dumps(val, ensure_ascii=False)


def _read_json_safe(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _read_jsonl_safe(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if s:
                out.append(json.loads(s))
    except Exception:
        return out
    return out


def _mask_config(cfg: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in cfg.items() if k != "password"}
    out["password_set"] = bool(cfg.get("password"))
    return out


def load_db_config(config_path: str | Path) -> dict[str, Any]:
    """Load PostgreSQL connection config from YAML, applying safe defaults."""
    path = Path(config_path)
    cfg = dict(DEFAULT_PG_CONFIG)
    if path.exists():
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            pg = raw.get("postgres") if isinstance(raw, dict) else {}
            if isinstance(pg, dict):
                for key in DEFAULT_PG_CONFIG:
                    if key in pg and pg[key] is not None:
                        cfg[key] = pg[key]
        except Exception:
            pass
    cfg["enabled"] = bool(cfg.get("enabled", True))
    cfg["port"] = int(cfg.get("port") or 5432)
    cfg["connect_timeout"] = max(1, int(cfg.get("connect_timeout") or 3))
    cfg["host"] = str(cfg.get("host") or "127.0.0.1")
    cfg["dbname"] = str(cfg.get("dbname") or "plain_data_layer")
    cfg["user"] = str(cfg.get("user") or "pdl")
    cfg["password"] = str(cfg.get("password") or "")
    cfg["sslmode"] = str(cfg.get("sslmode") or "prefer")
    return cfg


def save_db_config(config_path: str | Path, updates: dict[str, Any]) -> dict[str, Any]:
    """Persist PostgreSQL config updates while preserving existing password if blank."""
    path = Path(config_path)
    current = load_db_config(path)
    pg_upd = updates.get("postgres") if isinstance(updates.get("postgres"), dict) else updates

    for key in ("enabled", "host", "port", "dbname", "user", "connect_timeout", "sslmode"):
        if key in pg_upd and pg_upd[key] is not None:
            if key == "enabled":
                current[key] = bool(pg_upd[key])
            elif key in ("port", "connect_timeout"):
                current[key] = int(pg_upd[key])
            else:
                val = str(pg_upd[key]).strip()
                if val:
                    current[key] = val

    if "password" in pg_upd and pg_upd["password"] is not None:
        pwd = str(pg_upd["password"])
        if pwd != "":
            current["password"] = pwd

    path.parent.mkdir(parents=True, exist_ok=True)
    header = "# PostgreSQL 数据库连接配置（支持通过环境变量 PDL_PG_DSN 或 DATABASE_URL 覆盖）\n"
    body = yaml.safe_dump({"postgres": current}, allow_unicode=True, sort_keys=False)
    _atomic_write_text(path, header + body)
    return current


def build_dsn_from_config(cfg: dict[str, Any]) -> str:
    """Build a libpq key=value connection string from normalized config dict."""
    parts = [
        f"host={cfg.get('host', '127.0.0.1')}",
        f"port={int(cfg.get('port', 5432))}",
        f"dbname={cfg.get('dbname', 'plain_data_layer')}",
        f"user={cfg.get('user', 'pdl')}",
        f"connect_timeout={max(1, int(cfg.get('connect_timeout', 3)))}",
    ]
    pwd = cfg.get("password", "")
    if pwd:
        # Escape single quotes and backslashes for libpq conninfo
        escaped = str(pwd).replace("\\", "\\\\").replace("'", "\\'")
        parts.append(f"password='{escaped}'")
    sslmode = cfg.get("sslmode")
    if sslmode:
        parts.append(f"sslmode={sslmode}")
    return " ".join(parts)


def resolve_pg_dsn(config_path: str | Path, explicit_dsn: str | None = None) -> tuple[str | None, str]:
    """Resolve effective PostgreSQL DSN and its source label."""
    if explicit_dsn is not None:
        ds = explicit_dsn.strip()
        if ds.lower() in _DISABLED_DSN_VALUES or not ds:
            return None, "disabled"
        return ds, "explicit"

    for env_name in ("PDL_PG_DSN", "DATABASE_URL"):
        val = os.environ.get(env_name, "").strip()
        if val:
            if val.lower() in _DISABLED_DSN_VALUES:
                return None, f"env:{env_name}:disabled"
            return val, f"env:{env_name}"

    cfg = load_db_config(config_path)
    if not cfg.get("enabled", True):
        return None, "config:disabled"
    return build_dsn_from_config(cfg), "config"
