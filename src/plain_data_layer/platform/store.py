"""Persistent platform state store supporting PostgreSQL with graceful JSON fallback."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

from ..runner.utils import read_json, utc_now_iso, write_json
from .pg_store import PostgresStore

logger = logging.getLogger(__name__)


class PlatformStore:
    """Thread-safe platform state store backed by PostgreSQL (when enabled/connected) and data/state.json."""

    def __init__(
        self,
        project_root: str | Path,
        data_dir: str | Path | None = None,
        *,
        pg_dsn: str | None = None,
        enable_pg: bool | None = None,
    ) -> None:
        self.root = Path(project_root).resolve()
        default_data_dir = (self.root / "data").resolve()
        self.data_dir = Path(data_dir).resolve() if data_dir else default_data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.data_dir / "state.json"
        self.runs_dir = self.data_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.packages_dir = self.data_dir / "packages"
        self.packages_dir.mkdir(parents=True, exist_ok=True)
        self.exports_dir = self.data_dir / "exports"
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_if_needed()

        # Isolation rule: only auto-enable PG for the default project data_dir unless explicitly requested
        if enable_pg is None:
            pg_enabled = (pg_dsn is not None) or (self.data_dir == default_data_dir)
        else:
            pg_enabled = bool(enable_pg)

        self.pg = PostgresStore(self.root, dsn=pg_dsn, enabled=pg_enabled)
        if pg_enabled and self.pg.probe():
            self._bootstrap_pg()

    def _init_if_needed(self) -> None:
        if self.state_file.exists():
            return
        nodes_file = self.root / "config" / "nodes.json"
        nodes = read_json(nodes_file).get("nodes", []) if nodes_file.exists() else []
        init = {
            "sources": {},
            "batches": {},
            "in_flight": {},
            "nodes": nodes,
            "schedules": [],
            "agent_invocations": [],
            "updated_at": utc_now_iso(),
        }
        write_json(self.state_file, init)

    def _bootstrap_pg(self) -> None:
        try:
            disk_state = read_json(self.state_file)
            if self.pg.is_empty():
                if any(
                    disk_state.get(k)
                    for k in ("sources", "batches", "nodes", "schedules", "agent_invocations")
                ):
                    self.pg.sync_from_disk(disk_state, self.runs_dir, self.data_dir / "sessions")
            else:
                pg_state = self.pg.load_state_snapshot()
                write_json(self.state_file, pg_state)
        except Exception as exc:
            self.pg.record_error("bootstrap_pg", exc)
            logger.warning("PostgreSQL bootstrap failed; falling back to state.json: %s", exc, exc_info=True)

    def _read_disk(self) -> dict[str, Any]:
        return read_json(self.state_file)

    def read(self) -> dict[str, Any]:
        with self._lock:
            if self.pg.connected:
                try:
                    return self.pg.load_state_snapshot()
                except Exception as exc:
                    # Fall back to local mirror on transient DB drop
                    logger.warning("PostgreSQL read failed; probing and falling back to state.json: %s", exc)
                    if self.pg.probe(force=True):
                        self.pg.record_error("read", exc)
            return self._read_disk()

    def mutate(self, fn) -> Any:
        with self._lock:
            state = None
            if self.pg.connected:
                try:
                    state = self.pg.load_state_snapshot()
                except Exception as exc:
                    logger.warning("PostgreSQL read during mutate failed; probing and falling back to state.json: %s", exc)
                    if self.pg.probe(force=True):
                        self.pg.record_error("mutate_read", exc)
            if state is None:
                state = self._read_disk()
            result = fn(state)
            state["updated_at"] = utc_now_iso()
            if self.pg.connected:
                try:
                    self.pg.save_state_snapshot(state)
                except Exception as exc:
                    logger.warning("PostgreSQL write during mutate failed; probing and persisting state.json: %s", exc)
                    if self.pg.probe(force=True):
                        self.pg.record_error("mutate_write", exc)
            write_json(self.state_file, state)
            return result

    def ingest_clean_records(
        self,
        run_id: str,
        source_id: str,
        domain: str,
        rows: list[dict[str, Any]],
    ) -> int:
        if not self.pg.connected or not rows:
            return 0
        try:
            return self.pg.ingest_batch_clean_records(run_id, source_id, domain, rows)
        except Exception as exc:
            self.pg.record_error("ingest_clean_records", exc)
            logger.warning("PostgreSQL clean record ingest failed for run_id=%s: %s", run_id, exc, exc_info=True)
            return 0

    def sync_session(
        self,
        session_meta: dict[str, Any],
        target: dict[str, Any] | None = None,
        events: list[dict[str, Any]] | None = None,
        *,
        ticket_count: int = 0,
        decision_count: int = 0,
    ) -> None:
        if not self.pg.connected:
            return
        try:
            self.pg.sync_session(
                session_meta,
                target,
                events,
                ticket_count=ticket_count,
                decision_count=decision_count,
            )
        except Exception as exc:
            self.pg.record_error("sync_session", exc)
            logger.warning(
                "PostgreSQL sync_session failed for session_id=%s: %s",
                session_meta.get("session_id"),
                exc,
                exc_info=True,
            )

    def delete_session_record(self, session_id: str) -> None:
        if not self.pg.connected:
            return
        try:
            self.pg.delete_session(session_id)
        except Exception as exc:
            self.pg.record_error("delete_session", exc)
            logger.warning("PostgreSQL delete_session failed for session_id=%s: %s", session_id, exc, exc_info=True)

    def db_status(self) -> dict[str, Any]:
        return self.pg.status()
