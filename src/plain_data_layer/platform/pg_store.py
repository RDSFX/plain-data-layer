"""PostgreSQL storage backend for plain-data-layer platform layer.

NOTE: This module belongs strictly to `platform/` and must NEVER be imported by `runner/`,
ensuring exported flow packages remain 100% pure Python stdlib and zero-dependency.
"""

from __future__ import annotations

import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .pg_queries import _PostgresQueryMixin
from .pg_schema import (
    DEFAULT_PG_CONFIG,
    HAS_PSYCOPG,
    SCHEMA_SQL,
    SCHEMA_VERSION,
    TABLE_NAMES,
    _jsonb,
    _mask_config,
    _now_iso,
    build_dsn_from_config,
    dict_row,
    load_db_config,
    psycopg,
    resolve_pg_dsn,
    save_db_config,
)
from .pg_sync import _PostgresSyncMixin

__all__ = [
    "DEFAULT_PG_CONFIG",
    "HAS_PSYCOPG",
    "SCHEMA_VERSION",
    "SCHEMA_SQL",
    "TABLE_NAMES",
    "load_db_config",
    "save_db_config",
    "build_dsn_from_config",
    "resolve_pg_dsn",
    "PostgresStore",
]


class PostgresStore(_PostgresSyncMixin, _PostgresQueryMixin):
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
        self._bound_dsn: str | None = None
        self.storage_id: str | None = None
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
        detail = type(exc).__name__
        # Driver errors may embed connection details, SQL parameters or row values.
        if type(exc) is RuntimeError and not any(
            token in str(exc).lower() for token in ("password", "secret", "token", "key", "dsn", "@", "=", ":", "/")
        ) and str(exc):
            detail = str(exc).splitlines()[0]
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
        target_dsn = dsn or self._bound_dsn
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
            "INSERT INTO pdl_schema_meta (key, value) VALUES ('storage_id', %s) ON CONFLICT DO NOTHING",
            (_jsonb(uuid.uuid4().hex),),
        )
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

        self._bound_dsn = None
        t0 = time.monotonic()
        try:
            with self._connect(dsn) as conn:
                self.init_schema(conn)
                self.storage_id = conn.execute(
                    "SELECT value FROM pdl_schema_meta WHERE key = 'storage_id'"
                ).fetchone()["value"]
                ver_row = conn.execute("SHOW server_version").fetchone()
                self._server_version = str(ver_row["server_version"]) if ver_row else ""
                self._tables = self._refresh_table_counts(conn)
            self._latency_ms = int((time.monotonic() - t0) * 1000)
            self._bound_dsn = dsn
            self._connected = True
            self._last_error = None
            return True
        except Exception as exc:
            self._latency_ms = int((time.monotonic() - t0) * 1000)
            self._connected = False
            self.record_error("probe", exc)
            return False

    def is_empty(self) -> bool:
        with self._connect() as conn:
            for tbl in TABLE_NAMES:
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
            msg = type(exc).__name__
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
