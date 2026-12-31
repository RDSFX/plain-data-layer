"""PostgreSQL storage backend for plain-data-layer platform layer.

NOTE: This module belongs strictly to `platform/` and must NEVER be imported by `runner/`,
ensuring exported flow packages remain 100% pure Python stdlib and zero-dependency.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import yaml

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

SCHEMA_VERSION = 1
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
    path.write_text(header + body, encoding="utf-8")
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


class PostgresStore:
    """PostgreSQL store for platform metadata, batches, clean records, and agent sessions."""

    def __init__(
        self,
        project_root: str | Path,
        *,
        config_path: str | Path | None = None,
        dsn: str | None = None,
        enabled: bool = True,
    ) -> None:
        self.root = Path(project_root).resolve()
        self.config_path = Path(config_path).resolve() if config_path else (self.root / "config" / "database.yaml")
        self._explicit_dsn = dsn
        self._enabled_flag = enabled
        self._lock = threading.Lock()
        self._connected = False
        self._server_version = ""
        self._latency_ms: int | None = None
        self._last_checked_at: str | None = None
        self._last_error: str | None = None
        self._dsn_source = "disabled"
        self._tables: dict[str, int] = {t: 0 for t in TABLE_NAMES}

    @property
    def connected(self) -> bool:
        return self._connected

    def record_error(self, context: str, exc: Exception) -> str:
        detail = str(exc).strip().splitlines()[0] if str(exc) else exc.__class__.__name__
        msg = f"{context}: {detail}"
        self._last_error = msg
        self._last_checked_at = _now_iso()
        return msg

    def effective_dsn(self) -> tuple[str | None, str]:
        if not self._enabled_flag:
            return None, "disabled"
        return resolve_pg_dsn(self.config_path, self._explicit_dsn)

    @contextmanager
    def _connect(self, dsn: str | None = None) -> Iterator[Any]:
        if not HAS_PSYCOPG:
            raise RuntimeError("psycopg is not installed; run `pip install 'psycopg[binary]>=3.2.0'`")
        target_dsn = dsn
        if target_dsn is None:
            target_dsn, _ = self.effective_dsn()
        if not target_dsn:
            raise RuntimeError("PostgreSQL is disabled by configuration")
        conn = psycopg.connect(target_dsn, row_factory=dict_row)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self, conn: Any) -> None:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('plain_data_layer.bootstrap'), 1)")
        conn.execute(SCHEMA_SQL)
        conn.execute(
            """
            INSERT INTO pdl_schema_meta (key, value, updated_at)
            VALUES ('schema_version', %s, NOW())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
            """,
            (_jsonb({"version": SCHEMA_VERSION}),),
        )

    def _refresh_table_counts(self, conn: Any) -> dict[str, int]:
        counts: dict[str, int] = {}
        for tbl in TABLE_NAMES:
            row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {tbl}").fetchone()
            counts[tbl] = int(row["cnt"]) if row else 0
        return counts

    def probe(self, *, force: bool = False) -> bool:
        if not self._enabled_flag:
            self._connected = False
            self._dsn_source = "disabled"
            self._last_error = None
            return False
        dsn, source = self.effective_dsn()
        self._dsn_source = source
        self._last_checked_at = _now_iso()
        if not dsn:
            self._connected = False
            self._last_error = None
            return False
        if not HAS_PSYCOPG:
            self._connected = False
            self._last_error = "psycopg package not installed"
            return False
        if self._connected and not force:
            return True

        t0 = time.monotonic()
        try:
            with self._connect(dsn) as conn:
                self.init_schema(conn)
                ver_row = conn.execute("SHOW server_version").fetchone()
                self._server_version = str(ver_row["server_version"]) if ver_row else ""
                self._tables = self._refresh_table_counts(conn)
            self._latency_ms = int((time.monotonic() - t0) * 1000)
            self._connected = True
            self._last_error = None
            return True
        except Exception as exc:
            self._latency_ms = int((time.monotonic() - t0) * 1000)
            self._connected = False
            self._last_error = str(exc).strip().splitlines()[0] if str(exc) else exc.__class__.__name__
            return False

    def is_empty(self) -> bool:
        with self._connect() as conn:
            for tbl in ("pdl_sources", "pdl_batches", "pdl_nodes", "pdl_schedules"):
                row = conn.execute(f"SELECT 1 FROM {tbl} LIMIT 1").fetchone()
                if row is not None:
                    return False
        return True

    def test_connection(self, cfg_override: dict[str, Any] | None = None) -> dict[str, Any]:
        if not HAS_PSYCOPG:
            return {"ok": False, "error": "psycopg 未安装", "latency_ms": None}
        if cfg_override:
            base = load_db_config(self.config_path)
            pg_ovr = cfg_override.get("postgres") if isinstance(cfg_override.get("postgres"), dict) else cfg_override
            for key in ("host", "port", "dbname", "user", "connect_timeout", "sslmode"):
                if key in pg_ovr and pg_ovr[key] not in (None, ""):
                    base[key] = int(pg_ovr[key]) if key in ("port", "connect_timeout") else str(pg_ovr[key]).strip()
            if pg_ovr.get("password"):
                base["password"] = str(pg_ovr["password"])
            dsn = build_dsn_from_config(base)
        else:
            dsn, _ = resolve_pg_dsn(self.config_path, self._explicit_dsn)
            if not dsn:
                return {"ok": False, "error": "PostgreSQL 当前已禁用", "latency_ms": None}

        t0 = time.monotonic()
        try:
            with self._connect(dsn) as conn:
                ver_row = conn.execute("SHOW server_version").fetchone()
                ver = str(ver_row["server_version"]) if ver_row else ""
            ms = int((time.monotonic() - t0) * 1000)
            return {"ok": True, "server_version": ver, "latency_ms": ms}
        except Exception as exc:
            ms = int((time.monotonic() - t0) * 1000)
            msg = str(exc).strip().splitlines()[0] if str(exc) else exc.__class__.__name__
            return {"ok": False, "error": msg, "latency_ms": ms}

    def status(self) -> dict[str, Any]:
        cfg = load_db_config(self.config_path)
        try:
            rel_cfg = str(self.config_path.relative_to(self.root).as_posix())
        except ValueError:
            rel_cfg = str(self.config_path)
        return {
            "enabled": bool(self._enabled_flag and cfg.get("enabled", True)),
            "psycopg_installed": HAS_PSYCOPG,
            "connected": self._connected,
            "backend": "postgresql" if self._connected else "json_fallback",
            "dsn_source": self._dsn_source,
            "schema_version": SCHEMA_VERSION,
            "server_version": self._server_version,
            "latency_ms": self._latency_ms,
            "last_checked_at": self._last_checked_at,
            "last_error": self._last_error,
            "config_file": rel_cfg,
            "config": _mask_config(cfg),
            "tables": dict(self._tables),
        }

    # ---------------- Snapshot Persistence ----------------
    def save_state_snapshot(self, state: dict[str, Any]) -> None:
        """Transactionally upsert canonical platform state into PostgreSQL."""
        sources: dict[str, Any] = state.get("sources") or {}
        batches: dict[str, Any] = state.get("batches") or {}
        in_flight: dict[str, Any] = state.get("in_flight") or {}
        nodes: list[dict[str, Any]] = state.get("nodes") or []
        schedules: list[dict[str, Any]] = state.get("schedules") or []
        invocations: list[dict[str, Any]] = state.get("agent_invocations") or []

        with self._lock, self._connect() as conn:
            # 1. Sources & versions
            existing_sids = {r["source_id"] for r in conn.execute("SELECT source_id FROM pdl_sources").fetchall()}
            keep_sids = set(sources.keys())
            for stale_sid in existing_sids - keep_sids:
                conn.execute("DELETE FROM pdl_sources WHERE source_id = %s", (stale_sid,))

            for sid, src in sources.items():
                meta = {
                    k: v
                    for k, v in src.items()
                    if k
                    not in (
                        "source_id",
                        "name",
                        "domain",
                        "url",
                        "active_version",
                        "active_batch_id",
                        "versions",
                        "version_history",
                    )
                }
                conn.execute(
                    """
                    INSERT INTO pdl_sources
                        (source_id, name, domain, url, active_version, active_batch_id, version_history, meta, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (source_id) DO UPDATE SET
                        name = EXCLUDED.name,
                        domain = EXCLUDED.domain,
                        url = EXCLUDED.url,
                        active_version = EXCLUDED.active_version,
                        active_batch_id = EXCLUDED.active_batch_id,
                        version_history = EXCLUDED.version_history,
                        meta = EXCLUDED.meta,
                        updated_at = NOW()
                    """,
                    (
                        sid,
                        str(src.get("name") or sid),
                        str(src.get("domain") or "recruitment"),
                        str(src.get("url") or ""),
                        src.get("active_version"),
                        src.get("active_batch_id"),
                        _jsonb(src.get("version_history") or []),
                        _jsonb(meta),
                    ),
                )
                vers: dict[str, Any] = src.get("versions") or {}
                for ver, vinfo in vers.items():
                    conn.execute(
                        """
                        INSERT INTO pdl_source_versions
                            (source_id, version, target_version, package_dir, manifest_sha256,
                             required_capabilities, template_versions, dual_verify, status, note, registered_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s::timestamptz, NOW()))
                        ON CONFLICT (source_id, version) DO UPDATE SET
                            target_version = EXCLUDED.target_version,
                            package_dir = EXCLUDED.package_dir,
                            manifest_sha256 = EXCLUDED.manifest_sha256,
                            required_capabilities = EXCLUDED.required_capabilities,
                            template_versions = EXCLUDED.template_versions,
                            dual_verify = EXCLUDED.dual_verify,
                            status = EXCLUDED.status,
                            note = EXCLUDED.note
                        """,
                        (
                            sid,
                            str(ver),
                            int(vinfo.get("target_version") or 1),
                            str(vinfo.get("package_dir") or ""),
                            str(vinfo.get("manifest_sha256") or ""),
                            _jsonb(vinfo.get("required_capabilities") or ["http"]),
                            _jsonb(vinfo.get("template_versions") or {}),
                            _jsonb(vinfo["dual_verify"]) if vinfo.get("dual_verify") is not None else None,
                            str(vinfo.get("status") or "accepted"),
                            str(vinfo.get("note") or ""),
                            _ts_or_none(vinfo.get("registered_at")),
                        ),
                    )

            # 2. Batches
            for run_id, b in batches.items():
                qs = b.get("quality_summary") or {}
                sid = str(b.get("source_id") or "")
                dom = str(b.get("domain") or (sources.get(sid) or {}).get("domain") or "")
                conn.execute(
                    """
                    INSERT INTO pdl_batches
                        (run_id, source_id, domain, flow_version, pinned_version, mode, batch_label,
                         batch_dir, exit_code, gate_decision, unique_records, clean_records,
                         completed_pages, global_coverage, duration_ms, site_requests, model_calls,
                         started_at, finished_at, quality_summary, run_payload)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                            COALESCE(%s::timestamptz, NOW()), %s::timestamptz, %s, %s)
                    ON CONFLICT (run_id) DO UPDATE SET
                        source_id = EXCLUDED.source_id,
                        domain = EXCLUDED.domain,
                        flow_version = EXCLUDED.flow_version,
                        pinned_version = EXCLUDED.pinned_version,
                        mode = EXCLUDED.mode,
                        batch_label = EXCLUDED.batch_label,
                        batch_dir = EXCLUDED.batch_dir,
                        exit_code = EXCLUDED.exit_code,
                        gate_decision = EXCLUDED.gate_decision,
                        unique_records = EXCLUDED.unique_records,
                        clean_records = EXCLUDED.clean_records,
                        completed_pages = EXCLUDED.completed_pages,
                        global_coverage = EXCLUDED.global_coverage,
                        duration_ms = EXCLUDED.duration_ms,
                        site_requests = EXCLUDED.site_requests,
                        model_calls = EXCLUDED.model_calls,
                        finished_at = EXCLUDED.finished_at,
                        quality_summary = EXCLUDED.quality_summary,
                        run_payload = EXCLUDED.run_payload
                    """,
                    (
                        run_id,
                        sid,
                        dom,
                        str(b.get("flow_version") or ""),
                        str(b.get("pinned_version") or b.get("flow_version") or ""),
                        str(b.get("mode") or "run"),
                        b.get("batch_label"),
                        str(b.get("batch_dir") or ""),
                        int(b.get("exit_code") if b.get("exit_code") is not None else -1),
                        str(b.get("gate_decision") or qs.get("gate_decision") or ""),
                        int(qs.get("unique_records") if qs.get("unique_records") is not None else (b.get("unique_records") or 0)),
                        int(qs.get("clean_records") if qs.get("clean_records") is not None else (b.get("clean_records") or 0)),
                        int(qs.get("completed_pages") if qs.get("completed_pages") is not None else (b.get("completed_pages") or 0)),
                        qs.get("global_coverage"),
                        int(b.get("duration_ms") or 0),
                        int(b.get("site_requests") or 0),
                        int(b.get("model_calls") or 0),
                        _ts_or_none(b.get("started_at")),
                        _ts_or_none(b.get("finished_at")),
                        _jsonb(qs),
                        _jsonb(b),
                    ),
                )

            # 3. In-flight batches (reconcile exact set)
            conn.execute("DELETE FROM pdl_in_flight")
            for pbid, h in in_flight.items():
                conn.execute(
                    """
                    INSERT INTO pdl_in_flight
                        (platform_batch_id, source_id, pinned_version, package_dir, baseline_batch_id, started_at)
                    VALUES (%s, %s, %s, %s, %s, COALESCE(%s::timestamptz, NOW()))
                    """,
                    (
                        pbid,
                        str(h.get("source_id") or ""),
                        str(h.get("pinned_version") or ""),
                        str(h.get("package_dir") or ""),
                        h.get("baseline_batch_id"),
                        _ts_or_none(h.get("started_at")),
                    ),
                )

            # 4. Nodes (reconcile exact set, NEVER stores private credentials)
            conn.execute("DELETE FROM pdl_nodes")
            for idx, n in enumerate(nodes):
                extra = {k: v for k, v in n.items() if k not in _KNOWN_NODE_KEYS}
                conn.execute(
                    """
                    INSERT INTO pdl_nodes
                        (node_id, name, mode, role, enabled, endpoint, proxy_url, server_hint,
                         relay_node_id, exit_node_id, capabilities, max_concurrency, rate_limit_rps,
                         extra, sort_order, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                    """,
                    (
                        str(n["node_id"]),
                        str(n.get("name") or n["node_id"]),
                        str(n.get("mode") or "direct"),
                        str(n.get("role") or ""),
                        bool(n.get("enabled", True)),
                        str(n.get("endpoint") or ""),
                        str(n.get("proxy_url") or ""),
                        str(n.get("server_hint") or ""),
                        n.get("relay_node_id"),
                        n.get("exit_node_id"),
                        _jsonb(n.get("capabilities") or []),
                        int(n.get("max_concurrency") or 4),
                        int(n.get("rate_limit_rps") or 10),
                        _jsonb(extra),
                        idx,
                    ),
                )

            # 5. Schedules (reconcile exact set)
            conn.execute("DELETE FROM pdl_schedules")
            for sch in schedules:
                conn.execute(
                    """
                    INSERT INTO pdl_schedules
                        (schedule_id, source_id, name, cron, enabled, next_run_at, last_run_at, last_exit_code, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s::timestamptz, %s::timestamptz, %s, COALESCE(%s::timestamptz, NOW()))
                    """,
                    (
                        str(sch["schedule_id"]),
                        str(sch.get("source_id") or ""),
                        str(sch.get("name") or sch["schedule_id"]),
                        str(sch.get("cron") or "0 9 * * *"),
                        bool(sch.get("enabled", True)),
                        _ts_or_none(sch.get("next_run_at")),
                        _ts_or_none(sch.get("last_run_at")),
                        sch.get("last_exit_code"),
                        _ts_or_none(sch.get("created_at")),
                    ),
                )

            # 6. Agent invocations (append-safe reconcile by matching existing rows count)
            existing_inv_cnt = int(
                conn.execute("SELECT COUNT(*) AS cnt FROM pdl_agent_invocations").fetchone()["cnt"]
            )
            if len(invocations) < existing_inv_cnt:
                conn.execute("DELETE FROM pdl_agent_invocations")
                existing_inv_cnt = 0
            for inv in invocations[existing_inv_cnt:]:
                conn.execute(
                    """
                    INSERT INTO pdl_agent_invocations
                        (session_id, source_id, batch_id, trigger, initiated_by, invoked_at)
                    VALUES (%s, %s, %s, %s, %s, COALESCE(%s::timestamptz, NOW()))
                    """,
                    (
                        str(inv.get("session_id") or ""),
                        str(inv.get("source_id") or ""),
                        str(inv.get("batch_id") or ""),
                        str(inv.get("trigger") or "manual_revision"),
                        str(inv.get("initiated_by") or "human"),
                        _ts_or_none(inv.get("at")),
                    ),
                )

            self._tables = self._refresh_table_counts(conn)

    def load_state_snapshot(self) -> dict[str, Any]:
        """Load canonical state dict matching state.json format."""
        with self._lock, self._connect() as conn:
            sources: dict[str, Any] = {}
            for r in conn.execute("SELECT * FROM pdl_sources ORDER BY source_id").fetchall():
                extra = r.get("meta") if isinstance(r.get("meta"), dict) else {}
                sources[r["source_id"]] = {
                    **extra,
                    "source_id": r["source_id"],
                    "name": r["name"],
                    "domain": r["domain"],
                    "url": r["url"],
                    "active_version": r["active_version"],
                    "active_batch_id": r["active_batch_id"],
                    "versions": {},
                    "version_history": r.get("version_history") or [],
                }
            for vr in conn.execute("SELECT * FROM pdl_source_versions ORDER BY source_id, registered_at").fetchall():
                src = sources.get(vr["source_id"])
                if not src:
                    continue
                src["versions"][vr["version"]] = {
                    "version": vr["version"],
                    "target_version": vr["target_version"],
                    "package_dir": vr["package_dir"],
                    "manifest_sha256": vr["manifest_sha256"],
                    "required_capabilities": vr.get("required_capabilities") or ["http"],
                    "template_versions": vr.get("template_versions") or {},
                    "dual_verify": vr.get("dual_verify"),
                    "status": vr["status"],
                    "note": vr["note"],
                    "registered_at": _iso_from_db(vr.get("registered_at")),
                }

            batches: dict[str, Any] = {}
            for br in conn.execute("SELECT * FROM pdl_batches ORDER BY started_at DESC").fetchall():
                payload = dict(br["run_payload"]) if isinstance(br.get("run_payload"), dict) else {}
                payload.setdefault("run_id", br["run_id"])
                payload.setdefault("source_id", br["source_id"])
                payload.setdefault("flow_version", br["flow_version"])
                payload.setdefault("pinned_version", br["pinned_version"])
                payload.setdefault("mode", br["mode"])
                payload.setdefault("batch_label", br.get("batch_label"))
                payload.setdefault("batch_dir", br["batch_dir"])
                payload.setdefault("exit_code", br["exit_code"])
                payload.setdefault("gate_decision", br["gate_decision"])
                payload.setdefault("duration_ms", br["duration_ms"])
                payload.setdefault("site_requests", br["site_requests"])
                payload.setdefault("model_calls", br["model_calls"])
                payload.setdefault("started_at", _iso_from_db(br.get("started_at")))
                if br.get("finished_at") is not None:
                    payload.setdefault("finished_at", _iso_from_db(br.get("finished_at")))
                payload["quality_summary"] = br.get("quality_summary") or payload.get("quality_summary") or {}
                batches[br["run_id"]] = payload

            in_flight: dict[str, Any] = {}
            for ir in conn.execute("SELECT * FROM pdl_in_flight ORDER BY started_at").fetchall():
                in_flight[ir["platform_batch_id"]] = {
                    "platform_batch_id": ir["platform_batch_id"],
                    "source_id": ir["source_id"],
                    "pinned_version": ir["pinned_version"],
                    "package_dir": ir["package_dir"],
                    "baseline_batch_id": ir.get("baseline_batch_id"),
                    "started_at": _iso_from_db(ir.get("started_at")),
                }

            nodes: list[dict[str, Any]] = []
            for nr in conn.execute("SELECT * FROM pdl_nodes ORDER BY sort_order, node_id").fetchall():
                extra = dict(nr["extra"]) if isinstance(nr.get("extra"), dict) else {}
                item: dict[str, Any] = {
                    **extra,
                    "node_id": nr["node_id"],
                    "name": nr["name"],
                    "mode": nr["mode"],
                    "enabled": bool(nr["enabled"]),
                    "capabilities": nr.get("capabilities") or [],
                    "max_concurrency": int(nr["max_concurrency"]),
                    "rate_limit_rps": int(nr["rate_limit_rps"]),
                }
                if nr.get("role"):
                    item["role"] = nr["role"]
                if nr.get("endpoint"):
                    item["endpoint"] = nr["endpoint"]
                if nr.get("proxy_url"):
                    item["proxy_url"] = nr["proxy_url"]
                if nr.get("server_hint"):
                    item["server_hint"] = nr["server_hint"]
                if nr.get("relay_node_id"):
                    item["relay_node_id"] = nr["relay_node_id"]
                if nr.get("exit_node_id"):
                    item["exit_node_id"] = nr["exit_node_id"]
                nodes.append(item)

            schedules: list[dict[str, Any]] = []
            for sr in conn.execute("SELECT * FROM pdl_schedules ORDER BY created_at DESC").fetchall():
                schedules.append(
                    {
                        "schedule_id": sr["schedule_id"],
                        "source_id": sr["source_id"],
                        "name": sr["name"],
                        "cron": sr["cron"],
                        "enabled": bool(sr["enabled"]),
                        "next_run_at": _iso_from_db(sr.get("next_run_at")),
                        "last_run_at": _iso_from_db(sr.get("last_run_at")),
                        "last_exit_code": sr.get("last_exit_code"),
                        "created_at": _iso_from_db(sr.get("created_at")),
                    }
                )

            invocations: list[dict[str, Any]] = []
            for ar in conn.execute("SELECT * FROM pdl_agent_invocations ORDER BY id").fetchall():
                invocations.append(
                    {
                        "session_id": ar["session_id"],
                        "source_id": ar["source_id"],
                        "batch_id": ar["batch_id"],
                        "trigger": ar["trigger"],
                        "initiated_by": ar["initiated_by"],
                        "at": _iso_from_db(ar.get("invoked_at")),
                    }
                )

            self._tables = self._refresh_table_counts(conn)
            return {
                "sources": sources,
                "batches": batches,
                "in_flight": in_flight,
                "nodes": nodes,
                "schedules": schedules,
                "agent_invocations": invocations,
                "updated_at": _now_iso(),
            }

    # ---------------- Clean Records & Agent Sessions ----------------
    def ingest_batch_clean_records(
        self,
        run_id: str,
        source_id: str,
        domain: str,
        rows: list[dict[str, Any]],
    ) -> int:
        if not rows:
            return 0
        count = 0
        with self._lock, self._connect() as conn:
            for idx, r in enumerate(rows):
                rec_id = str(r.get("record_id") or r.get("job_id") or r.get("news_id") or f"{source_id}:{idx}")
                title = str(r.get("title") or r.get("name") or rec_id)
                cities = r.get("cities") if isinstance(r.get("cities"), list) else (
                    r.get("locations") if isinstance(r.get("locations"), list) else []
                )
                keywords = r.get("keywords") if isinstance(r.get("keywords"), list) else []
                anomalies = r.get("anomalies") if isinstance(r.get("anomalies"), list) else []
                raw_refs = r.get("raw_refs") if isinstance(r.get("raw_refs"), list) else []
                conn.execute(
                    """
                    INSERT INTO pdl_clean_records
                        (run_id, record_id, source_id, domain, title, cities, keywords,
                         has_anomalies, anomalies, raw_refs, record_json, collected_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s::timestamptz, NOW()))
                    ON CONFLICT (run_id, record_id) DO UPDATE SET
                        source_id = EXCLUDED.source_id,
                        domain = EXCLUDED.domain,
                        title = EXCLUDED.title,
                        cities = EXCLUDED.cities,
                        keywords = EXCLUDED.keywords,
                        has_anomalies = EXCLUDED.has_anomalies,
                        anomalies = EXCLUDED.anomalies,
                        raw_refs = EXCLUDED.raw_refs,
                        record_json = EXCLUDED.record_json
                    """,
                    (
                        run_id,
                        rec_id,
                        source_id,
                        domain,
                        title,
                        _jsonb(cities),
                        _jsonb(keywords),
                        bool(anomalies),
                        _jsonb(anomalies),
                        _jsonb(raw_refs),
                        _jsonb(r),
                        _ts_or_none(r.get("collected_at")),
                    ),
                )
                count += 1
            self._tables = self._refresh_table_counts(conn)
        return count

    def sync_session(
        self,
        session_meta: dict[str, Any],
        target: dict[str, Any] | None = None,
        events: list[dict[str, Any]] | None = None,
        *,
        ticket_count: int = 0,
        decision_count: int = 0,
    ) -> None:
        sid = str(session_meta["session_id"])
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO pdl_agent_sessions
                    (session_id, title, kind, initiated_by, source_id, domain, status, active_role,
                     progress_message, ticket_count, decision_count, meta, target, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        COALESCE(%s::timestamptz, NOW()), COALESCE(%s::timestamptz, NOW()))
                ON CONFLICT (session_id) DO UPDATE SET
                    title = EXCLUDED.title,
                    kind = EXCLUDED.kind,
                    initiated_by = EXCLUDED.initiated_by,
                    source_id = EXCLUDED.source_id,
                    domain = EXCLUDED.domain,
                    status = EXCLUDED.status,
                    active_role = EXCLUDED.active_role,
                    progress_message = EXCLUDED.progress_message,
                    ticket_count = EXCLUDED.ticket_count,
                    decision_count = EXCLUDED.decision_count,
                    meta = EXCLUDED.meta,
                    target = EXCLUDED.target,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    sid,
                    str(session_meta.get("title") or sid),
                    str(session_meta.get("kind") or "intake"),
                    str(session_meta.get("initiated_by") or "user"),
                    str(session_meta.get("source_id") or ""),
                    str(session_meta.get("domain") or ""),
                    str(session_meta.get("status") or "idle"),
                    str(session_meta.get("active_role") or ""),
                    str(session_meta.get("progress_message") or ""),
                    int(ticket_count),
                    int(decision_count),
                    _jsonb(session_meta),
                    _jsonb(target or {}),
                    _ts_or_none(session_meta.get("created_at")),
                    _ts_or_none(session_meta.get("updated_at")),
                ),
            )
            if events is not None:
                for idx, ev in enumerate(events, start=1):
                    data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
                    role = str(data.get("role") or data.get("target_role") or data.get("active_role") or "")
                    tid = str(data.get("ticket_id") or "")
                    conn.execute(
                        """
                        INSERT INTO pdl_agent_events (session_id, seq, event_type, role, ticket_id, payload, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s, COALESCE(%s::timestamptz, NOW()))
                        ON CONFLICT (session_id, seq) DO UPDATE SET
                            event_type = EXCLUDED.event_type,
                            role = EXCLUDED.role,
                            ticket_id = EXCLUDED.ticket_id,
                            payload = EXCLUDED.payload
                        """,
                        (
                            sid,
                            idx,
                            str(ev.get("type") or "event"),
                            role,
                            tid,
                            _jsonb(ev),
                            _ts_or_none(ev.get("timestamp")),
                        ),
                    )
            self._tables = self._refresh_table_counts(conn)

    def delete_session(self, session_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM pdl_agent_sessions WHERE session_id = %s", (session_id,))
            self._tables = self._refresh_table_counts(conn)

    def sync_from_disk(self, state: dict[str, Any], runs_dir: Path, sessions_dir: Path) -> dict[str, int]:
        """Idempotently migrate local state.json, clean.jsonl files, and sessions into PostgreSQL."""
        self.save_state_snapshot(state)
        sources = state.get("sources") or {}
        batches = state.get("batches") or {}
        records_synced = 0
        for run_id, b in batches.items():
            sid = str(b.get("source_id") or "")
            dom = str(b.get("domain") or (sources.get(sid) or {}).get("domain") or "")
            bdir = Path(b.get("batch_dir") or (runs_dir / sid / run_id))
            rows = _read_jsonl_safe(bdir / "clean.jsonl")
            if rows:
                records_synced += self.ingest_batch_clean_records(run_id, sid, dom, rows)

        sessions_synced = 0
        events_synced = 0
        if sessions_dir.exists():
            for sdir in sorted(sessions_dir.iterdir()):
                if not sdir.is_dir():
                    continue
                meta = _read_json_safe(sdir / "session.json")
                if not isinstance(meta, dict) or not meta.get("session_id"):
                    continue
                target = _read_json_safe(sdir / "target.json", {}) or {}
                events = _read_jsonl_safe(sdir / "events.jsonl")
                dispatches = _read_jsonl_safe(sdir / "dispatches.jsonl")
                decisions = _read_jsonl_safe(sdir / "decisions.jsonl")
                self.sync_session(
                    meta,
                    target,
                    events,
                    ticket_count=len(dispatches),
                    decision_count=len(decisions),
                )
                sessions_synced += 1
                events_synced += len(events)

        return {
            "sources": len(sources),
            "batches": len(batches),
            "clean_records": records_synced,
            "sessions": sessions_synced,
            "events": events_synced,
            "nodes": len(state.get("nodes") or []),
            "schedules": len(state.get("schedules") or []),
        }

    # ---------------- SQL-Backed Paginated Queries ----------------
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
            like = f"%{q.strip()}%"
            params.extend([like, like, like])
        where_sql = f"WHERE {' AND '.join(where)}" if where else ""

        with self._connect() as conn:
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
                f"SELECT * FROM pdl_batches {where_sql} ORDER BY started_at DESC LIMIT %s OFFSET %s",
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
            like = f"%{q.strip()}%"
            where.append("(record_id ILIKE %s OR title ILIKE %s OR record_json::text ILIKE %s)")
            params.extend([like, like, like])
        where_sql = f"WHERE {' AND '.join(where)}"

        with self._connect() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) AS cnt FROM pdl_clean_records {where_sql}", params).fetchone()["cnt"])
            anom_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) AS cnt FROM pdl_clean_records WHERE run_id = %s AND has_anomalies = TRUE",
                    (run_id,),
                ).fetchone()["cnt"]
            )
            offset = (page - 1) * page_size
            rows = conn.execute(
                f"SELECT record_json FROM pdl_clean_records {where_sql} ORDER BY has_anomalies DESC, record_id ASC LIMIT %s OFFSET %s",
                [*params, page_size, offset],
            ).fetchall()

        return {
            "items": [r["record_json"] for r in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": max(1, math.ceil(total / page_size)) if total else 1,
            "anomaly_count": anom_cnt,
        }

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
            like = f"%{q.strip()}%"
            where.append("(record_id ILIKE %s OR title ILIKE %s OR record_json::text ILIKE %s)")
            params.extend([like, like, like])
        where_sql = f"WHERE {' AND '.join(where)}"

        with self._connect() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) AS cnt FROM pdl_clean_records {where_sql}", params).fetchone()["cnt"])
            offset = (page - 1) * page_size
            rows = conn.execute(
                f"SELECT record_json FROM pdl_clean_records {where_sql} ORDER BY source_id ASC, record_id ASC LIMIT %s OFFSET %s",
                [*params, page_size, offset],
            ).fetchall()

        return {
            "items": [r["record_json"] for r in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": max(1, math.ceil(total / page_size)) if total else 1,
        }
