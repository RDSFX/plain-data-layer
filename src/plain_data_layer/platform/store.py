"""Single-writer platform state. A PostgreSQL mirror is read-only during outages."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from pathlib import Path
from typing import Any

from ..runner.utils import read_json, read_jsonl, utc_now_iso, write_json
from .pg_migration import snapshots_match
from .pg_store import PostgresStore, save_db_config

logger = logging.getLogger(__name__)


class StorageUnavailable(RuntimeError):
    """The authoritative store cannot safely accept a write."""


def _digest(state: dict) -> str:
    data = {k: v for k, v in state.items() if k != "_mirror"}
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


class PlatformStore:
    """One platform process per data directory, with serialized writes and recovery."""

    def __init__(
        self,
        project_root: str | Path,
        data_dir: str | Path | None = None,
        *,
        pg_dsn: str | None = None,
        enable_pg: bool | None = None,
    ) -> None:
        self.root = Path(project_root).resolve()
        default_data_dir = self.root / "data"
        self.data_dir = Path(data_dir).resolve() if data_dir else default_data_dir
        self.state_file = self.data_dir / "state.json"
        self.runs_dir = self.data_dir / "runs"
        self.packages_dir = self.data_dir / "packages"
        self.exports_dir = self.data_dir / "exports"
        for directory in (self.runs_dir, self.packages_dir, self.exports_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._starting = True
        self._failed: dict[str, str] = {}
        self._ready = False
        self._conflict: str | None = None
        self._init_if_needed()
        if enable_pg is None:
            enable_pg = pg_dsn is not None or self.data_dir == default_data_dir
        self.pg = PostgresStore(self.root, dsn=pg_dsn, enabled=enable_pg)
        self._connect_authority()

    def _init_if_needed(self) -> None:
        if self.state_file.exists():
            return
        nodes_file = self.root / "config" / "nodes.json"
        nodes = read_json(nodes_file).get("nodes", []) if nodes_file.exists() else []
        initial = {
            "sources": {},
            "batches": {},
            "in_flight": {},
            "nodes": nodes,
            "schedules": [],
            "agent_invocations": [],
            "updated_at": utc_now_iso(),
        }
        write_json(self.state_file, {**initial, "_initial": _digest(initial)})

    @property
    def pg_ready(self) -> bool:
        return self._ready and self.pg.connected

    def _connect_authority(self) -> None:
        self._ready = False
        self._conflict = None
        self._pg_authority = bool(self.pg.effective_dsn()[0])
        if self._pg_authority:
            if self.pg.probe(force=True):
                self._bootstrap_pg()
            return
        self.pg.probe(force=True)
        state = self._read_disk()
        if "_mirror" in state or "_pg_revision" in state:
            self._conflict = "PostgreSQL 镜像禁止离线写入，请恢复原数据库连接"
            return
        if self._recover_failed(state):
            write_json(self.state_file, state)
        self._starting = False

    def configure_database(self, updates: dict) -> dict:
        with self._lock:
            if updates:
                if self._read_disk().get("in_flight"):
                    raise ValueError("存在在途批次，只能用空配置重连原数据库")
                save_db_config(self.pg.config_path, updates)
                self.pg._enabled_flag = True
            self._connect_authority()
            return self.db_status()

    def preview_migration(self) -> dict:
        with self._lock:
            if not self._pg_authority:
                raise StorageUnavailable("PostgreSQL 已禁用")
            preview = self.pg.sync_from_disk(self._read_disk(), self.runs_dir, self.data_dir / "sessions", dry_run=True)
            return {"preview": preview, "database": self.db_status()}

    def _bootstrap_pg(self) -> None:
        """Never replace an unrecognized local snapshot, even if the database is reachable."""
        with self._lock:
            self._ready = False
            self._conflict = None
            try:
                disk = self._read_disk()
                empty = self.pg.is_empty()
                state = self.pg.load_state_snapshot()
                mirror = disk.get("_mirror")
                if mirror is not None:
                    if (
                        mirror.get("storage_id") != self.pg.storage_id
                        or mirror.get("digest") != _digest(disk)
                        or disk["_pg_revision"] > state["_pg_revision"]
                    ):
                        self._conflict = "数据库身份、镜像校验或修订号冲突，已保留本地快照"
                        return
                elif disk.get("_initial") == _digest({k: v for k, v in disk.items() if k != "_initial"}):
                    if empty and not state["_pg_revision"] and disk["nodes"]:
                        state["nodes"] = disk["nodes"]
                        state["_pg_revision"] = self.pg.save_state_snapshot(state, expected_revision=0)
                elif not snapshots_match(disk, state):
                    self._conflict = "本地快照与 PostgreSQL 不一致，已保留两侧数据，请预览迁移差异"
                    return
                if self._recover_failed(state):
                    state["_pg_revision"] = self.pg.save_state_snapshot(state, expected_revision=state["_pg_revision"])
                self._mirror(state)
                self._starting = False
                self._failed.clear()
                self._ready = True
            except Exception as exc:
                self._disconnect("bootstrap_pg", exc)

    def _disconnect(self, context: str, exc: Exception) -> None:
        self._ready = False
        self.pg.record_error(context, exc)
        logger.warning("PostgreSQL %s failed (%s), mirror is read-only", context, type(exc).__name__)

    def _read_disk(self) -> dict[str, Any]:
        return read_json(self.state_file)

    def _mirror(self, state: dict) -> None:
        state["_mirror"] = {"storage_id": self.pg.storage_id, "digest": _digest(state)}
        write_json(self.state_file, state)

    def read(self) -> dict[str, Any]:
        with self._lock:
            if self.pg_ready:
                try:
                    return self.pg.load_state_snapshot()
                except Exception as exc:
                    self._disconnect("read", exc)
            return self._read_disk()

    def mutate(self, fn, *, clean_records: tuple[str, str, str, list[dict]] | None = None) -> Any:
        with self._lock:
            if self._conflict or (self._pg_authority and not self.pg_ready):
                raise StorageUnavailable(self._conflict or "PostgreSQL 不可用，当前镜像只读")
            if self._pg_authority:
                try:
                    state = self.pg.load_state_snapshot()
                except Exception as exc:
                    self._disconnect("mutate_read", exc)
                    raise StorageUnavailable("PostgreSQL 读取失败，未执行变更") from exc
            else:
                state = self._read_disk()
            state.pop("_initial", None)
            prior_handles = set(state["in_flight"])
            result = fn(state)
            state["updated_at"] = utc_now_iso()
            if clean_records is not None:
                run_id, sid, _, rows = clean_records
                batch = state["batches"][run_id]
                if batch["source_id"] != sid or batch["quality_summary"]["clean_records"] != len(rows):
                    raise ValueError("Clean records do not match batch metadata")
            if not self._pg_authority:
                write_json(self.state_file, state)
                return result
            started = state["in_flight"].keys() - prior_handles
            try:
                state["_pg_revision"] = self.pg.save_state_snapshot(
                    state,
                    expected_revision=state["_pg_revision"],
                    batch_records=clean_records,
                )
            except Exception as exc:
                # A lost commit acknowledgement can leave a durable handle with no runner.
                self._failed.update(dict.fromkeys(started, "StartCommitUnconfirmed"))
                self._disconnect("mutate_write", exc)
                raise StorageUnavailable("PostgreSQL 提交未确认，请重连核对状态") from exc
            # The commit already succeeded. A cache error cannot roll it back.
            try:
                self._mirror(state)
            except OSError as exc:
                self._disconnect("mirror", exc)
                if started:
                    self._failed.update(dict.fromkeys(started, "StartMirrorFailed"))
                    raise StorageUnavailable("批次启动后镜像写入失败，重连后标记为失败") from exc
            return result

    def _mark_failed(self, state: dict, key: str, reason: str) -> None:
        handle = state["in_flight"].pop(key)
        run_id = handle.get("run_id") or key
        directory = self.runs_dir / handle["source_id"] / run_id
        try:
            count = len(read_jsonl(directory / "clean.jsonl"))
        except (ValueError, OSError):
            count = 0
        quality = {
            "exit_code": 3,
            "gate_decision": "block",
            "clean_records": count,
            "unique_records": 0,
            "reasons": [reason],
        }
        state["batches"].setdefault(
            run_id,
            {
                **handle,
                "run_id": run_id,
                "flow_version": handle["pinned_version"],
                "batch_dir": str(directory),
                "mode": handle.get("mode", "run"),
                "status": "failed",
                "exit_code": 3,
                "gate_decision": "block",
                "error": reason,
                "finished_at": utc_now_iso(),
                "quality_summary": quality,
            },
        )

    def _recover_failed(self, state: dict) -> bool:
        keys = set(state["in_flight"])
        if not self._starting:
            keys.intersection_update(self._failed)
        for key in keys:
            self._mark_failed(state, key, self._failed.get(key, "InterruptedOnRestart"))
        return bool(keys)

    def fail_batch(self, handle: dict, reason: str) -> None:
        key = handle["platform_batch_id"]

        def fail(state):
            if key in state["in_flight"]:
                self._mark_failed(state, key, reason)

        with self._lock:
            self._failed[key] = reason
            self.mutate(fail)
            self._failed.pop(key, None)

    def sync_session(
        self,
        session_meta: dict[str, Any],
        target: dict[str, Any] | None = None,
        events: list[dict[str, Any]] | None = None,
        *,
        ticket_count: int = 0,
        decision_count: int = 0,
    ) -> None:
        with self._lock:
            if not self.pg.connected or self._conflict or (self._pg_authority and not self.pg_ready):
                return
            try:
                self.pg.sync_session(
                    session_meta, target, events, ticket_count=ticket_count, decision_count=decision_count
                )
            except Exception as exc:
                self.pg.record_error("sync_session", exc)
                logger.warning("PostgreSQL sync_session failed (%s)", type(exc).__name__)

    def delete_session_record(self, session_id: str) -> None:
        with self._lock:
            if not self.pg.connected or self._conflict or (self._pg_authority and not self.pg_ready):
                return
            try:
                self.pg.delete_session(session_id)
            except Exception as exc:
                self.pg.record_error("delete_session", exc)
                logger.warning("PostgreSQL delete_session failed (%s)", type(exc).__name__)

    def db_status(self) -> dict[str, Any]:
        with self._lock:
            status = self.pg.status()
            readonly = bool(self._conflict or (self._pg_authority and not self.pg_ready))
            return {
                **status,
                "enabled": self._pg_authority,
                "connected": self.pg_ready,
                "read_only": readonly,
                "conflict": self._conflict,
                "backend": "json_read_only" if readonly else ("postgresql" if self.pg_ready else "json"),
                "last_error": self._conflict or status["last_error"],
                "pending_failures": len(self._failed),
            }
