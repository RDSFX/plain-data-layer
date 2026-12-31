"""REST handlers for agent config, prompts, orchestrations, custom agents, templates, and workflows."""

from __future__ import annotations

import logging

from ..agents.config import AGENT_ROLES, SPECIALIST_ROLES
from ..agents.target import normalize_target
from .routes_common import RequestContext, _demo_base_override, _qs_first, _start_bg

logger = logging.getLogger(__name__)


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


def _delete_orchestration(ctx: RequestContext) -> None:
    res = ctx.service.orchestrations.delete_orchestration(ctx.params["oid"])
    ctx.send_json(200, {**res, "orchestrations": ctx.service.orchestrations.list_orchestrations()})


def _delete_custom_agent(ctx: RequestContext) -> None:
    res = ctx.service.custom_agents.delete_agent(ctx.params["rid"])
    ctx.send_json(200, {**res, "agents": ctx.service.custom_agents.list_agents()})
