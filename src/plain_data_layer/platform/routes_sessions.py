"""REST handlers for interactive agent sessions, SSE streams, and message routing."""

from __future__ import annotations

import json
import logging
import time

from .routes_common import RequestContext, _demo_base_override, _qs_first, _start_bg

logger = logging.getLogger(__name__)


def _get_sessions(ctx: RequestContext) -> None:
    ctx.send_json(200, {"sessions": ctx.service.workbench.list_sessions()})


def _get_session_stream(ctx: RequestContext) -> None:
    sid = ctx.params["sid"]
    after_idx = int(_qs_first(ctx.qs, "after", "0") or "0")
    h = ctx.handler
    h.send_response(200)
    h.send_header("Content-Type", "text/event-stream; charset=utf-8")
    h.send_header("Cache-Control", "no-cache")
    h.send_header("Connection", "keep-alive")
    h.send_header("X-Accel-Buffering", "no")
    h.end_headers()
    sent_count = max(0, after_idx)
    deadline = time.monotonic() + 300.0
    try:
        while time.monotonic() < deadline:
            detail = ctx.service.workbench.get_session_detail(sid)
            events = detail.get("events") or []
            if len(events) > sent_count:
                for ev in events[sent_count:]:
                    chunk = f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8")
                    h.wfile.write(chunk)
                h.wfile.flush()
                sent_count = len(events)
            st = detail["session"].get("status", "")
            if st in ("completed", "blocked", "error", "waiting_local_browser", "cancelled"):
                done_ev = {"type": "done", "data": detail["session"]}
                h.wfile.write(f"data: {json.dumps(done_ev, ensure_ascii=False)}\n\n".encode("utf-8"))
                h.wfile.flush()
                break
            time.sleep(0.35)
    except (BrokenPipeError, ConnectionResetError, OSError, FileNotFoundError) as exc:
        logger.debug("SSE stream closed for session_id=%s: %s", sid, exc)


def _get_session_detail(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.workbench.get_session_detail(ctx.params["sid"]))


def _post_sessions(ctx: RequestContext) -> None:
    title = str(ctx.body.get("title") or "新协作会话").strip()
    sess = ctx.service.workbench.create_session(title=title, target={}, kind="intake", status="idle")
    ctx.send_json(200, sess)


def _post_session_delete(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.workbench.delete_session(ctx.params["sid"]))


def _post_session_cancel(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.workbench.cancel_session(ctx.params["sid"]))


_DEFAULT_ORCH_MAP = {
    "onboard": "orch_intake_full",
    "probe": "orch_probe_only",
    "pagination_decide": "orch_pagination_decide",
    "fields": "orch_fields_offline",
    "warn": "orch_repair_abcd",
}


def _msg_orchestration(ctx: RequestContext, sid: str, req_orch_id: str, use_llm: bool) -> None:
    if not req_orch_id:
        raise ValueError("请选择要运行的编排。")
    body = ctx.body
    tpl_inputs = body.get("inputs") if isinstance(body.get("inputs"), dict) else {}
    src_id = str(body.get("source_id") or tpl_inputs.get("source_id") or "").strip() or None
    in_url = str(body.get("url") or tpl_inputs.get("url") or "").strip() or None
    content = str(body.get("content") or tpl_inputs.get("content") or tpl_inputs.get("goal_text") or f"启动编排 {req_orch_id}").strip()
    ctx.service.workbench.record_user_message(
        sid,
        content,
        task_kind="orchestration",
        meta={"orchestration_id": req_orch_id, "source_id": src_id, "url": in_url, "inputs": tpl_inputs},
    )
    base_ov = _demo_base_override(
        ctx.default_mock_base_url,
        explicit=body.get("base_url_override"),
        url=in_url,
        source_id=src_id,
    )
    _start_bg(
        lambda: ctx.orchestrator.run_orchestration(
            req_orch_id,
            url=in_url,
            source_id=src_id,
            goal_text=content,
            field_name=body.get("field_name") or tpl_inputs.get("field_name"),
            raw_path=body.get("raw_path") or tpl_inputs.get("raw_path"),
            inputs=tpl_inputs,
            use_llm=use_llm,
            session_id=sid,
            base_url_override=base_ov,
            proxy_node_id=body.get("proxy_node_id") or tpl_inputs.get("proxy_node_id"),
        ),
        f"sess-orch-{sid}",
    )
    ctx.send_json(202, {"session_id": sid, "status": "running", "task_kind": "orchestration", "orchestration_id": req_orch_id})


def _msg_pagination_decide(ctx: RequestContext, sid: str) -> None:
    src_id = str(ctx.body.get("source_id") or "").strip()
    if not src_id:
        raise ValueError("请选择要执行分页决策的数据源。")
    msg = str(ctx.body.get("content") or f"派发分页决策 Agent 对 {src_id} 执行只读分页预估").strip()
    ctx.service.workbench.record_user_message(sid, msg, task_kind="pagination_decide", meta={"source_id": src_id})
    ctx.send_json(200, ctx.orchestrator.run_pagination_decide(source_id=src_id, session_id=sid))


def _msg_follow(ctx: RequestContext, sid: str, use_llm: bool) -> None:
    content = str(ctx.body.get("content") or ctx.body.get("notes") or "").strip()
    if not content:
        raise ValueError("请填写补充说明或问题内容。")
    _start_bg(lambda: ctx.orchestrator.handle_followup_message(sid, content, use_llm=use_llm), f"follow-{sid}")
    ctx.send_json(202, {"session_id": sid, "status": "running", "task_kind": "follow"})


def _msg_custom(ctx: RequestContext, sid: str, use_llm: bool) -> None:
    body = ctx.body
    role_id = str(body.get("role_id") or "").strip()
    src_id = str(body.get("source_id") or "").strip() or None
    batch_id = str(body.get("batch_id") or "").strip() or None
    content = str(body.get("content") or body.get("notes") or f"执行自定义 Agent {role_id}").strip()
    if not role_id:
        raise ValueError("请选择要派发的自定义 Agent。")
    ctx.service.workbench.record_user_message(sid, content, task_kind="custom", meta={"role_id": role_id, "source_id": src_id})
    _start_bg(
        lambda: ctx.orchestrator.run_custom_agent(
            role_id=role_id,
            task_prompt=content,
            source_id=src_id,
            batch_id=batch_id,
            session_id=sid,
            use_llm=use_llm,
        ),
        f"custom-{sid}",
    )
    ctx.send_json(202, {"session_id": sid, "status": "running", "task_kind": "custom", "role_id": role_id})


def _msg_fields(ctx: RequestContext, sid: str, use_llm: bool) -> None:
    body = ctx.body
    src_id = str(body.get("source_id") or "").strip()
    field_name = str(body.get("field_name") or "").strip() or None
    raw_path = str(body.get("raw_path") or "").strip() or None
    content = str(body.get("content") or body.get("notes") or f"新增字段 {field_name or ''}").strip()
    if not src_id:
        raise ValueError("请选择要新增字段的数据源。")
    ctx.service.workbench.record_user_message(
        sid,
        content,
        task_kind="fields",
        meta={"source_id": src_id, "field_name": field_name, "raw_path": raw_path},
    )
    _start_bg(
        lambda: ctx.orchestrator.run_field_update(
            source_id=src_id,
            field_request=content,
            field_name=field_name,
            raw_path=raw_path,
            session_id=sid,
            use_llm=use_llm,
        ),
        f"fields-{sid}",
    )
    ctx.send_json(202, {"session_id": sid, "status": "running", "task_kind": "fields", "source_id": src_id})


def _msg_warn_or_fix(ctx: RequestContext, sid: str, task_kind: str, use_llm: bool) -> None:
    body = ctx.body
    src_id = str(body.get("source_id") or "").strip()
    content = str(body.get("content") or body.get("notes") or f"人工发起 {task_kind} 排查").strip()
    ctx.service.workbench.record_user_message(sid, content, task_kind=task_kind, meta={"source_id": src_id})
    st_snap = ctx.service.store.read()
    src_batches = [b for b in st_snap.get("batches", {}).values() if b.get("source_id") == src_id]
    src_batches.sort(key=lambda x: x.get("started_at", ""), reverse=True)
    target_batch = next((b for b in src_batches if b.get("exit_code") != 0), None) or (src_batches[0] if src_batches else None)
    if src_id and target_batch:
        target_batch_id = target_batch["run_id"]
        _start_bg(
            lambda: ctx.orchestrator.run_repair_triage(
                source_id=src_id,
                batch_id=target_batch_id,
                issue=content,
                initiated_by="human",
                session_id=sid,
                use_llm=use_llm,
            ),
            f"repair-{sid}",
        )
        ctx.send_json(202, {"session_id": sid, "status": "running", "task_kind": task_kind, "batch_id": target_batch_id})
        return
    _start_bg(
        lambda: ctx.orchestrator.handle_followup_message(sid, f"[{task_kind}] source={src_id} {content}", use_llm=use_llm),
        f"rev-{sid}",
    )
    ctx.send_json(202, {"session_id": sid, "status": "running", "task_kind": task_kind})


def _msg_onboard_or_probe(ctx: RequestContext, sid: str, task_kind: str, use_llm: bool) -> None:
    body = ctx.body
    in_url = str(body.get("url") or "").strip()
    if not in_url:
        raise ValueError("请填写入口 URL。")
    base_override = _demo_base_override(ctx.default_mock_base_url, explicit=body.get("base_url_override"), url=in_url)
    probe_only = task_kind == "probe"
    enable_js_reverse = bool(body.get("enable_js_reverse", True))
    proxy_node_id = str(body.get("proxy_node_id") or "").strip() or None
    sess, tgt = ctx.orchestrator.prepare_intake_session(
        url=in_url,
        goal_text=str(body.get("goal_text") or ""),
        structured_sample=body.get("structured_sample"),
        constraints=body.get("constraints"),
        session_id=sid,
        probe_only=probe_only,
        source_id_override=str(body.get("source_id") or "").strip() or None,
        user_message=str(body.get("content") or "").strip() or None,
    )
    _start_bg(
        lambda: ctx.orchestrator.run_intake_pipeline(
            url=in_url,
            goal_text=str(body.get("goal_text") or ""),
            structured_sample=body.get("structured_sample"),
            base_url_override=base_override,
            constraints=body.get("constraints"),
            flow_version=str(body.get("flow_version") or "v1"),
            use_llm=use_llm,
            activate=bool(body.get("activate", True)),
            probe_only=probe_only,
            enable_js_reverse=enable_js_reverse,
            proxy_node_id=proxy_node_id,
            existing_session=sess,
            existing_target=tgt,
        ),
        f"intake-{sid}",
    )
    ctx.send_json(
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


def _post_session_message(ctx: RequestContext) -> None:
    sid = ctx.params["sid"]
    body = ctx.body
    task_kind = str(body.get("task_kind") or "onboard").strip()
    use_llm = bool(body.get("use_llm", True))
    req_orch_id = str(body.get("orchestration_id") or "").strip()
    if not req_orch_id and task_kind in _DEFAULT_ORCH_MAP:
        req_orch_id = _DEFAULT_ORCH_MAP[task_kind]
    if req_orch_id:
        orch_obj = ctx.service.orchestrations.get_orchestration(req_orch_id)
        ctx.service.workbench.lock_session_orchestration(
            sid,
            orchestration_id=req_orch_id,
            orchestration_name=(orch_obj or {}).get("name") or req_orch_id,
        )
    if task_kind == "orchestration":
        _msg_orchestration(ctx, sid, req_orch_id, use_llm)
    elif task_kind == "pagination_decide":
        _msg_pagination_decide(ctx, sid)
    elif task_kind == "follow":
        _msg_follow(ctx, sid, use_llm)
    elif task_kind == "custom":
        _msg_custom(ctx, sid, use_llm)
    elif task_kind == "fields":
        _msg_fields(ctx, sid, use_llm)
    elif task_kind in ("warn", "fix"):
        _msg_warn_or_fix(ctx, sid, task_kind, use_llm)
    else:
        _msg_onboard_or_probe(ctx, sid, task_kind, use_llm)


def _post_session_approve_candidate(ctx: RequestContext) -> None:
    sid = ctx.params["sid"]
    body = ctx.body
    base_ov = body.get("base_url_override") or None
    if not base_ov and ctx.default_mock_base_url:
        d_sess = ctx.service.workbench.get_session_detail(sid)
        sid_src = str((d_sess.get("pending_approval") or {}).get("source_id") or "")
        if sid_src in ("demo_jobs", "demo_news"):
            base_ov = ctx.default_mock_base_url
    res = ctx.orchestrator.approve_candidate_package(
        sid,
        action=str(body.get("action") or "verify_and_activate").strip(),
        base_url_override=str(base_ov) if base_ov else None,
        note=str(body.get("note") or "").strip(),
    )
    ctx.send_json(200, res)


def _post_session_reprobe(ctx: RequestContext) -> None:
    sid = ctx.params["sid"]
    body = ctx.body
    d_sess = ctx.service.workbench.get_session_detail(sid)
    sugg = (d_sess.get("reprobe_suggestions") or [None])[-1] or {}
    src_id = str(body.get("source_id") or sugg.get("source_id") or d_sess["session"].get("source_id") or "").strip()
    in_url = str(body.get("url") or sugg.get("url") or d_sess["target"].get("url") or "").strip()
    next_ver = str(body.get("flow_version") or sugg.get("next_version") or ctx.orchestrator._next_flow_version(src_id))
    if not src_id or not in_url:
        raise ValueError("缺少重探所需的 source_id 或 url。")
    base_ov = _demo_base_override(ctx.default_mock_base_url, explicit=body.get("base_url_override"), url=in_url)
    sess, tgt = ctx.orchestrator.prepare_intake_session(
        url=in_url,
        goal_text=str(body.get("goal_text") or f"增量重探修订 {src_id} ({next_ver})"),
        source_id_override=src_id,
        user_message=f"由会话 {sid} 触发增量重探修订 {src_id} → {next_ver}",
    )
    _start_bg(
        lambda: ctx.orchestrator.run_intake_pipeline(
            url=in_url,
            base_url_override=base_ov,
            flow_version=next_ver,
            use_llm=bool(body.get("use_llm", False)),
            activate=bool(body.get("activate", False)),
            existing_session=sess,
            existing_target=tgt,
        ),
        f"reprobe-{sess['session_id']}",
    )
    ctx.send_json(202, {"session_id": sess["session_id"], "status": "running", "source_id": src_id, "flow_version": next_ver})


def _post_session_curate(ctx: RequestContext) -> None:
    body = ctx.body
    res = ctx.orchestrator.curate_template_from_session(
        ctx.params["sid"],
        target_role=body.get("target_role"),
        kind=str(body.get("kind") or "composite"),
        name=body.get("name"),
        version=str(body.get("version") or "v1"),
        use_llm=bool(body.get("use_llm", False)),
    )
    ctx.send_json(200, res)


def _post_session_attach_local_browser(ctx: RequestContext) -> None:
    sid = ctx.params["sid"]
    body = ctx.body
    cdp_url = str(body.get("cdp_url") or "http://127.0.0.1:19222").strip()
    incognito_ok = bool(body.get("incognito_confirmed", False))
    use_llm = bool(body.get("use_llm", False))
    if not incognito_ok:
        raise ValueError("请先确认本机已以无痕模式（--incognito）启动 Google Chrome。")
    _start_bg(
        lambda: ctx.orchestrator.resume_with_local_incognito_browser(
            sid, cdp_url=cdp_url, incognito_confirmed=incognito_ok, use_llm=use_llm
        ),
        f"local-cdp-{sid}",
    )
    ctx.send_json(202, {"session_id": sid, "status": "running", "cdp_url": cdp_url})


def _delete_session(ctx: RequestContext) -> None:
    sid = ctx.params["sid"]
    res = ctx.service.workbench.delete_session(sid)
    ctx.service.store.delete_session_record(sid)
    ctx.send_json(200, res)
