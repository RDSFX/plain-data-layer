"""ThreadingHTTPServer REST API + static Web Console UI for plain-data-layer."""

from __future__ import annotations

import json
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


def create_server(
    project_root: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    data_dir: str | Path | None = None,
    default_mock_base_url: str | None = None,
) -> tuple[ThreadingHTTPServer, PlatformService]:
    service = PlatformService(project_root, data_dir=data_dir)
    orchestrator = CollaborativeOrchestrator(service)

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

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            try:
                # Static UI assets
                if path == "/" or path == "/index.html":
                    self._send_bytes(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
                    return
                if path.startswith("/assets/"):
                    fname = path[len("/assets/") :]
                    fp = (WEB_DIR / fname).resolve()
                    if fp.exists() and fp.parent == WEB_DIR:
                        ctype, _ = mimetypes.guess_type(str(fp))
                        self._send_bytes(200, fp.read_bytes(), (ctype or "application/octet-stream") + "; charset=utf-8")
                        return
                    self._send_json(404, {"error": "asset not found"})
                    return

                # REST API
                if path == "/api/health":
                    self._send_json(200, {"ok": True, "version": "0.5.0"})
                    return

                if path == "/api/state":
                    self._send_json(200, service.get_pipeline_overview())
                    return

                if path == "/api/nodes":
                    self._send_json(200, {"nodes": service.list_nodes(), "singbox": service.singbox.status()})
                    return

                if path == "/api/agent/config":
                    self._send_json(200, service.get_llm_status())
                    return

                if path == "/api/agent/prompts":
                    data = {r: service.prompts.get_active_prompt(r) for r in AGENT_ROLES}
                    self._send_json(200, {"prompts": data})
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
                    except (BrokenPipeError, ConnectionResetError, OSError, FileNotFoundError):
                        pass
                    return

                if path.startswith("/api/agent/sessions/"):
                    sid = unquote(path.split("/api/agent/sessions/", 1)[1].strip("/"))
                    self._send_json(200, service.workbench.get_session_detail(sid))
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
                    self._send_json(200, service.get_domain_aggregation(dom))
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

            try:
                body = self._read_json_body()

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
                    if task_kind == "follow":
                        content = str(body.get("content") or body.get("notes") or "").strip()
                        if not content:
                            raise ValueError("请填写补充说明或问题内容。")

                        def _bg_follow() -> None:
                            orchestrator.handle_followup_message(sid, content, use_llm=use_llm)

                        threading.Thread(target=_bg_follow, daemon=True, name=f"follow-{sid}").start()
                        self._send_json(202, {"session_id": sid, "status": "running", "task_kind": "follow"})
                        return

                    if task_kind in ("warn", "fields", "fix"):
                        src_id = str(body.get("source_id") or "").strip()
                        content = str(body.get("content") or body.get("notes") or f"人工发起 {task_kind} 排查").strip()
                        service.workbench.record_user_message(sid, content, task_kind=task_kind, meta={"source_id": src_id})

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
                    enable_js_reverse = bool(body.get("enable_js_reverse", False))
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
                    enable_js_reverse = bool(body.get("enable_js_reverse", False))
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
            try:
                if path.startswith("/api/agent/sessions/"):
                    sid = unquote(path.split("/api/agent/sessions/", 1)[1].strip("/"))
                    res = service.workbench.delete_session(sid)
                    self._send_json(200, res)
                    return
                self._send_json(404, {"error": f"Unknown DELETE endpoint: {path}"})
            except Exception as exc:
                self._handle_error(exc)

    srv = ThreadingHTTPServer((host, port), Handler)
    return srv, service
