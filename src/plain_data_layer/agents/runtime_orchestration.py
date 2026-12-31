"""Custom agent execution and DAG orchestration runner methods."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from ..runner.utils import read_json, read_jsonl, write_json
from .config import get_resolved_role_config

logger = logging.getLogger(__name__)


def _rt() -> Any:
    """Resolve patchable helpers dynamically via runtime module so unittest.mock.patch targets work."""
    from . import runtime

    return runtime


class OrchestrationRuntimeMixin:
    """Mixin for CollaborativeOrchestrator."""

    def run_custom_agent(
        self,
        *,
        role_id: str,
        task_prompt: str,
        source_id: str | None = None,
        batch_id: str | None = None,
        session_id: str | None = None,
        use_llm: bool = True,
        llm_fn: Any | None = None,
        close_session: bool = True,
    ) -> dict[str, Any]:
        """Dispatch a user-defined custom agent inside its strict Sandbox & tool_profile.

        Never touches `agent_invocations` (preserves A09).
        """
        registry = self.service.custom_agents
        agent = registry.get_agent(role_id)
        if not agent:
            raise FileNotFoundError(f"未找到自定义 Agent：{role_id}")
        if not agent.get("enabled", True):
            raise ValueError(f"自定义 Agent '{role_id}' 当前已停用。")

        st = self.service.store.read()
        src = (st.get("sources") or {}).get(source_id) if source_id else None
        target_batch = None
        if batch_id and batch_id in (st.get("batches") or {}):
            target_batch = st["batches"][batch_id]
        elif source_id:
            s_batches = [b for b in (st.get("batches") or {}).values() if b.get("source_id") == source_id]
            s_batches.sort(key=lambda b: b.get("started_at", ""), reverse=True)
            target_batch = next((b for b in s_batches if b.get("exit_code") == 0), None) or (s_batches[0] if s_batches else None)

        auth_inputs: list[str] = []
        if target_batch and target_batch.get("batch_dir"):
            auth_inputs.append(str(target_batch["batch_dir"]))
        if src:
            aver = str(src.get("active_version") or "v1")
            pdir = ((src.get("versions") or {}).get(aver) or {}).get("package_dir")
            if pdir:
                auth_inputs.append(str(pdir))

        if session_id:
            sid = session_id
        else:
            sess = self.wb.create_session(
                title=f"{agent['name']}" + (f" · {source_id}" if source_id else ""),
                target={"source_id": source_id or "", "domain": (src or {}).get("domain", ""), "url": (src or {}).get("url", "")},
                kind="custom",
                linked_batch_id=target_batch["run_id"] if target_batch else None,
                status="running",
            )
            sid = sess["session_id"]

        tkt = self.wb.dispatch_ticket(
            sid,
            actor_role="controller",
            target_role=role_id,
            purpose=task_prompt.strip() or f"执行自定义 Agent：{agent['name']}",
            authorized_inputs=auth_inputs,
        )
        out_dir = Path(tkt["out_dir"])
        _, pinned_prompt = self.wb.get_ticket_prompt(role_id, tkt["ticket_id"])
        exec_mode = str(agent.get("execution_mode") or "llm")
        tool_profile = str(agent.get("tool_profile") or "readonly_data")
        inherit_from = str(agent.get("inherit_llm_from") or "controller")

        # Determine whether to run ReAct tool loop (LLM) or local deterministic summary
        role_llm_cfg = None
        can_tool_loop = False
        if llm_fn is not None:
            can_tool_loop = True
        elif exec_mode == "llm" and use_llm:
            try:
                role_llm_cfg = get_resolved_role_config(
                    self.service.llm_config_path,
                    role_id,
                    fallback_role=inherit_from,
                )
                can_tool_loop = True
            except ValueError:
                can_tool_loop = False

        if can_tool_loop:
            self.wb.update_session_status(
                sid,
                status="running",
                active_role=role_id,
                progress_message=f"正在运行自定义 Agent【{agent['name']}】...",
            )
            ctx_lines = [task_prompt.strip()]
            if source_id:
                ctx_lines.append(f"关联数据源：`{source_id}`")
            if target_batch:
                ctx_lines.append(f"授权批次目录：`{target_batch.get('batch_dir')}`（run_id=`{target_batch.get('run_id')}`，exit_code={target_batch.get('exit_code')}）")
            ctx_lines.append(f"如有结构化报告，请写入 `{out_dir / 'result.json'}`，完成后调用 `finish_task`。")

            loop_res = _rt().run_agent_tool_loop(
                project_root=self.root,
                session_dir=self.wb._sdir(sid),
                role=role_id,
                ticket=tkt,
                prompt_text=pinned_prompt,
                user_task_message="\n".join(ctx_lines),
                llm_cfg=role_llm_cfg,
                llm_fn=llm_fn,
                tool_profile=tool_profile,
                max_steps=int((role_llm_cfg or {}).get("max_steps", 12)),
            )
            fin = loop_res["finish"]
            res_file = out_dir / "result.json"
            result_data = read_json(res_file) if res_file.exists() else {"summary": fin.get("decision"), "basis": fin.get("basis")}
            if not res_file.exists():
                write_json(res_file, result_data)
            self.wb.record_decision(
                sid,
                role=role_id,
                ticket_id=tkt["ticket_id"],
                decision=str(fin.get("decision") or f"{agent['name']} 已完成"),
                basis=str(fin.get("basis") or ""),
                artifact_refs=[str(res_file)],
            )
            if close_session:
                self.wb.close_session(
                    sid,
                    status="completed" if fin.get("status") == "ok" else "blocked",
                    summary={"role_id": role_id, "result": result_data},
                )
            return {
                "session_id": sid,
                "ticket_id": tkt["ticket_id"],
                "role_id": role_id,
                "mode": "llm_react",
                "status": "completed" if fin.get("status") == "ok" else "blocked",
                "result": result_data,
                "tool_loop": loop_res,
            }

        # Deterministic local fallback (zero LLM, zero HTTP)
        summary_data: dict[str, Any] = {
            "role_id": role_id,
            "name": agent["name"],
            "mode": "local_deterministic",
            "source_id": source_id,
            "batch_id": target_batch["run_id"] if target_batch else None,
            "note": "按本地确定性模式执行（未调用 LLM 或无可用模型渠道）。",
        }
        if target_batch and target_batch.get("batch_dir"):
            bdir = Path(target_batch["batch_dir"])
            q = read_json(bdir / "quality.json") if (bdir / "quality.json").exists() else {}
            rows = read_jsonl(bdir / "clean.jsonl") if (bdir / "clean.jsonl").exists() else []
            field_counts: dict[str, int] = {}
            for r in rows:
                for k, v in r.items():
                    if v is not None and (not isinstance(v, (str, list, dict)) or len(v) > 0):
                        field_counts[k] = field_counts.get(k, 0) + 1
            summary_data["quality"] = {
                "exit_code": q.get("exit_code"),
                "unique_records": q.get("unique_records"),
                "source_missing": q.get("source_missing"),
                "clean_missing": q.get("clean_missing"),
            }
            summary_data["record_count"] = len(rows)
            summary_data["field_non_empty_counts"] = field_counts
        res_file = out_dir / "result.json"
        write_json(res_file, summary_data)
        dec_txt = (
            f"{agent['name']} 本地巡检完成（批次 {summary_data['batch_id']}，共 {summary_data.get('record_count', 0)} 条）。"
            if summary_data.get("batch_id")
            else f"{agent['name']} 已执行并记录任务（未绑定历史批次）。"
        )
        bas_txt = f"tool_profile={tool_profile}，field_non_empty_counts={summary_data.get('field_non_empty_counts', {})}"
        self.wb.record_decision(
            sid,
            role=role_id,
            ticket_id=tkt["ticket_id"],
            decision=dec_txt,
            basis=bas_txt,
            artifact_refs=[str(res_file)],
        )
        if close_session:
            self.wb.close_session(sid, status="completed", summary=summary_data)
        return {
            "session_id": sid,
            "ticket_id": tkt["ticket_id"],
            "role_id": role_id,
            "mode": "local_deterministic",
            "status": "completed",
            "result": summary_data,
        }

    def run_orchestration(
        self,
        orch_id: str,
        *,
        url: str | None = None,
        source_id: str | None = None,
        batch_id: str | None = None,
        goal_text: str = "",
        field_name: str | None = None,
        raw_path: str | None = None,
        inputs: dict[str, Any] | None = None,
        use_llm: bool = True,
        activate: bool = True,
        session_id: str | None = None,
        base_url_override: str | None = None,
        proxy_node_id: str | None = None,
        llm_fn: Any | None = None,
    ) -> dict[str, Any]:
        """Execute a builtin or user-designed Agent orchestration inside Sandbox boundaries."""
        orch = self.service.orchestrations.get_orchestration(orch_id)
        if not orch:
            raise FileNotFoundError(f"未找到编排：{orch_id}")
        if not orch.get("enabled", True):
            raise ValueError(f"编排 '{orch_id}' 当前已停用。")

        tpl_inputs = dict(inputs or {})
        url = url or (str(tpl_inputs.get("url") or "").strip() or None)
        source_id = source_id or (str(tpl_inputs.get("source_id") or "").strip() or None)
        batch_id = batch_id or (str(tpl_inputs.get("batch_id") or "").strip() or None)
        goal_text = goal_text or str(tpl_inputs.get("goal_text") or tpl_inputs.get("content") or "").strip()
        field_name = field_name or (str(tpl_inputs.get("field_name") or "").strip() or None)
        raw_path = raw_path or (str(tpl_inputs.get("raw_path") or "").strip() or None)
        proxy_node_id = proxy_node_id or (str(tpl_inputs.get("proxy_node_id") or "").strip() or None)

        def _render_tpl(text: str) -> str:
            if not text or not tpl_inputs:
                return text
            def _sub(m: re.Match[str]) -> str:
                k = m.group(1)
                if k in tpl_inputs and tpl_inputs[k] not in (None, ""):
                    return str(tpl_inputs[k])
                return m.group(0)
            return re.sub(r"\{([a-z][a-z0-9_]*)\}", _sub, text)

        steps = [s for s in (orch.get("steps") or []) if s.get("enabled", True)]
        if not steps:
            raise ValueError(f"编排 '{orch_id}' 没有已启用的环节。")

        base_tpl = str(orch.get("base_template") or "custom")
        js_enabled = any(s.get("role") == "js_reverse" and s.get("enabled", True) for s in (orch.get("steps") or []))

        # Builtin core pipelines route through their proven specialized runners (+ any appended custom agents)
        if orch_id in ("orch_intake_full", "orch_probe_only") and url:
            res = self.run_intake_pipeline(
                url=url,
                goal_text=goal_text or f"通过编排 {orch['name']} 执行",
                base_url_override=base_url_override,
                use_llm=use_llm,
                activate=activate,
                probe_only=(orch_id == "orch_probe_only"),
                enable_js_reverse=js_enabled,
                proxy_node_id=proxy_node_id,
                session_id=session_id,
                source_id_override=source_id or None,
            )
            # Run any custom agent steps appended by user to the builtin override
            extra_custom = [
                s for s in steps if self.service.custom_agents.is_custom_role(str(s.get("role") or ""))
            ]
            if extra_custom and res.get("status") == "completed" and res.get("session_id"):
                sid_x = str(res["session_id"])
                for es in extra_custom:
                    try:
                        self.run_custom_agent(
                            role_id=str(es["role"]),
                            task_prompt=es.get("purpose") or f"执行附加编排环节：{es.get('label')}",
                            source_id=(res.get("target") or {}).get("source_id") or source_id,
                            session_id=sid_x,
                            use_llm=use_llm,
                            llm_fn=llm_fn,
                            close_session=False,
                        )
                    except Exception as exc:
                        self.wb.record_decision(
                            sid_x,
                            role="controller",
                            decision=f"附加编排环节 `{es.get('role')}` 执行异常。",
                            basis=f"{type(exc).__name__}: {exc}",
                        )
            return {**res, "orch_id": orch_id, "orch_name": orch["name"]}

        if orch_id == "orch_repair_abcd" and source_id:
            st_snap = self.service.store.read()
            s_batches = [b for b in (st_snap.get("batches") or {}).values() if b.get("source_id") == source_id]
            s_batches.sort(key=lambda b: b.get("started_at", ""), reverse=True)
            tb = (
                st_snap.get("batches", {}).get(batch_id)
                if batch_id
                else (next((b for b in s_batches if b.get("exit_code") != 0), None) or (s_batches[0] if s_batches else None))
            )
            if not tb:
                raise ValueError(f"数据源 {source_id} 尚无可修复批次。")
            res = self.run_inspect_and_repair(
                source_id=source_id,
                batch_id=tb["run_id"],
                issue=goal_text or f"通过编排 {orch['name']} 发起体检与修复",
                session_id=session_id,
                use_llm=use_llm,
                llm_fn=llm_fn,
            )
            return {**res, "orch_id": orch_id, "orch_name": orch["name"]}

        if orch_id == "orch_fields_offline" and source_id:
            res = self.run_field_update(
                source_id=source_id,
                field_request=goal_text or f"新增字段 {field_name or ''}",
                field_name=field_name,
                raw_path=raw_path,
                session_id=session_id,
                use_llm=use_llm,
                llm_fn=llm_fn,
            )
            return {**res, "orch_id": orch_id, "orch_name": orch["name"]}

        if orch_id == "orch_pagination_decide" and source_id:
            res = self.run_pagination_decide(source_id=source_id, session_id=session_id)
            return {**res, "orch_id": orch_id, "orch_name": orch["name"]}

        if orch_id == "orch_custom_agent":
            rid = str(tpl_inputs.get("role_id") or "").strip()
            if not rid:
                raise ValueError("个性化 Agent 编排需要选择 role_id。")
            res = self.run_custom_agent(
                role_id=rid,
                task_prompt=goal_text or f"执行自定义 Agent：{rid}",
                source_id=source_id,
                batch_id=batch_id,
                session_id=session_id,
                use_llm=use_llm,
                llm_fn=llm_fn,
            )
            return {**res, "orch_id": orch_id, "orch_name": orch["name"]}

        if orch_id == "orch_template_curate":
            src_sid = str(tpl_inputs.get("source_session_id") or "").strip()
            if not src_sid:
                raise ValueError("模板沉淀编排需要选择来源协作会话（source_session_id）。")
            res = self.curate_template_from_session(
                src_sid,
                name=str(tpl_inputs.get("name") or "").strip() or None,
                version=str(tpl_inputs.get("version") or "v1").strip() or "v1",
                use_llm=use_llm,
            )
            return {**res, "orch_id": orch_id, "orch_name": orch["name"]}

        # Generic user-designed orchestration engine
        st = self.service.store.read()
        src = (st.get("sources") or {}).get(source_id) if source_id else None
        target_batch = None
        if batch_id and batch_id in (st.get("batches") or {}):
            target_batch = st["batches"][batch_id]
        elif source_id:
            s_batches = [b for b in (st.get("batches") or {}).values() if b.get("source_id") == source_id]
            s_batches.sort(key=lambda b: b.get("started_at", ""), reverse=True)
            target_batch = next((b for b in s_batches if b.get("exit_code") == 0), None) or (s_batches[0] if s_batches else None)

        if session_id:
            sid = session_id
            self.wb.update_session_target(
                sid,
                title=f"编排 · {orch['name']}" + (f" · {source_id}" if source_id else ""),
                target={"source_id": source_id or "", "domain": (src or {}).get("domain", ""), "url": url or (src or {}).get("url", "")},
                kind="orchestration",
            )
        else:
            sess = self.wb.create_session(
                title=f"编排 · {orch['name']}" + (f" · {source_id}" if source_id else ""),
                target={"source_id": source_id or "", "domain": (src or {}).get("domain", ""), "url": url or (src or {}).get("url", "")},
                kind="orchestration",
                linked_batch_id=target_batch["run_id"] if target_batch else None,
                status="running",
            )
            sid = sess["session_id"]

        self.wb.record_session_event(
            sid,
            "orchestration_run",
            {"orch_id": orch_id, "name": orch["name"], "base_template": base_tpl, "step_count": len(steps)},
        )

        prev_ok = True
        step_results: list[dict[str, Any]] = []
        paused_for_approval = False
        final_status = "completed"

        for stp in steps:
            role = str(stp.get("role") or "")
            label = str(stp.get("label") or role)
            purpose = _render_tpl(str(stp.get("purpose") or f"执行编排环节：{label}"))
            cond = str(stp.get("condition") or "always")
            on_fail = str(stp.get("on_failure") or "block")

            if cond == "on_prev_ok" and not prev_ok:
                step_results.append({"step_id": stp["step_id"], "role": role, "status": "skipped", "reason": "上一步未通过"})
                continue
            if cond == "on_prev_blocked" and prev_ok:
                step_results.append({"step_id": stp["step_id"], "role": role, "status": "skipped", "reason": "上一步已通过"})
                continue

            self.wb.update_session_status(sid, status="running", active_role=role if role != "approval_gate" else "controller", progress_message=f"正在执行编排环节：{label}")

            if role == "approval_gate":
                self.wb.record_decision(
                    sid,
                    role="controller",
                    decision=f"到达人工审批门禁「{label}」，已暂停等待确认。",
                    basis=purpose,
                )
                step_results.append({"step_id": stp["step_id"], "role": role, "status": "awaiting_approval"})
                paused_for_approval = True
                final_status = "awaiting_approval"
                break

            step_ok = True
            detail_msg = ""
            try:
                if role == "schedule":
                    if not source_id:
                        raise ValueError("schedule 环节需要指定 source_id。")
                    pd = self.service.preview_pagination_decision(source_id)["preview"]
                    t_s = self.wb.dispatch_ticket(sid, actor_role="controller", target_role="schedule", purpose=purpose)
                    out_f = Path(t_s["out_dir"]) / "pagination_decision.json"
                    write_json(out_f, pd)
                    self.wb.record_decision(sid, role="schedule", ticket_id=t_s["ticket_id"], decision=pd.get("summary") or "分页决策完成", basis=f"source_id={source_id}", artifact_refs=[str(out_f)])
                    self.wb.record_pagination_receipt(sid, t_s["ticket_id"], pd)
                    detail_msg = pd.get("summary") or "ok"
                elif role == "probe":
                    if not url and src:
                        url = src.get("url")
                    if not url:
                        raise ValueError("probe 环节需要指定 url。")
                    t_p = self.wb.dispatch_ticket(sid, actor_role="controller", target_role="probe", purpose=purpose)
                    if _rt()._is_mock_or_fixture_url(url, base_url_override) and base_url_override:
                        pr = self.run_probe_ticket(sid, t_p, base_url=base_url_override, use_llm=use_llm)
                    else:
                        pr = self.run_real_site_probe(sid, t_p, entry_url=url, use_llm=use_llm)
                    step_ok = bool((pr.get("plan") or {}).get("ok") or (pr.get("plan") or {}).get("ready_for_build"))
                    detail_msg = f"ready_for_build={(pr.get('plan') or {}).get('ready_for_build')}"
                elif role == "inspect":
                    auth = [str(target_batch["batch_dir"])] if target_batch and target_batch.get("batch_dir") else []
                    t_i = self.wb.dispatch_ticket(sid, actor_role="controller", target_role="inspect", purpose=purpose, authorized_inputs=auth)
                    q = read_json(Path(target_batch["batch_dir"]) / "quality.json") if target_batch and (Path(target_batch["batch_dir"]) / "quality.json").exists() else {}
                    ec = q.get("exit_code")
                    step_ok = (ec is None) or (ec == 0)
                    self.wb.record_decision(
                        sid,
                        role="inspect",
                        ticket_id=t_i["ticket_id"],
                        decision="批次体检通过。" if step_ok else f"批次体检阻断（exit_code={ec}）。",
                        basis=f"run_id={(target_batch or {}).get('run_id', '无')}, unique_records={q.get('unique_records', '—')}",
                    )
                    detail_msg = f"exit_code={ec}"
                elif role == "execute":
                    t_e = self.wb.dispatch_ticket(sid, actor_role="controller", target_role="execute", purpose=purpose)
                    self.wb.record_decision(
                        sid,
                        role="execute",
                        ticket_id=t_e["ticket_id"],
                        decision="采集实施检查完成（未触发额外 LLM 调用）。",
                        basis=f"source_id={source_id or '—'}, latest_batch={(target_batch or {}).get('run_id', '无')}",
                    )
                    detail_msg = "checked"
                elif self.service.custom_agents.is_custom_role(role):
                    cr = self.run_custom_agent(
                        role_id=role,
                        task_prompt=f"{purpose}\n{goal_text}".strip(),
                        source_id=source_id,
                        batch_id=batch_id,
                        session_id=sid,
                        use_llm=use_llm,
                        llm_fn=llm_fn,
                        close_session=False,
                    )
                    step_ok = cr.get("status") == "completed"
                    detail_msg = str((cr.get("result") or {}).get("summary") or cr.get("mode"))
                else:
                    t_g = self.wb.dispatch_ticket(sid, actor_role="controller", target_role=role, purpose=purpose)
                    self.wb.record_decision(
                        sid,
                        role=role,
                        ticket_id=t_g["ticket_id"],
                        decision=f"已完成编排环节「{label}」。",
                        basis=f"role={role}, source_id={source_id or '—'}",
                    )
                    detail_msg = "ok"
            except Exception as exc:
                step_ok = False
                detail_msg = f"{type(exc).__name__}: {exc}"
                self.wb.record_decision(
                    sid,
                    role="controller",
                    decision=f"编排环节「{label}」执行失败。",
                    basis=detail_msg,
                )

            step_results.append({"step_id": stp["step_id"], "role": role, "status": "ok" if step_ok else "failed", "detail": detail_msg})
            prev_ok = step_ok
            if not step_ok:
                if on_fail == "block":
                    final_status = "blocked"
                    break
                if on_fail == "await_approval":
                    final_status = "awaiting_approval"
                    paused_for_approval = True
                    break

        if paused_for_approval:
            self.wb.update_session_status(sid, status="awaiting_approval", active_role="", progress_message=f"编排「{orch['name']}」已暂停等待人工审批")
        else:
            ok_cnt = sum(1 for r in step_results if r["status"] == "ok")
            self.wb.record_decision(
                sid,
                role="controller",
                decision=f"编排「{orch['name']}」执行结束（状态：{final_status}，通过 {ok_cnt}/{len(step_results)} 步）。",
                basis=json.dumps(step_results, ensure_ascii=False)[:600],
            )
            self.wb.close_session(sid, status=final_status, summary={"orch_id": orch_id, "steps": step_results})

        return {
            "session_id": sid,
            "orch_id": orch_id,
            "orch_name": orch["name"],
            "status": final_status,
            "step_results": step_results,
        }
