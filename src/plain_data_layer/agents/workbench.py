"""Collaborative workbench: sessions, tickets, decision/basis journal, handoff artifacts (A04, A09, A16)."""

from __future__ import annotations

import shutil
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
        title: str = "新协作会话",
        target: dict[str, Any] | None = None,
        raw_input: dict[str, Any] | None = None,
        kind: str = "intake",
        linked_batch_id: str | None = None,
        linked_batch_dir: str | None = None,
        base_flow_version: str | None = None,
        initiated_by: str = "user",
        status: str | None = None,
    ) -> dict[str, Any]:
        session_id = f"sess_{uuid.uuid4().hex[:12]}"
        sdir = self._sdir(session_id)
        sdir.mkdir(parents=True, exist_ok=True)
        ctrl_prompt = self.prompts.get_active_prompt("controller")
        tgt = dict(target or {})
        init_status = status or ("idle" if not tgt else "active")

        meta = {
            "session_id": session_id,
            "title": title,
            "kind": kind,  # intake | probe | revision | orchestration
            "initiated_by": initiated_by,
            "source_id": tgt.get("source_id", ""),
            "domain": tgt.get("domain", ""),
            "target_version": tgt.get("target_version", 1),
            "controller_prompt_version": ctrl_prompt["version"],
            "orchestration_id": "",
            "orchestration_name": "",
            "orchestration_locked": False,
            "linked_batch_id": linked_batch_id,
            "linked_batch_dir": linked_batch_dir,
            "base_flow_version": base_flow_version,
            "status": init_status,
            "active_role": "",
            "progress_message": "",
            "created_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
        }
        write_json(sdir / "session.json", meta)
        write_json(sdir / "target.json", tgt)
        if raw_input is not None:
            write_json(sdir / "user_input_raw.json", raw_input)
        return meta

    def update_session_target(
        self,
        session_id: str,
        *,
        title: str | None = None,
        target: dict[str, Any],
        raw_input: dict[str, Any] | None = None,
        kind: str | None = None,
    ) -> dict[str, Any]:
        sdir = self._sdir(session_id)
        if not (sdir / "session.json").exists():
            raise FileNotFoundError(f"Session not found: {session_id}")
        meta = read_json(sdir / "session.json")
        if title:
            meta["title"] = title
        if kind:
            meta["kind"] = kind
        meta["source_id"] = target.get("source_id", meta.get("source_id", ""))
        meta["domain"] = target.get("domain", meta.get("domain", ""))
        meta["target_version"] = target.get("target_version", meta.get("target_version", 1))
        meta["updated_at"] = utc_now_iso()
        write_json(sdir / "session.json", meta)
        write_json(sdir / "target.json", target)
        if raw_input is not None:
            write_json(sdir / "user_input_raw.json", raw_input)
        return meta

    def lock_session_orchestration(
        self,
        session_id: str,
        *,
        orchestration_id: str,
        orchestration_name: str = "",
    ) -> dict[str, Any]:
        """Bind and lock an orchestration onto a session; reject changes once locked."""
        oid = str(orchestration_id or "").strip()
        if not oid:
            return read_json(self._sdir(session_id) / "session.json")
        sdir = self._sdir(session_id)
        sf = sdir / "session.json"
        if not sf.exists():
            raise FileNotFoundError(f"Session not found: {session_id}")
        meta = read_json(sf)
        if meta.get("orchestration_locked"):
            existing = str(meta.get("orchestration_id") or "")
            if existing and existing != oid:
                raise ValueError(f"会话已开始，绑定的编排已锁定为 '{existing}'，不得变更为 '{oid}'。")
            return meta
        meta["orchestration_id"] = oid
        if orchestration_name:
            meta["orchestration_name"] = orchestration_name
        meta["orchestration_locked"] = True
        meta["updated_at"] = utc_now_iso()
        write_json(sf, meta)
        return meta

    def delete_session(self, session_id: str) -> dict[str, Any]:
        sdir = self._sdir(session_id)
        sf = sdir / "session.json"
        if not sf.exists():
            raise FileNotFoundError(f"Session not found: {session_id}")
        meta = read_json(sf)
        if meta.get("status") == "running":
            raise ValueError("运行中的会话无法直接删除，请先停止后再删除。")
        shutil.rmtree(sdir)
        return {"deleted": session_id}

    def cancel_session(self, session_id: str) -> dict[str, Any]:
        sdir = self._sdir(session_id)
        sf = sdir / "session.json"
        if not sf.exists():
            raise FileNotFoundError(f"Session not found: {session_id}")
        meta = read_json(sf)
        was_running = meta.get("status") in ("running", "active", "waiting_local_browser", "awaiting_approval")
        meta["status"] = "cancelled"
        meta["active_role"] = ""
        meta["progress_message"] = "用户已手动停止本会话"
        meta["updated_at"] = utc_now_iso()
        write_json(sf, meta)
        append_jsonl(
            sdir / "events.jsonl",
            {
                "type": "status",
                "timestamp": meta["updated_at"],
                "data": {"status": "cancelled", "active_role": "", "progress_message": meta["progress_message"]},
            },
        )
        return {"session_id": session_id, "cancelled": was_running, "status": "cancelled"}

    def record_user_message(
        self,
        session_id: str,
        content: str,
        *,
        task_kind: str = "onboard",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sdir = self._sdir(session_id)
        if not (sdir / "session.json").exists():
            raise FileNotFoundError(f"Session not found: {session_id}")
        ts = utc_now_iso()
        entry = {
            "message_id": f"msg_{uuid.uuid4().hex[:10]}",
            "session_id": session_id,
            "role": "user",
            "task_kind": task_kind,
            "content": content.strip(),
            "meta": dict(meta or {}),
            "timestamp": ts,
        }
        append_jsonl(sdir / "events.jsonl", {"type": "user_message", "timestamp": ts, "data": entry})
        smeta = read_json(sdir / "session.json")
        smeta["updated_at"] = ts
        write_json(sdir / "session.json", smeta)
        return entry

    def list_sessions(self) -> list[dict[str, Any]]:
        out = []
        for sdir in sorted(self.sessions_dir.iterdir(), reverse=True):
            sf = sdir / "session.json"
            if sf.exists():
                m = read_json(sf)
                dispatches = read_jsonl(sdir / "dispatches.jsonl")
                decisions = read_jsonl(sdir / "decisions.jsonl")
                m["decision_count"] = len(decisions)
                m["ticket_count"] = len(dispatches)
                m["ticket_ids"] = [d.get("ticket_id") for d in dispatches if d.get("ticket_id")]
                out.append(m)
        out.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
        return out

    def get_session_detail(self, session_id: str) -> dict[str, Any]:
        sdir = self._sdir(session_id)
        if not (sdir / "session.json").exists():
            raise FileNotFoundError(f"Session not found: {session_id}")
        session = read_json(sdir / "session.json")
        target = read_json(sdir / "target.json") if (sdir / "target.json").exists() else {}
        decisions = read_jsonl(sdir / "decisions.jsonl")
        dispatches = read_jsonl(sdir / "dispatches.jsonl")
        events = read_jsonl(sdir / "events.jsonl")

        # Group specialist work cleanly by ticket_id for data-flow dual-pane Sub-Session Monitor
        subsessions: dict[str, dict[str, Any]] = {}
        subsession_order: list[str] = []
        for t in dispatches:
            tid = t["ticket_id"]
            subsession_order.append(tid)
            subsessions[tid] = {
                "ticket_id": tid,
                "role": t["target_role"],
                "prompt_version": t.get("prompt_version", ""),
                "purpose": t.get("purpose", ""),
                "authorized_inputs": t.get("authorized_inputs", []),
                "out_dir": t.get("out_dir", ""),
                "created_at": t.get("created_at", ""),
                "status": "running",
                "decisions": [],
                "artifacts": [],
                "local_browser_requests": [],
                "tool_events": [],
            }

        for dec in decisions:
            tid = dec.get("ticket_id")
            if tid and tid in subsessions:
                sub = subsessions[tid]
                sub["decisions"].append(dec)
                for ref in dec.get("artifact_refs") or []:
                    if ref not in sub["artifacts"]:
                        sub["artifacts"].append(ref)
                text = (dec.get("body") or {}).get("decision", "")
                if "等待" in text or "本地无痕" in text:
                    sub["status"] = "waiting_local_browser"
                elif any(k in text for k in ("阻断", "暂不", "未通过", "失败", "受限", "暂未通过")):
                    sub["status"] = "blocked"
                else:
                    sub["status"] = "ok"

        approval_candidates: list[dict[str, Any]] = []
        approval_results: dict[str, dict[str, Any]] = {}
        reprobe_suggestions: list[dict[str, Any]] = []
        template_curation_suggestions: list[dict[str, Any]] = []
        overlap_warnings: list[dict[str, Any]] = []

        for ev in events:
            ev_type = ev.get("type")
            ev_data = ev.get("data") or {}
            if ev_type == "local_browser_request":
                tid = ev_data.get("ticket_id")
                if tid and tid in subsessions:
                    subsessions[tid]["local_browser_requests"].append(ev_data)
                    if subsessions[tid]["status"] == "running":
                        subsessions[tid]["status"] = "waiting_local_browser"
            elif ev_type in ("tool_call", "tool_result"):
                tid = ev_data.get("ticket_id")
                if tid and tid in subsessions:
                    subsessions[tid]["tool_events"].append(ev)
            elif ev_type == "pagination_decision":
                tid = ev_data.get("ticket_id")
                if tid and tid in subsessions:
                    subsessions[tid]["pagination_decision"] = ev_data.get("pagination_decision")
            elif ev_type == "approval_candidate":
                cand = dict(ev_data)
                approval_candidates.append(cand)
                tid = cand.get("ticket_id")
                if tid and tid in subsessions:
                    subsessions[tid]["approval_candidate"] = cand
            elif ev_type == "approval_result":
                cid = str(ev_data.get("candidate_id") or "")
                if cid:
                    approval_results[cid] = dict(ev_data)
            elif ev_type == "reprobe_suggestion":
                reprobe_suggestions.append(dict(ev_data))
            elif ev_type == "template_curation_suggestion":
                template_curation_suggestions.append(dict(ev_data))
            elif ev_type == "overlap_warning":
                overlap_warnings.append(dict(ev_data))

        for cand in approval_candidates:
            cid = str(cand.get("candidate_id") or "")
            if cid and cid in approval_results:
                cand["approval_result"] = approval_results[cid]
        pending_approval = next(
            (c for c in reversed(approval_candidates) if str(c.get("candidate_id") or "") not in approval_results),
            None,
        )

        sess_status = session.get("status", "")
        for tid, sub in subsessions.items():
            if sub["status"] == "running" and sess_status in ("completed", "blocked", "error", "cancelled", "awaiting_approval"):
                sub["status"] = "ok" if sess_status in ("completed", "awaiting_approval") else sess_status

        return {
            "session": session,
            "target": target,
            "decisions": decisions,
            "dispatches": dispatches,
            "events": events,
            "subsession_order": subsession_order,
            "subsessions": subsessions,
            "approval_candidates": approval_candidates,
            "pending_approval": pending_approval,
            "reprobe_suggestions": reprobe_suggestions,
            "template_curation_suggestions": template_curation_suggestions,
            "overlap_warnings": overlap_warnings,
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

    def record_session_event(
        self,
        session_id: str,
        event_type: str,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        """Append a structured workflow event to events.jsonl and bump session updated_at."""
        sdir = self._sdir(session_id)
        if not (sdir / "session.json").exists():
            raise FileNotFoundError(f"Session not found: {session_id}")
        ts = utc_now_iso()
        ev = {"type": event_type, "timestamp": ts, "data": dict(data)}
        append_jsonl(sdir / "events.jsonl", ev)
        meta = read_json(sdir / "session.json")
        meta["updated_at"] = ts
        write_json(sdir / "session.json", meta)
        return ev

    def record_pagination_receipt(
        self,
        session_id: str,
        ticket_id: str,
        pagination_decision: dict[str, Any],
    ) -> None:
        """Attach a structured pagination decision card to a schedule sub-session."""
        sdir = self._sdir(session_id)
        if not (sdir / "session.json").exists():
            return
        ts = utc_now_iso()
        append_jsonl(
            sdir / "events.jsonl",
            {
                "type": "pagination_decision",
                "timestamp": ts,
                "data": {"ticket_id": ticket_id, "pagination_decision": pagination_decision},
            },
        )
        meta = read_json(sdir / "session.json")
        meta["updated_at"] = ts
        write_json(sdir / "session.json", meta)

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
        in_dir = work_dir / "in"
        out_dir = work_dir / "out"
        in_dir.mkdir(parents=True, exist_ok=True)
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
            "in_dir": str(in_dir),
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

    def close_session(
        self,
        session_id: str,
        status: str = "completed",
        summary: dict[str, Any] | None = None,
        progress_message: str = "",
    ) -> dict[str, Any]:
        sdir = self._sdir(session_id)
        meta = read_json(sdir / "session.json")
        meta["status"] = status
        meta["active_role"] = ""
        meta["progress_message"] = progress_message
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
                    "progress_message": progress_message,
                    "summary": summary or {},
                },
            },
        )
        return meta
