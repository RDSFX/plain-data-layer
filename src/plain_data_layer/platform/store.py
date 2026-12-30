"""Persistent file-backed platform state store for sources, versions, batches, nodes, schedules."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from ..runner.utils import read_json, utc_now_iso, write_json


class PlatformStore:
    """Thread-safe JSON state store under data/state.json."""

    def __init__(self, project_root: str | Path, data_dir: str | Path | None = None) -> None:
        self.root = Path(project_root).resolve()
        self.data_dir = Path(data_dir).resolve() if data_dir else (self.root / "data")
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

    def read(self) -> dict[str, Any]:
        with self._lock:
            return read_json(self.state_file)

    def mutate(self, fn) -> Any:
        with self._lock:
            state = read_json(self.state_file)
            result = fn(state)
            state["updated_at"] = utc_now_iso()
            write_json(self.state_file, state)
            return result
