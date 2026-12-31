"""ThreadingHTTPServer REST API + static Web Console UI for plain-data-layer."""

from __future__ import annotations

import hmac
import json
import logging
import mimetypes
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from ..agents.config import AGENT_ROLES, SPECIALIST_ROLES
from ..agents.runtime import CollaborativeOrchestrator
from ..agents.sandbox import SandboxPermissionError
from ..agents.target import normalize_target
from .service import PlatformService


WEB_DIR = Path(__file__).resolve().parent / "web"
logger = logging.getLogger(__name__)


def _allow_query_token(path: str) -> bool:
    return (
        (path.startswith("/api/agent/sessions/") and path.endswith("/stream"))
        or (path.startswith("/api/sources/") and path.endswith("/export"))
    )


def create_server(
    project_root: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    data_dir: str | Path | None = None,
    default_mock_base_url: str | None = None,
    pg_dsn: str | None = None,
    enable_pg: bool | None = None,
    auth_token: str | None = None,
) -> tuple[ThreadingHTTPServer, PlatformService]:
    service = PlatformService(project_root, data_dir=data_dir, pg_dsn=pg_dsn, enable_pg=enable_pg)
    orchestrator = CollaborativeOrchestrator(service)
    required_token = (auth_token or "").strip() or None

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_bytes(self, code: int, data: bytes, content_type: str, download_name: str | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            if download_name:
                self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if not length:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}

        def _handle_error(self, exc: Exception) -> None:
            if isinstance(exc, SandboxPermissionError):
                self._send_json(403, {"error": "forbidden", "message": str(exc)})
            elif isinstance(exc, (KeyError, FileNotFoundError)):
                self._send_json(404, {"error": "not_found", "message": str(exc)})
            elif isinstance(exc, ValueError):
                self._send_json(400, {"error": "bad_request", "message": str(exc)})
            else:
                self._send_json(500, {"error": "internal_error", "message": str(exc)})

        def _check_auth(self, path: str, qs: dict[str, list[str]]) -> bool:
            if not required_token:
                return True
            if path in ("/", "/index.html", "/api/health") or path.startswith("/assets/"):
                return True
            candidate = ""
            auth_hdr = (self.headers.get("Authorization") or "").strip()
            if auth_hdr.lower().startswith("bearer "):
                candidate = auth_hdr[7:].strip()
            if not candidate:
                candidate = (self.headers.get("X-API-Token") or "").strip()
            if not candidate and _allow_query_token(path):
                candidate = (qs.get("token", [""])[0] or "").strip()
            if candidate and hmac.compare_digest(candidate, required_token):
                return True
            raw = json.dumps(
                {"error": "unauthorized", "message": "Invalid or missing API token"},
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("WWW-Authenticate", "Bearer")
            self.end_headers()
            self.wfile.write(raw)
            return False

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if not self._check_auth(path, qs):
                return

            try:
                # Static UI assets
                if path == "/" or path == "/index.html":
                    self._send_bytes(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
                    return
                if path.startswith("/assets/"):
                    fname = path[len("/assets/") :].lstrip("/")
                    fp = (WEB_DIR / fname).resolve()
                    in_web = fp.is_relative_to(WEB_DIR.resolve())
                    if fp.exists() and fp.is_file() and in_web:
                        ctype, _ = mimetypes.guess_type(str(fp))
                        if fp.suffix == ".svg":
                            ctype = "image/svg+xml"
                        elif fp.suffix == ".css":
                            ctype = "text/css"
                        elif fp.suffix == ".js":
                            ctype = "application/javascript"
                        self._send_bytes(200, fp.read_bytes(), (ctype or "application/octet-stream") + "; charset=utf-8")
                        return
                    self._send_json(404, {"error": "asset not found"})
                    return

                # REST API
                if path == "/api/health":
                    self._send_json(200, {"ok": True, "version": "0.5.0", "database": service.get_db_status().get("backend")})
                    return

                if path == "/api/db/status":
                    self._send_json(200, service.get_db_status())
                    return

                if path == "/api/state":
                    self._send_json(200, service.get_pipeline_overview())
                    return

                if path == "/api/schedules":
                    scheds = list(service.store.read().get("schedules", []))
                    source_id = (qs.get("source_id", [""])[0] or "").strip() or None
                    if source_id:
                        scheds = [s for s in scheds if s.get("source_id") == source_id]
                    page_raw = qs.get("page", [None])[0]
                    if page_raw is not None:
                        pg_num = max(1, int(page_raw or 1))
                        ps = max(1, min(100, int(qs.get("page_size", ["8"])[0] or 8)))
                        total = len(scheds)
                        start = (pg_num - 1) * ps
                        total_pages = max(1, (total + ps - 1) // ps) if total else 1
                        self._send_json(
                            200,
                            {
                                "items": scheds[start : start + ps],
                                "total": total,
                                "page": pg_num,
                                "page_size": ps,
                                "total_pages": total_pages,
                            },
                        )
                        return
                    self._send_json(200, {"schedules": scheds, "total": len(scheds)})
                    return

                if path == "/api/nodes":
                    self._send_json(200, {"nodes": service.list_nodes(), "singbox": service.singbox.status()})
                    return

                if path == "/api/agent/config":
                    self._send_json(200, service.get_llm_status())
                    return

                if path == "/api/agent/prompts":
                    data = {r: service.prompts.get_active_prompt(r) for r in AGENT_ROLES}
                    for ca in service.custom_agents.list_agents():
                        rid = str(ca["role_id"])
                        try:
                            data[rid] = service.prompts.get_active_prompt(rid)
                        except Exception:
                            logger.debug("Failed loading active prompt for custom role=%s", rid, exc_info=True)
                    self._send_json(200, {"prompts": data})
                    return

                if path == "/api/agent/orchestrations":
                    from ..agents.orchestrations import FAILURE_POLICIES, ORCH_CATEGORIES, PROMPT_FIELD_TYPES, STEP_CONDITIONS

                    cat = qs.get("category", [None])[0]
                    self._send_json(
                        200,
                        {
                            "orchestrations": service.orchestrations.list_orchestrations(category=cat),
                            "available_roles": service.orchestrations.available_roles(),
                            "categories": ORCH_CATEGORIES,
                            "conditions": STEP_CONDITIONS,
                            "failure_policies": FAILURE_POLICIES,
                            "prompt_field_types": PROMPT_FIELD_TYPES,
                        },
                    )
                    return

                if path.startswith("/api/agent/orchestrations/"):
                    oid = unquote(path.split("/api/agent/orchestrations/", 1)[1].strip("/"))
                    item = service.orchestrations.get_orchestration(oid)
                    if not item:
                        raise FileNotFoundError(f"未找到编排：{oid}")
                    self._send_json(200, {"orchestration": item})
                    return

                if path == "/api/agent/custom":
                    from ..agents.custom_agents import CUSTOM_AGENT_PRESETS, HOOK_STAGES, TOOL_PROFILES

                    self._send_json(
                        200,
                        {
                            "agents": service.custom_agents.list_agents(),
                            "presets": CUSTOM_AGENT_PRESETS,
                            "tool_profiles": TOOL_PROFILES,
                            "hook_stages": HOOK_STAGES,
                        },
                    )
                    return

                if path == "/api/agent/templates":
                    role = qs.get("role", [None])[0]
                    query = qs.get("q", [""])[0]
                    if role:
                        self._send_json(200, service.templates.list_templates(role, query=query))
                    else:
                        all_t = {r: service.templates.list_templates(r, query=query) for r in SPECIALIST_ROLES}
                        self._send_json(200, {"templates": all_t})
                    return

                if path == "/api/agent/sessions":
                    self._send_json(200, {"sessions": service.workbench.list_sessions()})
                    return

                if path.startswith("/api/agent/sessions/") and path.endswith("/stream"):
                    sid = unquote(path[len("/api/agent/sessions/") : -len("/stream")].strip("/"))
                    after_idx = int((qs.get("after", ["0"])[0] or "0"))
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self.send_header("X-Accel-Buffering", "no")
                    self.end_headers()
                    sent_count = max(0, after_idx)
                    deadline = time.monotonic() + 300.0
                    try:
                        while time.monotonic() < deadline:
                            detail = service.workbench.get_session_detail(sid)
                            events = detail.get("events") or []
                            if len(events) > sent_count:
                                for ev in events[sent_count:]:
                                    chunk = f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8")
                                    self.wfile.write(chunk)
                                self.wfile.flush()
                                sent_count = len(events)
                            st = detail["session"].get("status", "")
                            if st in ("completed", "blocked", "error", "waiting_local_browser", "cancelled"):
                                done_ev = {"type": "done", "data": detail["session"]}
                                self.wfile.write(f"data: {json.dumps(done_ev, ensure_ascii=False)}\n\n".encode("utf-8"))
                                self.wfile.flush()
                                break
                            time.sleep(0.35)
                    except (BrokenPipeError, ConnectionResetError, OSError, FileNotFoundError) as exc:
                        logger.debug("SSE stream closed for session_id=%s: %s", sid, exc)
                    return

                if path.startswith("/api/agent/custom/"):
                    rid = unquote(path.split("/api/agent/custom/", 1)[1].strip("/"))
                    ag = service.custom_agents.get_agent(rid)
                    if not ag:
                        raise FileNotFoundError(f"未找到自定义 Agent：{rid}")
                    self._send_json(200, {"agent": ag})
                    return
                if path.startswith("/api/agent/sessions/"):
                    sid = unquote(path.split("/api/agent/sessions/", 1)[1].strip("/"))
                    self._send_json(200, service.workbench.get_session_detail(sid))
                    return

                if path == "/api/batches":
                    source_id = (qs.get("source_id", [""])[0] or "").strip() or None
                    exit_raw = (qs.get("exit_code", [""])[0] or "").strip()
                    exit_code = int(exit_raw) if exit_raw != "" else None
                    mode = (qs.get("mode", [""])[0] or "").strip() or None
                    q = (qs.get("q", [""])[0] or "").strip() or None
                    pg_num = int(qs.get("page", ["1"])[0] or 1)
                    ps = int(qs.get("page_size", ["10"])[0] or 10)
                    self._send_json(
                        200,
                        service.list_batches_paginated(
                            source_id=source_id,
                            exit_code=exit_code,
                            mode=mode,
                            q=q,
                            page=pg_num,
                            page_size=ps,
                        ),
                    )
                    return

                if path.startswith("/api/batches/") and path.endswith("/records"):
                    parts = path.strip("/").split("/")
                    run_id = unquote(parts[2])
                    anom_raw = (qs.get("anomalies_only", ["0"])[0] or "0").strip().lower()
                    anomalies_only = anom_raw in ("1", "true", "yes")
                    q = (qs.get("q", [""])[0] or "").strip() or None
                    pg_num = int(qs.get("page", ["1"])[0] or 1)
                    ps = int(qs.get("page_size", ["10"])[0] or 10)
                    self._send_json(
                        200,
                        service.list_batch_records_paginated(
                            run_id,
                            anomalies_only=anomalies_only,
                            q=q,
                            page=pg_num,
                            page_size=ps,
                        ),
                    )
                    return

                if path.startswith("/api/batches/") and path.endswith("/provenance"):
                    parts = path.strip("/").split("/")
                    run_id = unquote(parts[2])
                    record_id = qs.get("record_id", [""])[0]
                    self._send_json(200, service.get_record_provenance(run_id, record_id))
                    return

                if path.startswith("/api/batches/"):
                    run_id = unquote(path.split("/api/batches/", 1)[1].strip("/"))
                    self._send_json(200, service.get_batch_detail(run_id))
                    return

                if path.startswith("/api/aggregate/"):
                    dom = unquote(path.split("/api/aggregate/", 1)[1].strip("/"))
                    page_raw = qs.get("page", [None])[0]
                    page_val = int(page_raw) if page_raw not in (None, "") else None
                    ps = int(qs.get("page_size", ["10"])[0] or 10)
                    src_filter = (qs.get("source_id", [""])[0] or "").strip() or None
                    q = (qs.get("q", [""])[0] or "").strip() or None
                    self._send_json(
                        200,
                        service.get_domain_aggregation(
                            dom,
                            page=page_val,
                            page_size=ps,
                            source_id=src_filter,
                            q=q,
                        ),
                    )
                    return

                if path.startswith("/api/sources/") and path.endswith("/pagination-preview"):
                    parts = path.strip("/").split("/")
                    source_id = unquote(parts[2])
                    self._send_json(200, service.preview_pagination_decision(source_id))
                    return

                if path.startswith("/api/sources/") and path.endswith("/export"):
                    parts = path.strip("/").split("/")
                    source_id = unquote(parts[2])
                    ver = qs.get("version", [None])[0]
                    zip_path = service.export_version(source_id, ver)
                    self._send_bytes(200, zip_path.read_bytes(), "application/zip", download_name=zip_path.name)
                    return

                self._send_json(404, {"error": f"Unknown endpoint: {path}"})
            except Exception as exc:
                self._handle_error(exc)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if not self._check_auth(path, qs):
                return

            try:
                body = self._read_json_body()

                if path == "/api/db/test":
                    self._send_json(200, service.test_db_connection(body or None))
                    return

                if path == "/api/db/config":
                    self._send_json(200, service.update_db_config(body))
                    return

                if path == "/api/db/sync":
                    self._send_json(200, service.sync_local_to_pg())
                    return

                if path == "/api/agent/config":
                    res = service.update_llm_config(body.get("agents") or body)
                    self._send_json(200, res)
                    return

                if path == "/api/agent/prompts":
                    role = str(body["role"])
                    content = str(body["content"])
                    actor = str(body.get("actor_role") or "designer")
                    note = str(body.get("note") or "")
                    enable = bool(body.get("enable", True))
                    res = service.prompts.save_and_enable_prompt(role, content, actor_role=actor, note=note, enable=enable)
                    self._send_json(200, res)
                    return

                if path == "/api/agent/orchestrations":
                    created = service.orchestrations.create_orchestration(
                        orch_id=str(body.get("orch_id") or ""),
                        name=str(body.get("name") or ""),
                        description=str(body.get("description") or ""),
                        category=str(body.get("category") or "custom"),
                        steps=body.get("steps") or [],
                        prompt_template=body.get("prompt_template"),
                        enabled=bool(body.get("enabled", True)),
                        base_template=str(body.get("base_template") or "custom"),
                        input_hint=str(body.get("input_hint") or "source_id"),
                    )
                    self._send_json(200, {"orchestration": created, "orchestrations": service.orchestrations.list_orchestrations()})
                    return

                if path.startswith("/api/agent/orchestrations/") and path.endswith("/update"):
                    oid = unquote(path[len("/api/agent/orchestrations/") : -len("/update")].strip("/"))
                    updated = service.orchestrations.update_orchestration(oid, body)
                    self._send_json(200, {"orchestration": updated, "orchestrations": service.orchestrations.list_orchestrations()})
                    return

                if path.startswith("/api/agent/orchestrations/") and path.endswith("/clone"):
                    oid = unquote(path[len("/api/agent/orchestrations/") : -len("/clone")].strip("/"))
                    cloned = service.orchestrations.clone_orchestration(
                        oid,
                        str(body.get("new_orch_id") or ""),
                        body.get("new_name"),
                    )
                    self._send_json(200, {"orchestration": cloned, "orchestrations": service.orchestrations.list_orchestrations()})
                    return

                if path.startswith("/api/agent/orchestrations/") and path.endswith("/reset"):
                    oid = unquote(path[len("/api/agent/orchestrations/") : -len("/reset")].strip("/"))
                    reset = service.orchestrations.reset_builtin(oid)
                    self._send_json(200, {"orchestration": reset, "orchestrations": service.orchestrations.list_orchestrations()})
                    return

                if path.startswith("/api/agent/orchestrations/") and path.endswith("/delete"):
                    oid = unquote(path[len("/api/agent/orchestrations/") : -len("/delete")].strip("/"))
                    res = service.orchestrations.delete_orchestration(oid)
                    self._send_json(200, {**res, "orchestrations": service.orchestrations.list_orchestrations()})
                    return

                if path.startswith("/api/agent/orchestrations/") and path.endswith("/run"):
                    oid = unquote(path[len("/api/agent/orchestrations/") : -len("/run")].strip("/"))
                    in_url = str(body.get("url") or "").strip() or None
                    src_id = str(body.get("source_id") or "").strip() or None
                    is_demo = (in_url and "example.org" in in_url.lower()) or src_id in ("demo_jobs", "demo_news")
                    base_ov = body.get("base_url_override") or (default_mock_base_url if is_demo else None)
                    async_mode = bool(body.get("async", False))
                    tpl_inputs = body.get("inputs") if isinstance(body.get("inputs"), dict) else {}
                    if async_mode:
                        sess = service.workbench.create_session(
                            title=f"编排运行 · {oid}",
                            target={"source_id": src_id or "", "url": in_url or ""},
                            kind="orchestration",
                            status="running",
                        )
                        sid = sess["session_id"]
                        orch_obj = service.orchestrations.get_orchestration(oid)
                        service.workbench.lock_session_orchestration(
                            sid,
                            orchestration_id=oid,
                            orchestration_name=(orch_obj or {}).get("name") or oid,
                        )

                        def _bg_orch() -> None:
                            orchestrator.run_orchestration(
                                oid,
                                url=in_url,
                                source_id=src_id,
                                batch_id=body.get("batch_id"),
                                goal_text=str(body.get("goal_text") or ""),
                                field_name=body.get("field_name"),
                                raw_path=body.get("raw_path"),
                                inputs=tpl_inputs,
                                use_llm=bool(body.get("use_llm", True)),
                                activate=bool(body.get("activate", True)),
                                session_id=sid,
                                base_url_override=str(base_ov) if base_ov else None,
                                proxy_node_id=body.get("proxy_node_id"),
                            )

                        threading.Thread(target=_bg_orch, daemon=True, name=f"orch-{sid}").start()
                        self._send_json(202, {"session_id": sid, "status": "running", "orch_id": oid})
                        return

                    res = orchestrator.run_orchestration(
                        oid,
                        url=in_url,
                        source_id=src_id,
                        batch_id=body.get("batch_id"),
                        goal_text=str(body.get("goal_text") or ""),
                        field_name=body.get("field_name"),
                        raw_path=body.get("raw_path"),
                        inputs=tpl_inputs,
                        use_llm=bool(body.get("use_llm", True)),
                        activate=bool(body.get("activate", True)),
                        base_url_override=str(base_ov) if base_ov else None,
                        proxy_node_id=body.get("proxy_node_id"),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/agent/custom":
                    created = service.custom_agents.create_agent(
                        role_id=str(body.get("role_id") or ""),
                        name=str(body.get("name") or ""),
                        short_label=str(body.get("short_label") or ""),
                        description=str(body.get("description") or ""),
                        tool_profile=str(body.get("tool_profile") or "readonly_data"),
                        hook_stage=str(body.get("hook_stage") or "manual"),
                        execution_mode=str(body.get("execution_mode") or "llm"),
                        inherit_llm_from=str(body.get("inherit_llm_from") or "controller"),
                        system_prompt=str(body.get("system_prompt") or ""),
                        enabled=bool(body.get("enabled", True)),
                    )
                    self._send_json(200, {"agent": created, "agents": service.custom_agents.list_agents()})
                    return

                if path.startswith("/api/agent/custom/") and path.endswith("/update"):
                    rid = unquote(path[len("/api/agent/custom/") : -len("/update")].strip("/"))
                    updated = service.custom_agents.update_agent(rid, body)
                    self._send_json(200, {"agent": updated, "agents": service.custom_agents.list_agents()})
                    return

                if path.startswith("/api/agent/custom/") and path.endswith("/delete"):
                    rid = unquote(path[len("/api/agent/custom/") : -len("/delete")].strip("/"))
                    res = service.custom_agents.delete_agent(rid)
                    self._send_json(200, {**res, "agents": service.custom_agents.list_agents()})
                    return

                if path == "/api/agent/target/normalize":
                    res = normalize_target(
                        url=str(body.get("url") or ""),
                        goal_text=str(body.get("goal_text") or ""),
                        structured_sample=body.get("structured_sample"),
                        domain=body.get("domain"),
                        source_id=body.get("source_id"),
                        constraints=body.get("constraints"),
                        domains_dir=service.root / "config" / "domains",
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/agent/sessions":
                    title = str(body.get("title") or "新协作会话").strip()
                    sess = service.workbench.create_session(title=title, target={}, kind="intake", status="idle")
                    self._send_json(200, sess)
                    return

                if path.startswith("/api/agent/sessions/") and path.endswith("/delete"):
                    sid = unquote(path[len("/api/agent/sessions/") : -len("/delete")].strip("/"))
                    res = service.workbench.delete_session(sid)
                    self._send_json(200, res)
                    return

                if path.startswith("/api/agent/sessions/") and path.endswith("/cancel"):
                    sid = unquote(path[len("/api/agent/sessions/") : -len("/cancel")].strip("/"))
                    res = service.workbench.cancel_session(sid)
                    self._send_json(200, res)
                    return

                if path.startswith("/api/agent/sessions/") and path.endswith("/message"):
                    sid = unquote(path[len("/api/agent/sessions/") : -len("/message")].strip("/"))
                    task_kind = str(body.get("task_kind") or "onboard").strip()
                    use_llm = bool(body.get("use_llm", True))
                    default_orch_map = {
                        "onboard": "orch_intake_full",
                        "probe": "orch_probe_only",
                        "pagination_decide": "orch_pagination_decide",
                        "fields": "orch_fields_offline",
                        "warn": "orch_repair_abcd",
                    }
                    req_orch_id = str(body.get("orchestration_id") or "").strip()
                    if not req_orch_id and task_kind in default_orch_map:
                        req_orch_id = default_orch_map[task_kind]
                    if req_orch_id:
                        orch_obj = service.orchestrations.get_orchestration(req_orch_id)
                        service.workbench.lock_session_orchestration(
                            sid,
                            orchestration_id=req_orch_id,
                            orchestration_name=(orch_obj or {}).get("name") or req_orch_id,
                        )
                    if task_kind == "orchestration":
                        if not req_orch_id:
                            raise ValueError("请选择要运行的编排。")
                        tpl_inputs = body.get("inputs") if isinstance(body.get("inputs"), dict) else {}
                        src_id = str(body.get("source_id") or tpl_inputs.get("source_id") or "").strip() or None
                        in_url = str(body.get("url") or tpl_inputs.get("url") or "").strip() or None
                        content = str(body.get("content") or tpl_inputs.get("content") or tpl_inputs.get("goal_text") or f"启动编排 {req_orch_id}").strip()
                        service.workbench.record_user_message(
                            sid,
                            content,
                            task_kind="orchestration",
                            meta={"orchestration_id": req_orch_id, "source_id": src_id, "url": in_url, "inputs": tpl_inputs},
                        )
                        is_demo = (in_url and "example.org" in in_url.lower()) or src_id in ("demo_jobs", "demo_news")
                        base_ov = body.get("base_url_override") or (default_mock_base_url if is_demo else None)

                        def _bg_sess_orch() -> None:
                            orchestrator.run_orchestration(
                                req_orch_id,
                                url=in_url,
                                source_id=src_id,
                                goal_text=content,
                                field_name=body.get("field_name") or tpl_inputs.get("field_name"),
                                raw_path=body.get("raw_path") or tpl_inputs.get("raw_path"),
                                inputs=tpl_inputs,
                                use_llm=use_llm,
                                session_id=sid,
                                base_url_override=str(base_ov) if base_ov else None,
                                proxy_node_id=body.get("proxy_node_id") or tpl_inputs.get("proxy_node_id"),
                            )

                        threading.Thread(target=_bg_sess_orch, daemon=True, name=f"sess-orch-{sid}").start()
                        self._send_json(202, {"session_id": sid, "status": "running", "task_kind": "orchestration", "orchestration_id": req_orch_id})
                        return
                    if task_kind == "pagination_decide":
                        src_id = str(body.get("source_id") or "").strip()
                        if not src_id:
                            raise ValueError("请选择要执行分页决策的数据源。")
                        msg = str(body.get("content") or f"派发分页决策 Agent 对 {src_id} 执行只读分页预估").strip()
                        service.workbench.record_user_message(sid, msg, task_kind="pagination_decide", meta={"source_id": src_id})
                        res = orchestrator.run_pagination_decide(source_id=src_id, session_id=sid)
                        self._send_json(200, res)
                        return

                    if task_kind == "follow":
                        content = str(body.get("content") or body.get("notes") or "").strip()
                        if not content:
                            raise ValueError("请填写补充说明或问题内容。")

                        def _bg_follow() -> None:
                            orchestrator.handle_followup_message(sid, content, use_llm=use_llm)

                        threading.Thread(target=_bg_follow, daemon=True, name=f"follow-{sid}").start()
                        self._send_json(202, {"session_id": sid, "status": "running", "task_kind": "follow"})
                        return

                    if task_kind == "custom":
                        role_id = str(body.get("role_id") or "").strip()
                        src_id = str(body.get("source_id") or "").strip() or None
                        batch_id = str(body.get("batch_id") or "").strip() or None
                        content = str(body.get("content") or body.get("notes") or f"执行自定义 Agent {role_id}").strip()
                        if not role_id:
                            raise ValueError("请选择要派发的自定义 Agent。")
                        service.workbench.record_user_message(
                            sid,
                            content,
                            task_kind="custom",
                            meta={"role_id": role_id, "source_id": src_id},
                        )

                        def _bg_custom() -> None:
                            orchestrator.run_custom_agent(
                                role_id=role_id,
                                task_prompt=content,
                                source_id=src_id,
                                batch_id=batch_id,
                                session_id=sid,
                                use_llm=use_llm,
                            )

                        threading.Thread(target=_bg_custom, daemon=True, name=f"custom-{sid}").start()
                        self._send_json(202, {"session_id": sid, "status": "running", "task_kind": "custom", "role_id": role_id})
                        return

                    if task_kind == "fields":
                        src_id = str(body.get("source_id") or "").strip()
                        field_name = str(body.get("field_name") or "").strip() or None
                        raw_path = str(body.get("raw_path") or "").strip() or None
                        content = str(body.get("content") or body.get("notes") or f"新增字段 {field_name or ''}").strip()
                        if not src_id:
                            raise ValueError("请选择要新增字段的数据源。")
                        service.workbench.record_user_message(
                            sid,
                            content,
                            task_kind="fields",
                            meta={"source_id": src_id, "field_name": field_name, "raw_path": raw_path},
                        )

                        def _bg_fields() -> None:
                            orchestrator.run_field_update(
                                source_id=src_id,
                                field_request=content,
                                field_name=field_name,
                                raw_path=raw_path,
                                session_id=sid,
                                use_llm=use_llm,
                            )

                        threading.Thread(target=_bg_fields, daemon=True, name=f"fields-{sid}").start()
                        self._send_json(202, {"session_id": sid, "status": "running", "task_kind": "fields", "source_id": src_id})
                        return

                    if task_kind in ("warn", "fix"):
                        src_id = str(body.get("source_id") or "").strip()
                        content = str(body.get("content") or body.get("notes") or f"人工发起 {task_kind} 排查").strip()
                        service.workbench.record_user_message(sid, content, task_kind=task_kind, meta={"source_id": src_id})
                        st_snap = service.store.read()
                        src_batches = [b for b in st_snap.get("batches", {}).values() if b.get("source_id") == src_id]
                        src_batches.sort(key=lambda x: x.get("started_at", ""), reverse=True)
                        target_batch = next((b for b in src_batches if b.get("exit_code") != 0), None) or (src_batches[0] if src_batches else None)

                        if src_id and target_batch:
                            target_batch_id = target_batch["run_id"]

                            def _bg_repair() -> None:
                                orchestrator.run_repair_triage(
                                    source_id=src_id,
                                    batch_id=target_batch_id,
                                    issue=content,
                                    initiated_by="human",
                                    session_id=sid,
                                    use_llm=use_llm,
                                )

                            threading.Thread(target=_bg_repair, daemon=True, name=f"repair-{sid}").start()
                            self._send_json(
                                202,
                                {"session_id": sid, "status": "running", "task_kind": task_kind, "batch_id": target_batch_id},
                            )
                            return

                        def _bg_rev() -> None:
                            orchestrator.handle_followup_message(sid, f"[{task_kind}] source={src_id} {content}", use_llm=use_llm)

                        threading.Thread(target=_bg_rev, daemon=True, name=f"rev-{sid}").start()
                        self._send_json(202, {"session_id": sid, "status": "running", "task_kind": task_kind})
                        return

                    # onboard or probe inside existing session!
                    in_url = str(body.get("url") or "").strip()
                    if not in_url:
                        raise ValueError("请填写入口 URL。")
                    is_demo_url = "example.org" in in_url.lower()
                    base_override = body.get("base_url_override") or (default_mock_base_url if is_demo_url else None)
                    probe_only = task_kind == "probe"
                    enable_js_reverse = bool(body.get("enable_js_reverse", True))
                    proxy_node_id = str(body.get("proxy_node_id") or "").strip() or None
                    sess, tgt = orchestrator.prepare_intake_session(
                        url=in_url,
                        goal_text=str(body.get("goal_text") or ""),
                        structured_sample=body.get("structured_sample"),
                        constraints=body.get("constraints"),
                        session_id=sid,
                        probe_only=probe_only,
                        source_id_override=str(body.get("source_id") or "").strip() or None,
                        user_message=str(body.get("content") or "").strip() or None,
                    )

                    def _bg_msg() -> None:
                        orchestrator.run_intake_pipeline(
                            url=in_url,
                            goal_text=str(body.get("goal_text") or ""),
                            structured_sample=body.get("structured_sample"),
                            base_url_override=str(base_override) if base_override else None,
                            constraints=body.get("constraints"),
                            flow_version=str(body.get("flow_version") or "v1"),
                            use_llm=use_llm,
                            activate=bool(body.get("activate", True)),
                            probe_only=probe_only,
                            enable_js_reverse=enable_js_reverse,
                            proxy_node_id=proxy_node_id,
                            existing_session=sess,
                            existing_target=tgt,
                        )

                    threading.Thread(target=_bg_msg, daemon=True, name=f"intake-{sid}").start()
                    self._send_json(
                        202,
                        {
                            "session_id": sid,
                            "status": "running",
                            "target": tgt,
                            "task_kind": task_kind,
                            "enable_js_reverse": enable_js_reverse,
                            "proxy_node_id": proxy_node_id,
                        },
                    )
                    return

                if path == "/api/agent/intake":
                    in_url = str(body.get("url") or "https://jobs.example.org/open").strip()
                    # ONLY apply default_mock_base_url to demo/example.org fixture URLs — NEVER hijack real external URLs!
                    is_demo_url = "example.org" in in_url.lower()
                    base_override = body.get("base_url_override") or (default_mock_base_url if is_demo_url else None)
                    async_mode = bool(body.get("async", False))
                    probe_only = bool(body.get("probe_only", False))
                    enable_js_reverse = bool(body.get("enable_js_reverse", True))
                    proxy_node_id = str(body.get("proxy_node_id") or "").strip() or None
                    sid_reuse = str(body.get("session_id") or "").strip() or None
                    if async_mode:
                        sess, tgt = orchestrator.prepare_intake_session(
                            url=in_url,
                            goal_text=str(body.get("goal_text") or ""),
                            structured_sample=body.get("structured_sample"),
                            constraints=body.get("constraints"),
                            session_id=sid_reuse,
                            probe_only=probe_only,
                            source_id_override=str(body.get("source_id") or "").strip() or None,
                        )

                        def _bg() -> None:
                            orchestrator.run_intake_pipeline(
                                url=in_url,
                                goal_text=str(body.get("goal_text") or ""),
                                structured_sample=body.get("structured_sample"),
                                base_url_override=str(base_override) if base_override else None,
                                constraints=body.get("constraints"),
                                flow_version=str(body.get("flow_version") or "v1"),
                                use_llm=bool(body.get("use_llm", False)),
                                activate=bool(body.get("activate", True)),
                                probe_only=probe_only,
                                enable_js_reverse=enable_js_reverse,
                                proxy_node_id=proxy_node_id,
                                existing_session=sess,
                                existing_target=tgt,
                            )

                        threading.Thread(target=_bg, daemon=True, name=f"intake-{sess['session_id']}").start()
                        self._send_json(202, {"session_id": sess["session_id"], "status": "running", "target": tgt})
                        return

                    res = orchestrator.run_intake_pipeline(
                        url=in_url,
                        goal_text=str(body.get("goal_text") or ""),
                        structured_sample=body.get("structured_sample"),
                        base_url_override=str(base_override) if base_override else None,
                        constraints=body.get("constraints"),
                        flow_version=str(body.get("flow_version") or "v1"),
                        use_llm=bool(body.get("use_llm", False)),
                        activate=bool(body.get("activate", True)),
                        probe_only=probe_only,
                        enable_js_reverse=enable_js_reverse,
                        proxy_node_id=proxy_node_id,
                        session_id=sid_reuse,
                        source_id_override=str(body.get("source_id") or "").strip() or None,
                    )
                    self._send_json(200, res)
                    return

                if path.startswith("/api/agent/sessions/") and path.endswith("/approve-candidate"):
                    sid = unquote(path[len("/api/agent/sessions/") : -len("/approve-candidate")].strip("/"))
                    action = str(body.get("action") or "verify_and_activate").strip()
                    note = str(body.get("note") or "").strip()
                    base_ov = body.get("base_url_override") or None
                    if not base_ov and default_mock_base_url:
                        d_sess = service.workbench.get_session_detail(sid)
                        sid_src = str((d_sess.get("pending_approval") or {}).get("source_id") or "")
                        if sid_src in ("demo_jobs", "demo_news"):
                            base_ov = default_mock_base_url
                    res = orchestrator.approve_candidate_package(
                        sid,
                        action=action,
                        base_url_override=str(base_ov) if base_ov else None,
                        note=note,
                    )
                    self._send_json(200, res)
                    return

                if path.startswith("/api/agent/sessions/") and path.endswith("/reprobe"):
                    sid = unquote(path[len("/api/agent/sessions/") : -len("/reprobe")].strip("/"))
                    d_sess = service.workbench.get_session_detail(sid)
                    sugg = (d_sess.get("reprobe_suggestions") or [None])[-1] or {}
                    src_id = str(body.get("source_id") or sugg.get("source_id") or d_sess["session"].get("source_id") or "").strip()
                    in_url = str(body.get("url") or sugg.get("url") or d_sess["target"].get("url") or "").strip()
                    next_ver = str(body.get("flow_version") or sugg.get("next_version") or orchestrator._next_flow_version(src_id))
                    if not src_id or not in_url:
                        raise ValueError("缺少重探所需的 source_id 或 url。")
                    is_demo_url = "example.org" in in_url.lower()
                    base_ov = body.get("base_url_override") or (default_mock_base_url if is_demo_url else None)
                    sess, tgt = orchestrator.prepare_intake_session(
                        url=in_url,
                        goal_text=str(body.get("goal_text") or f"增量重探修订 {src_id} ({next_ver})"),
                        source_id_override=src_id,
                        user_message=f"由会话 {sid} 触发增量重探修订 {src_id} → {next_ver}",
                    )

                    def _bg_reprobe() -> None:
                        orchestrator.run_intake_pipeline(
                            url=in_url,
                            base_url_override=str(base_ov) if base_ov else None,
                            flow_version=next_ver,
                            use_llm=bool(body.get("use_llm", False)),
                            activate=bool(body.get("activate", False)),
                            existing_session=sess,
                            existing_target=tgt,
                        )

                    threading.Thread(target=_bg_reprobe, daemon=True, name=f"reprobe-{sess['session_id']}").start()
                    self._send_json(202, {"session_id": sess["session_id"], "status": "running", "source_id": src_id, "flow_version": next_ver})
                    return

                if path.startswith("/api/agent/sessions/") and path.endswith("/curate-from-session"):
                    sid = unquote(path[len("/api/agent/sessions/") : -len("/curate-from-session")].strip("/"))
                    res = orchestrator.curate_template_from_session(
                        sid,
                        target_role=body.get("target_role"),
                        kind=str(body.get("kind") or "composite"),
                        name=body.get("name"),
                        version=str(body.get("version") or "v1"),
                        use_llm=bool(body.get("use_llm", False)),
                    )
                    self._send_json(200, res)
                    return

                if path.startswith("/api/agent/sessions/") and path.endswith("/attach-local-browser"):
                    sid = unquote(path[len("/api/agent/sessions/") : -len("/attach-local-browser")].strip("/"))
                    cdp_url = str(body.get("cdp_url") or "http://127.0.0.1:19222").strip()
                    incognito_ok = bool(body.get("incognito_confirmed", False))
                    use_llm = bool(body.get("use_llm", False))
                    if not incognito_ok:
                        raise ValueError("请先确认本机已以无痕模式（--incognito）启动 Google Chrome。")

                    def _bg_resume() -> None:
                        orchestrator.resume_with_local_incognito_browser(
                            sid, cdp_url=cdp_url, incognito_confirmed=incognito_ok, use_llm=use_llm
                        )

                    threading.Thread(target=_bg_resume, daemon=True, name=f"local-cdp-{sid}").start()
                    self._send_json(202, {"session_id": sid, "status": "running", "cdp_url": cdp_url})
                    return

                if path == "/api/agent/revisions":
                    res = service.initiate_manual_revision(
                        source_id=str(body["source_id"]),
                        batch_id=str(body["batch_id"]),
                        issue=str(body.get("issue") or "人工发起字段/口径修正"),
                        initiated_by=str(body.get("initiated_by") or "human"),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/agent/repair":
                    res = orchestrator.run_repair_triage(
                        source_id=str(body["source_id"]),
                        batch_id=str(body["batch_id"]),
                        issue=str(body.get("issue") or "人工发起批次异常 A/B/C/D 四分类归因与修复"),
                        initiated_by=str(body.get("initiated_by") or "human"),
                        session_id=body.get("session_id"),
                        use_llm=bool(body.get("use_llm", False)),
                        max_rounds=int(body.get("max_rounds", 2)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/agent/curate-template":
                    res = orchestrator.run_template_curation(
                        target_role=str(body["target_role"]),
                        kind=str(body["kind"]),
                        name=str(body["name"]),
                        version=str(body["version"]),
                        candidate_dir=str(body["candidate_dir"]),
                        depends_on=body.get("depends_on"),
                        use_llm=bool(body.get("use_llm", False)),
                        session_id=body.get("session_id"),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/agent/decisions":
                    res = service.workbench.record_decision(
                        str(body["session_id"]),
                        role=str(body["role"]),
                        decision=str(body["decision"]),
                        basis=str(body["basis"]),
                        ticket_id=body.get("ticket_id"),
                        input_refs=body.get("input_refs"),
                        artifact_refs=body.get("artifact_refs"),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/agent/dispatch":
                    res = service.workbench.dispatch_ticket(
                        str(body["session_id"]),
                        actor_role=str(body["actor_role"]),
                        target_role=str(body["target_role"]),
                        purpose=str(body["purpose"]),
                        authorized_inputs=body.get("authorized_inputs"),
                    )
                    self._send_json(200, res)
                    return

                if path.startswith("/api/sources/") and path.endswith("/pagination-config"):
                    parts = path.strip("/").split("/")
                    source_id = unquote(parts[2])
                    res = service.update_source_pagination_config(source_id, body)
                    self._send_json(200, res)
                    return

                if path.startswith("/api/sources/") and path.endswith("/run"):
                    parts = path.strip("/").split("/")
                    source_id = unquote(parts[2])
                    run_cfg = dict(body.get("run_cfg") or {})
                    # ONLY inject default_mock_base_url for demo fixture sources (demo_jobs / demo_news)
                    if default_mock_base_url and source_id in ("demo_jobs", "demo_news") and "base_url_override" not in run_cfg:
                        run_cfg["base_url_override"] = default_mock_base_url
                        run_cfg.setdefault("reset_mock_server", True)
                    res = service.run_source(
                        source_id,
                        version=body.get("version"),
                        run_cfg=run_cfg,
                        mode=str(body.get("mode") or "run"),
                        batch_label=body.get("batch_label"),
                        clean_overrides=body.get("clean_overrides"),
                        check_expected=body.get("check_expected"),
                    )
                    if bool(body.get("record_pagination_session", False)) and res.get("pagination_decision"):
                        try:
                            pd_sess = orchestrator.run_pagination_decide(
                                source_id=source_id,
                                actual_decision=res["pagination_decision"],
                                batch_run_id=res.get("run_id"),
                            )
                            res["pagination_session_id"] = pd_sess["session_id"]
                        except Exception:
                            logger.warning("Failed recording pagination decision session for source_id=%s", source_id, exc_info=True)
                    self._send_json(200, res)
                    return

                if path.startswith("/api/sources/") and path.endswith("/switch"):
                    parts = path.strip("/").split("/")
                    source_id = unquote(parts[2])
                    res = service.switch_version(source_id, str(body["version"]), note=str(body.get("note") or ""))
                    self._send_json(200, res)
                    return

                if path.startswith("/api/sources/") and path.endswith("/replay"):
                    parts = path.strip("/").split("/")
                    source_id = unquote(parts[2])
                    res = service.replay_batch(
                        source_id,
                        str(body["source_run_id"]),
                        version=body.get("version"),
                        clean_overrides=body.get("clean_overrides"),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/nodes":
                    res = service.update_node(str(body["node_id"]), body)
                    self._send_json(200, res)
                    return

                if path == "/api/nodes/import":
                    res = service.import_singbox_urls(
                        str(body.get("uris") or body.get("url") or ""),
                        role=str(body.get("role") or "relay"),
                        enabled=bool(body.get("enabled", True)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/nodes/chain":
                    res = service.create_chain_node(
                        relay_node_id=str(body["relay_node_id"]),
                        exit_node_id=str(body["exit_node_id"]),
                        name=str(body.get("name") or ""),
                        enabled=bool(body.get("enabled", True)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/nodes/delete":
                    res = service.delete_node(str(body["node_id"]))
                    self._send_json(200, res)
                    return

                if path == "/api/nodes/reload":
                    res = service.singbox.reload(service.list_nodes())
                    self._send_json(200, {"singbox": res})
                    return

                if path.startswith("/api/schedules/") and path.endswith("/toggle"):
                    parts = path.strip("/").split("/")
                    sch_id = unquote(parts[2])
                    enabled = bool(body.get("enabled", True))
                    self._send_json(200, service.toggle_schedule(sch_id, enabled))
                    return

                if path == "/api/schedules":
                    res = service.add_schedule(
                        str(body["source_id"]),
                        str(body.get("cron") or "0 9 * * *"),
                        str(body.get("name") or ""),
                    )
                    self._send_json(200, res)
                    return

                self._send_json(404, {"error": f"Unknown POST endpoint: {path}"})
            except Exception as exc:
                self._handle_error(exc)

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if not self._check_auth(path, qs):
                return

            try:
                if path.startswith("/api/schedules/"):
                    sch_id = unquote(path.split("/api/schedules/", 1)[1].strip("/"))
                    res = service.delete_schedule(sch_id)
                    self._send_json(200, res)
                    return
                if path.startswith("/api/agent/orchestrations/"):
                    oid = unquote(path.split("/api/agent/orchestrations/", 1)[1].strip("/"))
                    res = service.orchestrations.delete_orchestration(oid)
                    self._send_json(200, {**res, "orchestrations": service.orchestrations.list_orchestrations()})
                    return
                if path.startswith("/api/agent/custom/"):
                    rid = unquote(path.split("/api/agent/custom/", 1)[1].strip("/"))
                    res = service.custom_agents.delete_agent(rid)
                    self._send_json(200, {**res, "agents": service.custom_agents.list_agents()})
                    return
                if path.startswith("/api/agent/sessions/"):
                    sid = unquote(path.split("/api/agent/sessions/", 1)[1].strip("/"))
                    res = service.workbench.delete_session(sid)
                    service.store.delete_session_record(sid)
                    self._send_json(200, res)
                    return
                self._send_json(404, {"error": f"Unknown DELETE endpoint: {path}"})
            except Exception as exc:
                self._handle_error(exc)

    srv = ThreadingHTTPServer((host, port), Handler)
    return srv, service
