"""Collaborative workbench: sessions, tickets, decision/basis journal, handoff artifacts (A04, A09, A16)."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from ..runner.utils import append_jsonl, read_json, read_jsonl, utc_now_iso, write_json
from .prompts import PromptManager
from .sandbox import Sandbox


class Workbench:
    """Persists collaboration sessions, pinned-prompt tickets, and strict decision/basis journals."""

    def __init__(self, project_root: str | Path, data_dir: str | Path | None = None) -> None:
        self.root = Path(project_root).resolve()
        self.data_dir = Path(data_dir).resolve() if data_dir else (self.root / "data")
        self.sessions_dir = self.data_dir / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.sandbox = Sandbox(self.root)
        self.prompts = PromptManager(self.root)

    def _sdir(self, session_id: str) -> Path:
        return self.sessions_dir / session_id

    def create_session(
        self,
        *,
        title: str,
        target: dict[str, Any],
        raw_input: dict[str, Any] | None = None,
        kind: str = "intake",
        linked_batch_id: str | None = None,
        linked_batch_dir: str | None = None,
        base_flow_version: str | None = None,
        initiated_by: str = "user",
    ) -> dict[str, Any]:
        session_id = f"sess_{uuid.uuid4().hex[:12]}"
        sdir = self._sdir(session_id)
        sdir.mkdir(parents=True, exist_ok=True)
        ctrl_prompt = self.prompts.get_active_prompt("controller")

        meta = {
            "session_id": session_id,
            "title": title,
            "kind": kind,  # intake | revision
            "initiated_by": initiated_by,
            "source_id": target.get("source_id", ""),
            "domain": target.get("domain", ""),
            "target_version": target.get("target_version", 1),
            "controller_prompt_version": ctrl_prompt["version"],
            "linked_batch_id": linked_batch_id,
            "linked_batch_dir": linked_batch_dir,
            "base_flow_version": base_flow_version,
            "status": "active",
            "created_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
        }
        write_json(sdir / "session.json", meta)
        write_json(sdir / "target.json", target)
        if raw_input is not None:
            write_json(sdir / "user_input_raw.json", raw_input)
        return meta

    def list_sessions(self) -> list[dict[str, Any]]:
        out = []
        for sdir in sorted(self.sessions_dir.iterdir(), reverse=True):
            sf = sdir / "session.json"
            if sf.exists():
                m = read_json(sf)
                m["decision_count"] = len(read_jsonl(sdir / "decisions.jsonl"))
                m["ticket_count"] = len(read_jsonl(sdir / "dispatches.jsonl"))
                out.append(m)
        out.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
        return out

    def get_session_detail(self, session_id: str) -> dict[str, Any]:
        sdir = self._sdir(session_id)
        if not (sdir / "session.json").exists():
            raise FileNotFoundError(f"Session not found: {session_id}")
        return {
            "session": read_json(sdir / "session.json"),
            "target": read_json(sdir / "target.json") if (sdir / "target.json").exists() else {},
            "decisions": read_jsonl(sdir / "decisions.jsonl"),
            "dispatches": read_jsonl(sdir / "dispatches.jsonl"),
            "events": read_jsonl(sdir / "events.jsonl"),
        }

    def record_decision(
        self,
        session_id: str,
        *,
        role: str,
        decision: str,
        basis: str,
        ticket_id: str | None = None,
        input_refs: list[str] | None = None,
        artifact_refs: list[str] | None = None,
    ) -> dict[str, Any]:
        """Record a 2-field decision/basis entry. NEVER parses text to auto-dispatch or auto-publish (A04)."""
        sdir = self._sdir(session_id)
        if not (sdir / "session.json").exists():
            raise FileNotFoundError(f"Session not found: {session_id}")

        prompt_ver = None
        if ticket_id:
            for t in read_jsonl(sdir / "dispatches.jsonl"):
                if t["ticket_id"] == ticket_id:
                    prompt_ver = t["prompt_version"]
                    break
        if prompt_ver is None:
            prompt_ver = self.prompts.get_active_prompt(role)["version"]

        entry = {
            "decision_id": f"dec_{uuid.uuid4().hex[:10]}",
            "session_id": session_id,
            "ticket_id": ticket_id,
            "role": role,
            "prompt_version": prompt_ver,
            "timestamp": utc_now_iso(),
            "body": {
                "decision": decision.strip(),
                "basis": basis.strip(),
            },
            "input_refs": list(input_refs or []),
            "artifact_refs": list(artifact_refs or []),
        }
        append_jsonl(sdir / "decisions.jsonl", entry)
        append_jsonl(sdir / "events.jsonl", {"type": "decision", "timestamp": entry["timestamp"], "data": entry})
        meta = read_json(sdir / "session.json")
        meta["updated_at"] = entry["timestamp"]
        write_json(sdir / "session.json", meta)
        return entry

    def dispatch_ticket(
        self,
        session_id: str,
        *,
        actor_role: str,
        target_role: str,
        purpose: str,
        authorized_inputs: list[str] | None = None,
        extra_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Explicit dispatch action (controller ONLY). Pins active prompt version for in-flight isolation (A04, A16)."""
        self.sandbox.check_dispatch(actor_role, target_role)
        sdir = self._sdir(session_id)
        meta = read_json(sdir / "session.json")
        active_prompt = self.prompts.get_active_prompt(target_role)

        ticket_id = f"tkt_{target_role}_{uuid.uuid4().hex[:8]}"
        work_dir = self.root / "agents" / target_role / "work" / ticket_id
        out_dir = work_dir / "out"
        out_dir.mkdir(parents=True, exist_ok=True)

        ticket = {
            "ticket_id": ticket_id,
            "session_id": session_id,
            "dispatched_by": actor_role,
            "target_role": target_role,
            "purpose": purpose.strip(),
            "target_version": meta.get("target_version", 1),
            "prompt_version": active_prompt["version"],
            "prompt_sha256": active_prompt["sha256"],
            "authorized_inputs": list(authorized_inputs or []),
            "extra_context": extra_context or {},
            "work_dir": str(work_dir),
            "out_dir": str(out_dir),
            "status": "open",
            "created_at": utc_now_iso(),
        }
        write_json(work_dir / "ticket.json", ticket)
        append_jsonl(sdir / "dispatches.jsonl", ticket)
        append_jsonl(sdir / "events.jsonl", {"type": "dispatch", "timestamp": ticket["created_at"], "data": ticket})
        meta["updated_at"] = ticket["created_at"]
        write_json(sdir / "session.json", meta)
        return ticket

    def get_ticket(self, role: str, ticket_id: str) -> dict[str, Any]:
        tf = self.root / "agents" / role / "work" / ticket_id / "ticket.json"
        if not tf.exists():
            raise FileNotFoundError(f"Ticket not found: {role}/{ticket_id}")
        return read_json(tf)

    def get_ticket_prompt(self, role: str, ticket_id: str) -> tuple[str, str]:
        """Return (pinned_version, prompt_text) fixed when this ticket was dispatched (A16)."""
        ticket = self.get_ticket(role, ticket_id)
        ver = ticket["prompt_version"]
        return ver, self.prompts.get_prompt_version(role, ver)

    def update_session_status(
        self,
        session_id: str,
        *,
        status: str | None = None,
        active_role: str | None = None,
        progress_message: str | None = None,
    ) -> dict[str, Any]:
        sdir = self._sdir(session_id)
        meta = read_json(sdir / "session.json")
        if status is not None:
            meta["status"] = status
        if active_role is not None:
            meta["active_role"] = active_role
        if progress_message is not None:
            meta["progress_message"] = progress_message
        meta["updated_at"] = utc_now_iso()
        write_json(sdir / "session.json", meta)
        append_jsonl(
            sdir / "events.jsonl",
            {
                "type": "status",
                "timestamp": meta["updated_at"],
                "data": {
                    "status": meta["status"],
                    "active_role": meta.get("active_role", ""),
                    "progress_message": meta.get("progress_message", ""),
                },
            },
        )
        return meta

    def close_session(self, session_id: str, status: str = "completed", summary: dict[str, Any] | None = None) -> dict[str, Any]:
        sdir = self._sdir(session_id)
        meta = read_json(sdir / "session.json")
        meta["status"] = status
        meta["active_role"] = ""
        meta["updated_at"] = utc_now_iso()
        if summary:
            meta["summary"] = summary
        write_json(sdir / "session.json", meta)
        append_jsonl(
            sdir / "events.jsonl",
            {
                "type": "status",
                "timestamp": meta["updated_at"],
                "data": {
                    "status": status,
                    "active_role": "",
                    "summary": summary or {},
                },
            },
        )
        return meta
