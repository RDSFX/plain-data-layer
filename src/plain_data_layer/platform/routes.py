"""Declarative REST route table and handlers for the plain-data-layer platform server."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import unquote

from ..agents.config import AGENT_ROLES, SPECIALIST_ROLES
from ..agents.target import normalize_target

logger = logging.getLogger(__name__)

RouteHandler = Callable[["RequestContext"], None]


@dataclass
class RequestContext:
    handler: Any
    service: Any
    orchestrator: Any
    default_mock_base_url: str | None
    path: str
    qs: dict[str, list[str]]
    body: dict[str, Any] = field(default_factory=dict)
    params: dict[str, str] = field(default_factory=dict)

    def send_json(self, code: int, payload: Any) -> None:
        self.handler._send_json(code, payload)

    def send_bytes(self, code: int, data: bytes, content_type: str, download_name: str | None = None) -> None:
        self.handler._send_bytes(code, data, content_type, download_name=download_name)


def _qs_first(qs: dict[str, list[str]], key: str, default: str | None = None) -> str | None:
    vals = qs.get(key)
    if not vals:
        return default
    return vals[0]


def _is_demo_url(url: str | None) -> bool:
    return bool(url) and "example.org" in url.lower()


def _demo_base_override(
    default_mock_base_url: str | None,
    *,
    explicit: Any = None,
    url: str | None = None,
    source_id: str | None = None,
) -> str | None:
    if explicit:
        return str(explicit)
    if not default_mock_base_url:
        return None
    if _is_demo_url(url) or source_id in ("demo_jobs", "demo_news"):
        return default_mock_base_url
    return None


def _start_bg(target: Callable[[], None], name: str) -> None:
    threading.Thread(target=target, daemon=True, name=name).start()


# ---------------- GET Handlers ----------------
def _get_health(ctx: RequestContext) -> None:
    ctx.send_json(200, {"ok": True, "version": "0.5.0", "database": ctx.service.get_db_status().get("backend")})


def _get_db_status(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.get_db_status())


def _get_state(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.get_pipeline_overview())


def _get_schedules(ctx: RequestContext) -> None:
    scheds = list(ctx.service.store.read().get("schedules", []))
    source_id = (_qs_first(ctx.qs, "source_id", "") or "").strip() or None
    if source_id:
        scheds = [s for s in scheds if s.get("source_id") == source_id]
    page_raw = _qs_first(ctx.qs, "page", None)
    if page_raw is not None:
        pg_num = max(1, int(page_raw or 1))
        ps = max(1, min(100, int(_qs_first(ctx.qs, "page_size", "8") or 8)))
        total = len(scheds)
        start = (pg_num - 1) * ps
        total_pages = max(1, (total + ps - 1) // ps) if total else 1
        ctx.send_json(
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
    ctx.send_json(200, {"schedules": scheds, "total": len(scheds)})


def _get_nodes(ctx: RequestContext) -> None:
    ctx.send_json(200, {"nodes": ctx.service.list_nodes(), "singbox": ctx.service.singbox.status()})


def _get_agent_config(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.get_llm_status())


def _get_agent_prompts(ctx: RequestContext) -> None:
    data = {r: ctx.service.prompts.get_active_prompt(r) for r in AGENT_ROLES}
    for ca in ctx.service.custom_agents.list_agents():
        rid = str(ca["role_id"])
        try:
            data[rid] = ctx.service.prompts.get_active_prompt(rid)
        except Exception:
            logger.debug("Failed loading active prompt for custom role=%s", rid, exc_info=True)
    ctx.send_json(200, {"prompts": data})


def _get_orchestrations(ctx: RequestContext) -> None:
    from ..agents.orchestrations import FAILURE_POLICIES, ORCH_CATEGORIES, PROMPT_FIELD_TYPES, STEP_CONDITIONS

    cat = _qs_first(ctx.qs, "category", None)
    ctx.send_json(
        200,
        {
            "orchestrations": ctx.service.orchestrations.list_orchestrations(category=cat),
            "available_roles": ctx.service.orchestrations.available_roles(),
            "categories": ORCH_CATEGORIES,
            "conditions": STEP_CONDITIONS,
            "failure_policies": FAILURE_POLICIES,
            "prompt_field_types": PROMPT_FIELD_TYPES,
        },
    )


def _get_orchestration_detail(ctx: RequestContext) -> None:
    oid = ctx.params["oid"]
    item = ctx.service.orchestrations.get_orchestration(oid)
    if not item:
        raise FileNotFoundError(f"未找到编排：{oid}")
    ctx.send_json(200, {"orchestration": item})


def _get_custom_agents(ctx: RequestContext) -> None:
    from ..agents.custom_agents import CUSTOM_AGENT_PRESETS, HOOK_STAGES, TOOL_PROFILES

    ctx.send_json(
        200,
        {
            "agents": ctx.service.custom_agents.list_agents(),
            "presets": CUSTOM_AGENT_PRESETS,
            "tool_profiles": TOOL_PROFILES,
            "hook_stages": HOOK_STAGES,
        },
    )


def _get_custom_agent_detail(ctx: RequestContext) -> None:
    rid = ctx.params["rid"]
    ag = ctx.service.custom_agents.get_agent(rid)
    if not ag:
        raise FileNotFoundError(f"未找到自定义 Agent：{rid}")
    ctx.send_json(200, {"agent": ag})


def _get_templates(ctx: RequestContext) -> None:
    role = _qs_first(ctx.qs, "role", None)
    query = _qs_first(ctx.qs, "q", "") or ""
    if role:
        ctx.send_json(200, ctx.service.templates.list_templates(role, query=query))
        return
    all_t = {r: ctx.service.templates.list_templates(r, query=query) for r in SPECIALIST_ROLES}
    ctx.send_json(200, {"templates": all_t})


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


def _get_batches(ctx: RequestContext) -> None:
    source_id = (_qs_first(ctx.qs, "source_id", "") or "").strip() or None
    exit_raw = (_qs_first(ctx.qs, "exit_code", "") or "").strip()
    exit_code = int(exit_raw) if exit_raw != "" else None
    mode = (_qs_first(ctx.qs, "mode", "") or "").strip() or None
    q = (_qs_first(ctx.qs, "q", "") or "").strip() or None
    pg_num = int(_qs_first(ctx.qs, "page", "1") or 1)
    ps = int(_qs_first(ctx.qs, "page_size", "10") or 10)
    ctx.send_json(
        200,
        ctx.service.list_batches_paginated(
            source_id=source_id,
            exit_code=exit_code,
            mode=mode,
            q=q,
            page=pg_num,
            page_size=ps,
        ),
    )


def _get_batch_records(ctx: RequestContext) -> None:
    run_id = ctx.params["run_id"]
    anom_raw = (_qs_first(ctx.qs, "anomalies_only", "0") or "0").strip().lower()
    anomalies_only = anom_raw in ("1", "true", "yes")
    q = (_qs_first(ctx.qs, "q", "") or "").strip() or None
    pg_num = int(_qs_first(ctx.qs, "page", "1") or 1)
    ps = int(_qs_first(ctx.qs, "page_size", "10") or 10)
    ctx.send_json(
        200,
        ctx.service.list_batch_records_paginated(
            run_id,
            anomalies_only=anomalies_only,
            q=q,
            page=pg_num,
            page_size=ps,
        ),
    )


def _get_batch_provenance(ctx: RequestContext) -> None:
    run_id = ctx.params["run_id"]
    record_id = _qs_first(ctx.qs, "record_id", "") or ""
    ctx.send_json(200, ctx.service.get_record_provenance(run_id, record_id))


def _get_batch_detail(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.get_batch_detail(ctx.params["run_id"]))


def _get_aggregate(ctx: RequestContext) -> None:
    dom = ctx.params["domain"]
    page_raw = _qs_first(ctx.qs, "page", None)
    page_val = int(page_raw) if page_raw not in (None, "") else None
    ps = int(_qs_first(ctx.qs, "page_size", "10") or 10)
    src_filter = (_qs_first(ctx.qs, "source_id", "") or "").strip() or None
    q = (_qs_first(ctx.qs, "q", "") or "").strip() or None
    ctx.send_json(
        200,
        ctx.service.get_domain_aggregation(
            dom,
            page=page_val,
            page_size=ps,
            source_id=src_filter,
            q=q,
        ),
    )


def _get_source_pagination_preview(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.preview_pagination_decision(ctx.params["source_id"]))


def _get_source_export(ctx: RequestContext) -> None:
    ver = _qs_first(ctx.qs, "version", None)
    zip_path = ctx.service.export_version(ctx.params["source_id"], ver)
    ctx.send_bytes(200, zip_path.read_bytes(), "application/zip", download_name=zip_path.name)


# ---------------- POST Handlers ----------------
def _post_db_test(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.test_db_connection(ctx.body or None))


def _post_db_config(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.update_db_config(ctx.body))


def _post_db_sync(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.sync_local_to_pg())


def _post_agent_config(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.update_llm_config(ctx.body.get("agents") or ctx.body))


def _post_agent_prompts(ctx: RequestContext) -> None:
    body = ctx.body
    res = ctx.service.prompts.save_and_enable_prompt(
        str(body["role"]),
        str(body["content"]),
        actor_role=str(body.get("actor_role") or "designer"),
        note=str(body.get("note") or ""),
        enable=bool(body.get("enable", True)),
    )
    ctx.send_json(200, res)


def _post_orchestrations(ctx: RequestContext) -> None:
    body = ctx.body
    created = ctx.service.orchestrations.create_orchestration(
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
    ctx.send_json(200, {"orchestration": created, "orchestrations": ctx.service.orchestrations.list_orchestrations()})


def _post_orchestration_update(ctx: RequestContext) -> None:
    updated = ctx.service.orchestrations.update_orchestration(ctx.params["oid"], ctx.body)
    ctx.send_json(200, {"orchestration": updated, "orchestrations": ctx.service.orchestrations.list_orchestrations()})


def _post_orchestration_clone(ctx: RequestContext) -> None:
    cloned = ctx.service.orchestrations.clone_orchestration(
        ctx.params["oid"],
        str(ctx.body.get("new_orch_id") or ""),
        ctx.body.get("new_name"),
    )
    ctx.send_json(200, {"orchestration": cloned, "orchestrations": ctx.service.orchestrations.list_orchestrations()})


def _post_orchestration_reset(ctx: RequestContext) -> None:
    reset = ctx.service.orchestrations.reset_builtin(ctx.params["oid"])
    ctx.send_json(200, {"orchestration": reset, "orchestrations": ctx.service.orchestrations.list_orchestrations()})


def _post_orchestration_delete(ctx: RequestContext) -> None:
    res = ctx.service.orchestrations.delete_orchestration(ctx.params["oid"])
    ctx.send_json(200, {**res, "orchestrations": ctx.service.orchestrations.list_orchestrations()})


def _post_orchestration_run(ctx: RequestContext) -> None:
    oid = ctx.params["oid"]
    body = ctx.body
    in_url = str(body.get("url") or "").strip() or None
    src_id = str(body.get("source_id") or "").strip() or None
    base_ov = _demo_base_override(
        ctx.default_mock_base_url,
        explicit=body.get("base_url_override"),
        url=in_url,
        source_id=src_id,
    )
    tpl_inputs = body.get("inputs") if isinstance(body.get("inputs"), dict) else {}
    kwargs = {
        "url": in_url,
        "source_id": src_id,
        "batch_id": body.get("batch_id"),
        "goal_text": str(body.get("goal_text") or ""),
        "field_name": body.get("field_name"),
        "raw_path": body.get("raw_path"),
        "inputs": tpl_inputs,
        "use_llm": bool(body.get("use_llm", True)),
        "activate": bool(body.get("activate", True)),
        "base_url_override": base_ov,
        "proxy_node_id": body.get("proxy_node_id"),
    }
    if bool(body.get("async", False)):
        sess = ctx.service.workbench.create_session(
            title=f"编排运行 · {oid}",
            target={"source_id": src_id or "", "url": in_url or ""},
            kind="orchestration",
            status="running",
        )
        sid = sess["session_id"]
        orch_obj = ctx.service.orchestrations.get_orchestration(oid)
        ctx.service.workbench.lock_session_orchestration(
            sid,
            orchestration_id=oid,
            orchestration_name=(orch_obj or {}).get("name") or oid,
        )
        _start_bg(lambda: ctx.orchestrator.run_orchestration(oid, session_id=sid, **kwargs), f"orch-{sid}")
        ctx.send_json(202, {"session_id": sid, "status": "running", "orch_id": oid})
        return
    ctx.send_json(200, ctx.orchestrator.run_orchestration(oid, **kwargs))


def _post_custom_agents(ctx: RequestContext) -> None:
    body = ctx.body
    created = ctx.service.custom_agents.create_agent(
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
    ctx.send_json(200, {"agent": created, "agents": ctx.service.custom_agents.list_agents()})


def _post_custom_agent_update(ctx: RequestContext) -> None:
    updated = ctx.service.custom_agents.update_agent(ctx.params["rid"], ctx.body)
    ctx.send_json(200, {"agent": updated, "agents": ctx.service.custom_agents.list_agents()})


def _post_custom_agent_delete(ctx: RequestContext) -> None:
    res = ctx.service.custom_agents.delete_agent(ctx.params["rid"])
    ctx.send_json(200, {**res, "agents": ctx.service.custom_agents.list_agents()})


def _post_target_normalize(ctx: RequestContext) -> None:
    body = ctx.body
    res = normalize_target(
        url=str(body.get("url") or ""),
        goal_text=str(body.get("goal_text") or ""),
        structured_sample=body.get("structured_sample"),
        domain=body.get("domain"),
        source_id=body.get("source_id"),
        constraints=body.get("constraints"),
        domains_dir=ctx.service.root / "config" / "domains",
    )
    ctx.send_json(200, res)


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


def _post_agent_intake(ctx: RequestContext) -> None:
    body = ctx.body
    in_url = str(body.get("url") or "https://jobs.example.org/open").strip()
    base_override = _demo_base_override(ctx.default_mock_base_url, explicit=body.get("base_url_override"), url=in_url)
    async_mode = bool(body.get("async", False))
    probe_only = bool(body.get("probe_only", False))
    enable_js_reverse = bool(body.get("enable_js_reverse", True))
    proxy_node_id = str(body.get("proxy_node_id") or "").strip() or None
    sid_reuse = str(body.get("session_id") or "").strip() or None
    common = {
        "url": in_url,
        "goal_text": str(body.get("goal_text") or ""),
        "structured_sample": body.get("structured_sample"),
        "base_url_override": base_override,
        "constraints": body.get("constraints"),
        "flow_version": str(body.get("flow_version") or "v1"),
        "use_llm": bool(body.get("use_llm", False)),
        "activate": bool(body.get("activate", True)),
        "probe_only": probe_only,
        "enable_js_reverse": enable_js_reverse,
        "proxy_node_id": proxy_node_id,
    }
    if async_mode:
        sess, tgt = ctx.orchestrator.prepare_intake_session(
            url=in_url,
            goal_text=common["goal_text"],
            structured_sample=common["structured_sample"],
            constraints=common["constraints"],
            session_id=sid_reuse,
            probe_only=probe_only,
            source_id_override=str(body.get("source_id") or "").strip() or None,
        )
        _start_bg(
            lambda: ctx.orchestrator.run_intake_pipeline(existing_session=sess, existing_target=tgt, **common),
            f"intake-{sess['session_id']}",
        )
        ctx.send_json(202, {"session_id": sess["session_id"], "status": "running", "target": tgt})
        return
    res = ctx.orchestrator.run_intake_pipeline(
        session_id=sid_reuse,
        source_id_override=str(body.get("source_id") or "").strip() or None,
        **common,
    )
    ctx.send_json(200, res)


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


def _post_agent_revisions(ctx: RequestContext) -> None:
    body = ctx.body
    res = ctx.service.initiate_manual_revision(
        source_id=str(body["source_id"]),
        batch_id=str(body["batch_id"]),
        issue=str(body.get("issue") or "人工发起字段/口径修正"),
        initiated_by=str(body.get("initiated_by") or "human"),
    )
    ctx.send_json(200, res)


def _post_agent_repair(ctx: RequestContext) -> None:
    body = ctx.body
    res = ctx.orchestrator.run_repair_triage(
        source_id=str(body["source_id"]),
        batch_id=str(body["batch_id"]),
        issue=str(body.get("issue") or "人工发起批次异常 A/B/C/D 四分类归因与修复"),
        initiated_by=str(body.get("initiated_by") or "human"),
        session_id=body.get("session_id"),
        use_llm=bool(body.get("use_llm", False)),
        max_rounds=int(body.get("max_rounds", 2)),
    )
    ctx.send_json(200, res)


def _post_agent_curate_template(ctx: RequestContext) -> None:
    body = ctx.body
    res = ctx.orchestrator.run_template_curation(
        target_role=str(body["target_role"]),
        kind=str(body["kind"]),
        name=str(body["name"]),
        version=str(body["version"]),
        candidate_dir=str(body["candidate_dir"]),
        depends_on=body.get("depends_on"),
        use_llm=bool(body.get("use_llm", False)),
        session_id=body.get("session_id"),
    )
    ctx.send_json(200, res)


def _post_agent_decisions(ctx: RequestContext) -> None:
    body = ctx.body
    res = ctx.service.workbench.record_decision(
        str(body["session_id"]),
        role=str(body["role"]),
        decision=str(body["decision"]),
        basis=str(body["basis"]),
        ticket_id=body.get("ticket_id"),
        input_refs=body.get("input_refs"),
        artifact_refs=body.get("artifact_refs"),
    )
    ctx.send_json(200, res)


def _post_agent_dispatch(ctx: RequestContext) -> None:
    body = ctx.body
    res = ctx.service.workbench.dispatch_ticket(
        str(body["session_id"]),
        actor_role=str(body["actor_role"]),
        target_role=str(body["target_role"]),
        purpose=str(body["purpose"]),
        authorized_inputs=body.get("authorized_inputs"),
    )
    ctx.send_json(200, res)


def _post_source_pagination_config(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.update_source_pagination_config(ctx.params["source_id"], ctx.body))


def _post_source_run(ctx: RequestContext) -> None:
    source_id = ctx.params["source_id"]
    body = ctx.body
    run_cfg = dict(body.get("run_cfg") or {})
    if ctx.default_mock_base_url and source_id in ("demo_jobs", "demo_news") and "base_url_override" not in run_cfg:
        run_cfg["base_url_override"] = ctx.default_mock_base_url
        run_cfg.setdefault("reset_mock_server", True)
    res = ctx.service.run_source(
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
            pd_sess = ctx.orchestrator.run_pagination_decide(
                source_id=source_id,
                actual_decision=res["pagination_decision"],
                batch_run_id=res.get("run_id"),
            )
            res["pagination_session_id"] = pd_sess["session_id"]
        except Exception:
            logger.warning("Failed recording pagination decision session for source_id=%s", source_id, exc_info=True)
    ctx.send_json(200, res)


def _post_source_switch(ctx: RequestContext) -> None:
    res = ctx.service.switch_version(
        ctx.params["source_id"],
        str(ctx.body["version"]),
        note=str(ctx.body.get("note") or ""),
    )
    ctx.send_json(200, res)


def _post_source_replay(ctx: RequestContext) -> None:
    res = ctx.service.replay_batch(
        ctx.params["source_id"],
        str(ctx.body["source_run_id"]),
        version=ctx.body.get("version"),
        clean_overrides=ctx.body.get("clean_overrides"),
    )
    ctx.send_json(200, res)


def _post_nodes(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.update_node(str(ctx.body["node_id"]), ctx.body))


def _post_nodes_import(ctx: RequestContext) -> None:
    res = ctx.service.import_singbox_urls(
        str(ctx.body.get("uris") or ctx.body.get("url") or ""),
        role=str(ctx.body.get("role") or "relay"),
        enabled=bool(ctx.body.get("enabled", True)),
    )
    ctx.send_json(200, res)


def _post_nodes_chain(ctx: RequestContext) -> None:
    res = ctx.service.create_chain_node(
        relay_node_id=str(ctx.body["relay_node_id"]),
        exit_node_id=str(ctx.body["exit_node_id"]),
        name=str(ctx.body.get("name") or ""),
        enabled=bool(ctx.body.get("enabled", True)),
    )
    ctx.send_json(200, res)


def _post_nodes_delete(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.delete_node(str(ctx.body["node_id"])))


def _post_nodes_reload(ctx: RequestContext) -> None:
    ctx.send_json(200, {"singbox": ctx.service.singbox.reload(ctx.service.list_nodes())})


def _post_schedule_toggle(ctx: RequestContext) -> None:
    enabled = bool(ctx.body.get("enabled", True))
    ctx.send_json(200, ctx.service.toggle_schedule(ctx.params["sch_id"], enabled))


def _post_schedules(ctx: RequestContext) -> None:
    res = ctx.service.add_schedule(
        str(ctx.body["source_id"]),
        str(ctx.body.get("cron") or "0 9 * * *"),
        str(ctx.body.get("name") or ""),
    )
    ctx.send_json(200, res)


# ---------------- DELETE Handlers ----------------
def _delete_schedule(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.delete_schedule(ctx.params["sch_id"]))


def _delete_orchestration(ctx: RequestContext) -> None:
    res = ctx.service.orchestrations.delete_orchestration(ctx.params["oid"])
    ctx.send_json(200, {**res, "orchestrations": ctx.service.orchestrations.list_orchestrations()})


def _delete_custom_agent(ctx: RequestContext) -> None:
    res = ctx.service.custom_agents.delete_agent(ctx.params["rid"])
    ctx.send_json(200, {**res, "agents": ctx.service.custom_agents.list_agents()})


def _delete_session(ctx: RequestContext) -> None:
    sid = ctx.params["sid"]
    res = ctx.service.workbench.delete_session(sid)
    ctx.service.store.delete_session_record(sid)
    ctx.send_json(200, res)


# ---------------- Declarative Route Tables ----------------
GET_ROUTES: list[tuple[re.Pattern[str], RouteHandler]] = [
    (re.compile(r"^/api/health$"), _get_health),
    (re.compile(r"^/api/db/status$"), _get_db_status),
    (re.compile(r"^/api/state$"), _get_state),
    (re.compile(r"^/api/schedules$"), _get_schedules),
    (re.compile(r"^/api/nodes$"), _get_nodes),
    (re.compile(r"^/api/agent/config$"), _get_agent_config),
    (re.compile(r"^/api/agent/prompts$"), _get_agent_prompts),
    (re.compile(r"^/api/agent/orchestrations$"), _get_orchestrations),
    (re.compile(r"^/api/agent/orchestrations/(?P<oid>[^/]+)/?$"), _get_orchestration_detail),
    (re.compile(r"^/api/agent/custom$"), _get_custom_agents),
    (re.compile(r"^/api/agent/custom/(?P<rid>[^/]+)/?$"), _get_custom_agent_detail),
    (re.compile(r"^/api/agent/templates$"), _get_templates),
    (re.compile(r"^/api/agent/sessions$"), _get_sessions),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/stream$"), _get_session_stream),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/?$"), _get_session_detail),
    (re.compile(r"^/api/batches$"), _get_batches),
    (re.compile(r"^/api/batches/(?P<run_id>[^/]+)/records$"), _get_batch_records),
    (re.compile(r"^/api/batches/(?P<run_id>[^/]+)/provenance$"), _get_batch_provenance),
    (re.compile(r"^/api/batches/(?P<run_id>[^/]+)/?$"), _get_batch_detail),
    (re.compile(r"^/api/aggregate/(?P<domain>[^/]+)/?$"), _get_aggregate),
    (re.compile(r"^/api/sources/(?P<source_id>[^/]+)/pagination-preview$"), _get_source_pagination_preview),
    (re.compile(r"^/api/sources/(?P<source_id>[^/]+)/export$"), _get_source_export),
]

POST_ROUTES: list[tuple[re.Pattern[str], RouteHandler]] = [
    (re.compile(r"^/api/db/test$"), _post_db_test),
    (re.compile(r"^/api/db/config$"), _post_db_config),
    (re.compile(r"^/api/db/sync$"), _post_db_sync),
    (re.compile(r"^/api/agent/config$"), _post_agent_config),
    (re.compile(r"^/api/agent/prompts$"), _post_agent_prompts),
    (re.compile(r"^/api/agent/orchestrations$"), _post_orchestrations),
    (re.compile(r"^/api/agent/orchestrations/(?P<oid>[^/]+)/update$"), _post_orchestration_update),
    (re.compile(r"^/api/agent/orchestrations/(?P<oid>[^/]+)/clone$"), _post_orchestration_clone),
    (re.compile(r"^/api/agent/orchestrations/(?P<oid>[^/]+)/reset$"), _post_orchestration_reset),
    (re.compile(r"^/api/agent/orchestrations/(?P<oid>[^/]+)/delete$"), _post_orchestration_delete),
    (re.compile(r"^/api/agent/orchestrations/(?P<oid>[^/]+)/run$"), _post_orchestration_run),
    (re.compile(r"^/api/agent/custom$"), _post_custom_agents),
    (re.compile(r"^/api/agent/custom/(?P<rid>[^/]+)/update$"), _post_custom_agent_update),
    (re.compile(r"^/api/agent/custom/(?P<rid>[^/]+)/delete$"), _post_custom_agent_delete),
    (re.compile(r"^/api/agent/target/normalize$"), _post_target_normalize),
    (re.compile(r"^/api/agent/sessions$"), _post_sessions),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/delete$"), _post_session_delete),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/cancel$"), _post_session_cancel),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/message$"), _post_session_message),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/approve-candidate$"), _post_session_approve_candidate),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/reprobe$"), _post_session_reprobe),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/curate-from-session$"), _post_session_curate),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/attach-local-browser$"), _post_session_attach_local_browser),
    (re.compile(r"^/api/agent/intake$"), _post_agent_intake),
    (re.compile(r"^/api/agent/revisions$"), _post_agent_revisions),
    (re.compile(r"^/api/agent/repair$"), _post_agent_repair),
    (re.compile(r"^/api/agent/curate-template$"), _post_agent_curate_template),
    (re.compile(r"^/api/agent/decisions$"), _post_agent_decisions),
    (re.compile(r"^/api/agent/dispatch$"), _post_agent_dispatch),
    (re.compile(r"^/api/sources/(?P<source_id>[^/]+)/pagination-config$"), _post_source_pagination_config),
    (re.compile(r"^/api/sources/(?P<source_id>[^/]+)/run$"), _post_source_run),
    (re.compile(r"^/api/sources/(?P<source_id>[^/]+)/switch$"), _post_source_switch),
    (re.compile(r"^/api/sources/(?P<source_id>[^/]+)/replay$"), _post_source_replay),
    (re.compile(r"^/api/nodes$"), _post_nodes),
    (re.compile(r"^/api/nodes/import$"), _post_nodes_import),
    (re.compile(r"^/api/nodes/chain$"), _post_nodes_chain),
    (re.compile(r"^/api/nodes/delete$"), _post_nodes_delete),
    (re.compile(r"^/api/nodes/reload$"), _post_nodes_reload),
    (re.compile(r"^/api/schedules/(?P<sch_id>[^/]+)/toggle$"), _post_schedule_toggle),
    (re.compile(r"^/api/schedules$"), _post_schedules),
]

DELETE_ROUTES: list[tuple[re.Pattern[str], RouteHandler]] = [
    (re.compile(r"^/api/schedules/(?P<sch_id>[^/]+)/?$"), _delete_schedule),
    (re.compile(r"^/api/agent/orchestrations/(?P<oid>[^/]+)/?$"), _delete_orchestration),
    (re.compile(r"^/api/agent/custom/(?P<rid>[^/]+)/?$"), _delete_custom_agent),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/?$"), _delete_session),
]

_TABLES = {
    "GET": GET_ROUTES,
    "POST": POST_ROUTES,
    "DELETE": DELETE_ROUTES,
}


def dispatch_route(method: str, ctx: RequestContext) -> bool:
    for pattern, handler in _TABLES.get(method, ()):
        match = pattern.match(ctx.path)
        if match:
            ctx.params = {k: unquote(v) for k, v in match.groupdict().items()}
            handler(ctx)
            return True
    return False
