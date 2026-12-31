"""Intake pipeline, follow-up handling, overlap guard, and candidate approval methods."""

from __future__ import annotations

import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..runner.packager import build_package
from ..runner.utils import read_json, read_jsonl, write_json
from .blueprint import classify_probe_blueprint, compile_blueprint_artifacts
from .local_scheduler import decide_dispatch_strategy
from .target import normalize_target

logger = logging.getLogger(__name__)


def _rt() -> Any:
    """Resolve patchable helpers dynamically via runtime module so unittest.mock.patch targets work."""
    from . import runtime

    return runtime


class IntakeRuntimeMixin:
    """Mixin for CollaborativeOrchestrator."""

    def prepare_intake_session(
        self,
        *,
        url: str,
        goal_text: str = "",
        structured_sample: dict[str, Any] | None = None,
        constraints: dict[str, Any] | None = None,
        expected_jsonl_path: str | Path | None = None,
        session_id: str | None = None,
        probe_only: bool = False,
        source_id_override: str | None = None,
        user_message: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        norm = normalize_target(
            url=url,
            goal_text=goal_text,
            structured_sample=structured_sample,
            source_id=source_id_override or None,
            constraints=constraints,
            domains_dir=self.root / "config" / "domains",
        )
        target = norm["target"]
        if expected_jsonl_path:
            target["sample_ref"] = "fixtures/expected.jsonl"

        kind = "probe" if probe_only else "intake"
        title_prefix = "单独探测" if probe_only else "新源接入"
        if session_id:
            session = self.wb.update_session_target(
                session_id,
                title=f"{title_prefix} · {target['source_id']}",
                target=target,
                raw_input=norm["raw_input"],
                kind=kind,
            )
        else:
            session = self.wb.create_session(
                title=f"{title_prefix} · {target['source_id']}",
                target=target,
                raw_input=norm["raw_input"],
                kind=kind,
            )
        msg_text = user_message or (
            f"请{'单独探测' if probe_only else '接入'}数据源 `{target['source_id']}`\n"
            f"- 入口 URL：{url}\n"
            + (f"- 数据目标：{goal_text}" if goal_text else "")
        )
        self.wb.record_user_message(
            session["session_id"],
            msg_text,
            task_kind="probe" if probe_only else "onboard",
            meta={"url": url, "source_id": target["source_id"], "probe_only": probe_only},
        )
        self.wb.update_session_status(
            session["session_id"],
            status="running",
            active_role="controller",
            progress_message="主控已解析目标，准备派发站点探测",
        )
        dom = str(target.get("domain") or "general")
        self.wb.record_decision(
            session["session_id"],
            role="controller",
            decision=f"已敲定数据大类 `{dom}`，直接按实时接口样本结构探测与建包（不做跨源字段嗅探或沉淀）。",
            basis=f"目标：{goal_text or target.get('grain') or url}",
        )
        return session, target

    def _continue_from_verified_plan(
        self,
        *,
        sid: str,
        target: dict[str, Any],
        plan: dict[str, Any],
        probe_out_dir: Path,
        use_mock: bool,
        base_url_override: str | None = None,
        cdp_url_override: str | None = None,
        proxy_url: str | None = None,
        constraints: dict[str, Any] | None = None,
        expected_jsonl_path: str | Path | None = None,
        fixtures_dir: str | Path | None = None,
        flow_version: str = "v1",
        use_llm: bool = False,
        activate: bool = True,
    ) -> dict[str, Any]:
        """Execute stages 2..6 (blueprint fast-path OR specialist build/clean -> local schedule -> dual-entry verify)."""
        dom = str(target.get("domain") or "recruitment")
        if dom != "recruitment" and isinstance(plan.get("inferred_fields"), dict) and plan["inferred_fields"]:
            target = dict(target)
            merged_fields = dict(target.get("fields") or {})
            for fk, ft in plan["inferred_fields"].items():
                if fk == "item_id" and "news_id" in merged_fields:
                    continue
                merged_fields.setdefault(fk, ft)
            target["fields"] = merged_fields
            mm = dict(target.get("max_missing") or {})
            pk_list = [str(k) for k in (target.get("key") or [])]
            pk_field = next((k for k in pk_list if k != "source_id"), "item_id")
            for fk in target["fields"]:
                if fk == pk_field:
                    mm[fk] = 0.0
                elif fk == "title":
                    mm[fk] = max(float(mm.get(fk, 0.05)), 0.05)
                else:
                    mm[fk] = max(float(mm.get(fk, 0.5)), 0.5)
            target["max_missing"] = mm
        bp = classify_probe_blueprint(plan)
        nodes = self.service.list_nodes()

        if bp["supported"]:
            # Fast path: ZERO LLM calls for build / schedule / clean when probe hit a standard blueprint!
            compiled = compile_blueprint_artifacts(
                target,
                plan,
                constraints=constraints,
                flow_version=flow_version,
                nodes=nodes,
            )
            site_cfg = compiled["site_cfg"]
            dispatch_cfg = compiled["dispatch_cfg"]
            mapping_cfg = compiled["mapping_cfg"]
            keywords_cfg = compiled["keywords_cfg"]
            template_versions = compiled["template_versions"]
            tpl_build = template_versions["build"]

            self.wb.update_session_status(sid, status="running", active_role="build", progress_message=f"命中标准蓝图 {bp['blueprint_id']}，正在走零 LLM 快车道编译产物")
            t_build = self.wb.dispatch_ticket(
                sid,
                actor_role="controller",
                target_role="build",
                purpose=f"标准蓝图快车道（{bp['blueprint_id']}）确定性生成采集配置与任务生成器",
                authorized_inputs=[str(probe_out_dir / "plan.json")],
            )
            build_out = Path(t_build["out_dir"])
            write_json(build_out / "site.json", site_cfg)
            self.wb.record_decision(
                sid,
                role="build",
                ticket_id=t_build["ticket_id"],
                decision=f"蓝图快车道已生成基于 {tpl_build} 的采集配置（fast_path=true，零 LLM）。",
                basis=bp["reason"],
                artifact_refs=[str(build_out / "site.json")],
            )

            t_sched = self.wb.dispatch_ticket(
                sid,
                actor_role="controller",
                target_role="schedule",
                purpose="本地确定性规则引擎生成串并分发策略",
                authorized_inputs=[str(build_out / "site.json")],
            )
            sched_out = Path(t_sched["out_dir"])
            write_json(sched_out / "dispatch.json", dispatch_cfg)
            self.wb.record_decision(
                sid,
                role="schedule",
                ticket_id=t_sched["ticket_id"],
                decision=f"本地规则选定 {dispatch_cfg['list_mode']}（list={dispatch_cfg['list_parallelism']}, details={dispatch_cfg['details_parallelism']}）。",
                basis=dispatch_cfg["reason"],
                artifact_refs=[str(sched_out / "dispatch.json")],
            )
            self.wb.record_pagination_receipt(
                sid,
                t_sched["ticket_id"],
                dispatch_cfg.get("pagination_decision")
                or {
                    "agent_id": "scheduler_agent",
                    "task_id": "pagination_decide",
                    "source_id": target.get("source_id", ""),
                    "status": "ok",
                    "summary": f"本轮选定 {dispatch_cfg['list_mode']}（list={dispatch_cfg['list_parallelism']}, details={dispatch_cfg['details_parallelism']}）。",
                    "decisions": [{"channel": "default", "mode": "serial", "reason": "serial_only", "window_size": 1}],
                },
            )

            t_clean = self.wb.dispatch_ticket(
                sid,
                actor_role="controller",
                target_role="clean",
                purpose="确定性生成字段映射与关键词规则",
                authorized_inputs=[str(probe_out_dir / "plan.json")],
            )
            clean_out = Path(t_clean["out_dir"])
            write_json(clean_out / "mapping.json", mapping_cfg)
            write_json(clean_out / "keywords.json", keywords_cfg)
            self.wb.record_decision(
                sid,
                role="clean",
                ticket_id=t_clean["ticket_id"],
                decision="蓝图快车道已生成可离线重放的字段映射与词表规则（fast_path=true）。",
                basis="按探测映射线索生成规则，保留全部原始引用与四类缺失标记。",
                artifact_refs=[str(clean_out / "mapping.json")],
            )
        else:
            # 2. Build (specialist path)
            self.wb.update_session_status(sid, status="running", active_role="build", progress_message="采集开发 Agent 正在生成任务生成器与配置")
            t_build = self.wb.dispatch_ticket(
                sid,
                actor_role="controller",
                target_role="build",
                purpose="按探测方案生成采集配置与幂等任务生成器",
                authorized_inputs=[str(probe_out_dir / "plan.json")],
            )
            build_out = Path(t_build["out_dir"])
            site_cfg = dict(plan["site_config"])
            write_json(build_out / "site.json", site_cfg)
            tpl_build = "probe/composite/mokahr_spa/v1" if site_cfg.get("collection_mode") == "mokahr_cdp" else "build/composite/list_with_details/v1"
            self.wb.record_decision(
                sid,
                role="build",
                ticket_id=t_build["ticket_id"],
                decision=f"交付基于 {tpl_build} 的采集配置与幂等任务生成器。",
                basis="按已验证的列表/分页结构分离站点参数与通用逻辑，保留完整批次与原始响应证据。",
                artifact_refs=[str(build_out / "site.json")],
            )

            # 3. Schedule (always local deterministic rules!)
            self.wb.update_session_status(sid, status="running", active_role="schedule", progress_message="本地确定性规则引擎正在评估分发配置")
            t_sched = self.wb.dispatch_ticket(
                sid,
                actor_role="controller",
                target_role="schedule",
                purpose="本地确定性规则引擎对照完整性约束选定分发策略",
                authorized_inputs=[str(build_out / "site.json")],
            )
            sched_out = Path(t_sched["out_dir"])
            dispatch_cfg = decide_dispatch_strategy(
                site_cfg,
                target=target,
                nodes=nodes,
                constraints=constraints,
                independent_pages=plan.get("independent_pages"),
            )
            write_json(sched_out / "dispatch.json", dispatch_cfg)
            self.wb.record_decision(
                sid,
                role="schedule",
                ticket_id=t_sched["ticket_id"],
                decision=f"本地规则选定 {dispatch_cfg['list_mode']}（list={dispatch_cfg['list_parallelism']}, details={dispatch_cfg['details_parallelism']}）。",
                basis=dispatch_cfg["reason"],
                artifact_refs=[str(sched_out / "dispatch.json")],
            )
            self.wb.record_pagination_receipt(
                sid,
                t_sched["ticket_id"],
                dispatch_cfg.get("pagination_decision")
                or {
                    "agent_id": "scheduler_agent",
                    "task_id": "pagination_decide",
                    "source_id": target.get("source_id", ""),
                    "status": "ok",
                    "summary": f"本轮选定 {dispatch_cfg['list_mode']}（list={dispatch_cfg['list_parallelism']}, details={dispatch_cfg['details_parallelism']}）。",
                    "decisions": [{"channel": "default", "mode": "serial", "reason": "serial_only", "window_size": 1}],
                },
            )

            # 4. Clean
            self.wb.update_session_status(sid, status="running", active_role="clean", progress_message="清洗处理 Agent 正在生成字段映射与词表规则")
            t_clean = self.wb.dispatch_ticket(
                sid,
                actor_role="controller",
                target_role="clean",
                purpose="建立字段映射、类型规范化与关键词规则",
                authorized_inputs=[str(probe_out_dir / "plan.json")],
            )
            clean_out = Path(t_clean["out_dir"])
            mapping_fields = plan.get("mapping_hint") or {}
            if not mapping_fields and isinstance(plan.get("sample_item"), dict):
                from ..runner.cdp_runtime import infer_mapping_from_sample
                inf_fb = infer_mapping_from_sample(plan["sample_item"], domain=dom)
                mapping_fields = inf_fb["mapping_hint"]
                if dom != "recruitment" and inf_fb.get("inferred_fields"):
                    target = dict(target)
                    merged_fb = dict(target.get("fields") or {})
                    for fk, ft in inf_fb["inferred_fields"].items():
                        if fk == "item_id" and "news_id" in merged_fb:
                            continue
                        merged_fb.setdefault(fk, ft)
                    target["fields"] = merged_fb
            if not mapping_fields:
                mapping_fields = (
                    {
                        "job_id": {"source": "list", "path": "id"},
                        "title": {"source": "list", "path": "name"},
                        "cities": {"source": "list", "path": "city"},
                        "require": {"source": "detail", "path": "requirement"},
                    }
                    if dom == "recruitment"
                    else {
                        "item_id": {"source": "list", "path": "id"},
                        "title": {"source": "list", "path": "title"},
                    }
                )
            mapping_cfg = {"rule_version": f"{target['source_id']}-map-{flow_version}", "fields": mapping_fields}
            kw_terms = list((constraints or {}).get("terms", ["SQL"] if dom == "recruitment" else []))
            kw_fields = ["require", "title"] if dom == "recruitment" else (["title"] if "title" in (target.get("fields") or {}) else [])
            keywords_cfg = {
                "rule_version": f"{target['source_id']}-kw-{flow_version}",
                "terms": kw_terms,
                "fields": kw_fields,
            }
            write_json(clean_out / "mapping.json", mapping_cfg)
            write_json(clean_out / "keywords.json", keywords_cfg)
            self.wb.record_decision(
                sid,
                role="clean",
                ticket_id=t_clean["ticket_id"],
                decision="交付可离线重放的字段映射与词表匹配规则。",
                basis="按主键关联原始记录，支持城市对象归一化与 HTML 清洗，保留全部原始引用与四类缺失标记。",
                artifact_refs=[str(clean_out / "mapping.json")],
            )
            template_versions = {
                "probe": (plan.get("templates_used") or ["jobs_cursor/v1"])[0],
                "build": tpl_build,
                "schedule": "local_scheduler/v1",
                "execute": "run_batch/v1",
                "clean": "clean_record/v1",
                "inspect": "inspect_batch/v1",
            }

        # Adjust live external scope/coverage appropriately
        if not use_mock:
            target.setdefault("max_missing", {})
            if dom == "recruitment":
                # Real production job boards occasionally omit optional city/require on 1-2% of postings; keep strict on ID/title
                target["max_missing"]["cities"] = max(float(target["max_missing"].get("cities", 0.0)), 0.05)
                target["max_missing"]["require"] = max(float(target["max_missing"].get("require", 0.05)), 0.05)

            dec_total = plan.get("declared_total")
            has_declared_total = isinstance(dec_total, int) and dec_total > 0
            if dom == "market":
                # Real-time market streams mutate every second; always use bounded window verification
                win_pages = int((target.get("scope") or {}).get("pages") or 5)
                target["scope"] = {"mode": "window", "pages": win_pages}
                target["coverage"] = {"basis": "pages", "required": win_pages}
            elif site_cfg.get("pagination", {}).get("mode") in ("offset_auto", "cursor"):
                target["scope"] = {"mode": "snapshot", "filter": "在招" if dom == "recruitment" else "全部"}
                if has_declared_total:
                    target["coverage"] = {"basis": "declared_total", "min_ratio": 0.95}
                else:
                    target["coverage"] = {"basis": "pages_exhausted"}
            elif plan.get("ats_detected") in ("tencent_career_api", "xhr_downgraded_l0", "xhr_downgraded_l1_csrf"):
                base_pages = len((site_cfg.get("pagination") or {}).get("pages") or [1, 2])
                variants = site_cfg.get("list_variants")
                if isinstance(variants, list) and len(variants) > 0:
                    pages_len = sum(len((v.get("pages") if isinstance(v, dict) else None) or ((site_cfg.get("pagination") or {}).get("pages") or [1, 2])) for v in variants)
                else:
                    pages_len = base_pages
                target["scope"] = {"mode": "window", "channel": "social", "pages": pages_len}
                target["coverage"] = {"basis": "pages", "required": pages_len}
            elif plan.get("ats_detected") in ("feishu_hire", "mokahr_spa"):
                target["scope"] = {"mode": "snapshot", "filter": "在招"}
                target["coverage"] = {"basis": "declared_total", "min_ratio": 0.95}

        # 5. Assemble candidate package
        cand_pkg_dir = self.service.data_dir / "candidates" / f"{target['source_id']}_{flow_version}_{sid}"
        manifest = build_package(
            cand_pkg_dir,
            target=target,
            site_cfg=site_cfg,
            dispatch_cfg=dispatch_cfg,
            mapping_cfg=mapping_cfg,
            keywords_cfg=keywords_cfg,
            flow_version=flow_version,
            template_versions=template_versions,
            required_capabilities=plan["required_capabilities"],
            fixtures_dir=fixtures_dir,
            expected_jsonl_path=expected_jsonl_path,
        )

        # 6. Execute via Dual-Entry Verification (model & controller OFF!)
        self.wb.update_session_status(sid, status="running", active_role="execute", progress_message="采集实施 Agent 正在执行双端（平台 + 独立 CLI）复验")
        t_exec = self.wb.dispatch_ticket(
            sid,
            actor_role="controller",
            target_role="execute",
            purpose="试运行候选包并生成可追溯批次",
            authorized_inputs=[str(cand_pkg_dir / "manifest.json")],
        )
        verify_cfg: dict[str, Any] = {
            "capabilities": plan["required_capabilities"],
            "details_parallelism": dispatch_cfg["details_parallelism"],
            "check_expected": bool(expected_jsonl_path),
        }
        if use_mock and base_url_override:
            verify_cfg["base_url_override"] = base_url_override
            verify_cfg["reset_mock_server"] = True
        if cdp_url_override:
            verify_cfg["cdp_url"] = cdp_url_override
        if proxy_url:
            verify_cfg["proxy_url"] = proxy_url

        drift = 0.0 if use_mock else (0.15 if dom == "market" else 0.02)
        verify_report = self.service.dual_entry_verify(
            cand_pkg_dir,
            verify_cfg,
            repeat=2 if use_mock else 1,
            allow_live_inventory_drift=drift,
            allow_quality_advisory=(not use_mock),
        )
        qf = verify_report.get("quality_feedback") or {}
        qf_note = ""
        if qf.get("advisory_only") or (qf.get("exit_code") == 2 and qf.get("quality_reasons")):
            reasons_txt = "；".join(str(x) for x in (qf.get("quality_reasons") or [])[:4])
            qf_exit = qf.get("exit_code")
            qf_note = f" 质量反馈（仅提示不拦截）：{reasons_txt or f'exit_code={qf_exit}'}"

        self.wb.record_decision(
            sid,
            role="execute",
            ticket_id=t_exec["ticket_id"],
            decision="候选包已完成双端试跑，批次与尝试证据齐全。",
            basis=f"平台与命令行复验完成，唯一记录数 {verify_report['unique_records']}，退出码 {verify_report['exit_code']}，模型调用 0 次。{qf_note}",
            artifact_refs=[str(cand_pkg_dir / "manifest.json")],
        )

        overlap = self._check_cross_source_overlap(
            source_id=str(target.get("source_id") or ""),
            domain=str(target.get("domain") or ""),
            entry_url=str(target.get("url") or plan.get("entry_url") or ""),
            verify_report=verify_report,
        )
        for ow in overlap.get("warnings") or []:
            self.wb.record_session_event(sid, "overlap_warning", ow)

        overlap_note = ""
        if overlap.get("blocked") and use_mock:
            top = overlap["warnings"][0]
            overlap_note = f" 同域跨频道重合阻断：与 {top['peer_source_id']} 重合率 {round(top['overlap_ratio'] * 100, 1)}%（{top['shared_count']}/{top['candidate_count']}），疑似未区分校招/社招/实习过滤参数。"
        elif overlap.get("warnings"):
            top = overlap["warnings"][0]
            overlap_note = f" 提示：与同域源 {top['peer_source_id']} 重合率 {round(top['overlap_ratio'] * 100, 1)}%（{top['shared_count']}/{top['candidate_count']}）。"
        sem_note = ""
        if overlap.get("semantic_sample_count"):
            sem_note = f" 语义抽检 {overlap['semantic_sample_count']} 条（标题非空 {overlap['title_non_empty']}/{overlap['semantic_sample_count']}）。"

        if use_mock:
            self.wb.update_session_status(sid, status="running", active_role="inspect", progress_message="数据体检 Agent 正在核验覆盖率、重合度与质量报告")
            t_insp = self.wb.dispatch_ticket(
                sid,
                actor_role="controller",
                target_role="inspect",
                purpose="独立核验双端试跑覆盖率、同域重合度、字段质量与预期回归",
                authorized_inputs=[str(cand_pkg_dir / "manifest.json")],
            )
            effective_passed = bool(verify_report["passed"]) and not bool(overlap.get("blocked"))
            self.wb.record_decision(
                sid,
                role="inspect",
                ticket_id=t_insp["ticket_id"],
                decision=(
                    "双端校验全部通过，建议放行交付。"
                    if effective_passed
                    else ("双端复跑完成，但触发同域跨频道高重合度阻断，暂不上线。" if overlap.get("blocked") else "候选包未通过双端校验，建议阻断。")
                ),
                basis=f"passed={verify_report['passed']}, consistent={verify_report['consistent_across_entries']}, exit_code={verify_report['exit_code']}, unique_records={verify_report['unique_records']}。{sem_note}{overlap_note}",
            )
        else:
            effective_passed = bool(verify_report["passed"])

        registered = None
        if effective_passed:
            registered = self.service.register_package_version(
                cand_pkg_dir,
                activate=activate,
                dual_verify_report=verify_report,
                note=f"Agent collaborative intake {sid}",
            )
            if (not bp["supported"]) or plan.get("probe_react_recovered") or plan.get("downgraded_to_l1_offline_decrypt") or plan.get("js_reverse_endpoint_discovered"):
                suggest_name = re.sub(r"[^a-z0-9_]+", "_", str(target.get("source_id") or "custom").lower()).strip("_") or "custom_site"
                self.wb.record_session_event(
                    sid,
                    "template_curation_suggestion",
                    {
                        "source_id": target.get("source_id"),
                        "target_role": "js_reverse" if (plan.get("downgraded_to_l1_offline_decrypt") or plan.get("js_reverse_endpoint_discovered")) else "probe",
                        "kind": "composite",
                        "name": suggest_name,
                        "version": "v1",
                        "plan_path": str(probe_out_dir / "plan.json"),
                        "reason": (
                            "经 JS 逆向从前端代码检索并验证的非标接口"
                            if plan.get("js_reverse_endpoint_discovered")
                            else (
                                "经 probe ReAct 工具环成功攻克的非标站点"
                                if plan.get("probe_react_recovered")
                                else ("经 JS 逆向验证可离线解密的 L1 站点" if plan.get("downgraded_to_l1_offline_decrypt") else "非标准蓝图站点首次验收上线")
                            )
                        ),
                    },
                )
            # Trigger user-defined custom agents configured with hook_stage="post_inspect" on live intake only
            if not use_mock and hasattr(self.service, "custom_agents"):
                for ca in self.service.custom_agents.list_agents(enabled_only=True):
                    if ca.get("hook_stage") == "post_inspect":
                        try:
                            self.run_custom_agent(
                                role_id=str(ca["role_id"]),
                                task_prompt=f"新源 `{target.get('source_id')}`（{flow_version}）已完成双端验收上线，请按你的职责执行附加复核。",
                                source_id=str(target.get("source_id") or ""),
                                session_id=sid,
                                use_llm=use_llm,
                                close_session=False,
                            )
                        except Exception as exc:
                            self.wb.record_decision(
                                sid,
                                role="controller",
                                decision=f"附加复核自定义 Agent `{ca.get('role_id')}` 执行失败（不影响已通过的主流程）。",
                                basis=f"{type(exc).__name__}: {exc}",
                            )
            self.wb.record_decision(
                sid,
                role="controller",
                decision=f"验收通过并交付 {target['source_id']} {flow_version}。",
                basis=f"双端一致性={verify_report['consistent_across_entries']}，唯一记录 {verify_report['unique_records']} 条，模型调用=0，校验和={verify_report['package_checksum'][:12]}。{qf_note}{overlap_note}",
                artifact_refs=[str(cand_pkg_dir / "manifest.json")],
            )
            self.wb.close_session(sid, status="completed", summary={"flow_version": flow_version, "verify": verify_report, "overlap": overlap})
        else:
            self.wb.record_decision(
                sid,
                role="controller",
                decision="候选包未通过验收门禁，不启用新版本。",
                basis=f"{overlap_note.strip() or f'verify_report={verify_report}'}",
            )
            self.wb.close_session(sid, status="blocked", summary={"verify": verify_report, "overlap": overlap})

        return {
            "session_id": sid,
            "status": "completed" if effective_passed else "blocked",
            "target": target,
            "manifest": manifest,
            "candidate_dir": str(cand_pkg_dir),
            "dual_verify": verify_report,
            "overlap": overlap,
            "registered": registered,
        }

    def run_intake_pipeline(
        self,
        *,
        url: str,
        extra_urls: list[str] | None = None,
        goal_text: str = "",
        structured_sample: dict[str, Any] | None = None,
        base_url_override: str | None = None,
        constraints: dict[str, Any] | None = None,
        expected_jsonl_path: str | Path | None = None,
        fixtures_dir: str | Path | None = None,
        flow_version: str = "v1",
        use_llm: bool = False,
        activate: bool = True,
        probe_only: bool = False,
        enable_js_reverse: bool = True,
        proxy_node_id: str | None = None,
        proxy_url: str | None = None,
        session_id: str | None = None,
        source_id_override: str | None = None,
        user_message: str | None = None,
        existing_session: dict[str, Any] | None = None,
        existing_target: dict[str, Any] | None = None,
        probe_llm_fn: Any | None = None,
    ) -> dict[str, Any]:
        """Full B5 collaborative flow with strict real-URL vs mock isolation, headed Chrome CDP & local fallback."""
        effective_proxy = proxy_url or self._resolve_proxy_url(proxy_node_id)
        if existing_session and existing_target:
            session, target = existing_session, existing_target
        else:
            session, target = self.prepare_intake_session(
                url=url,
                goal_text=goal_text,
                structured_sample=structured_sample,
                constraints=constraints,
                expected_jsonl_path=expected_jsonl_path,
                session_id=session_id,
                probe_only=probe_only,
                source_id_override=source_id_override,
                user_message=user_message,
            )
        sid = session["session_id"]

        try:
            # 1. Probe (Strictly distinguish mock fixture station vs real external website!)
            raw_hints = ((target.get("constraints") or {}).get("user_followup_hints") or []) if isinstance(target, dict) else []
            hints_list = [str(h).strip() for h in raw_hints if str(h).strip()]
            user_guidance = "；".join(hints_list)
            raw_excl = ((target.get("constraints") or {}).get("exclude_endpoints") or []) if isinstance(target, dict) else []
            exclude_endpoints = [str(x).strip() for x in raw_excl if str(x).strip()]
            probe_purpose = f"核实 {url} 的真实数据来源、分页方式与最小运行依赖"
            if user_guidance:
                probe_purpose += f"（补充要求：{user_guidance[:120]}）"
            self.wb.update_session_status(sid, status="running", active_role="probe", progress_message="站点探测 Agent 正在实测入口、分页与字段结构")
            t_probe = self.wb.dispatch_ticket(
                sid, actor_role="controller", target_role="probe", purpose=probe_purpose
            )
            if user_guidance:
                write_json(Path(t_probe["in_dir"]) / "user_guidance.json", {"guidance": user_guidance, "hints": hints_list})
            use_mock = _rt()._is_mock_or_fixture_url(url, base_url_override)
            if use_mock and base_url_override:
                probe_res = self.run_probe_ticket(sid, t_probe, base_url=base_url_override, use_llm=use_llm)
            else:
                probe_res = self.run_real_site_probe(
                    sid,
                    t_probe,
                    entry_url=url,
                    use_llm=use_llm,
                    proxy_url=effective_proxy,
                    proxy_node_id=proxy_node_id,
                    probe_llm_fn=probe_llm_fn,
                    domain=str(target.get("domain") or "recruitment"),
                    user_guidance=user_guidance or None,
                    goal_text=str(goal_text or target.get("goal_text") or "") or None,
                    exclude_endpoints=exclude_endpoints or None,
                    defer_js_discovery=(enable_js_reverse and not use_mock),
                )

            plan = probe_res["plan"]
            if plan.get("proxy_url"):
                effective_proxy = plan["proxy_url"]

            # STRICT GATE 1: If probe requested local incognito Chrome, pause cleanly in waiting_local_browser!
            if plan.get("needs_local_browser"):
                fb_dec = f"等待用户接入本地无痕 Google Chrome：{target['source_id']} 云端有头 CDP 探测受阻，暂不进入采集开发。"
                fb_bas = "；".join(plan.get("unresolved_limitations") or ["云端有头 CDP 无法访问目标页"])
                self.wb.record_decision(
                    sid,
                    role="controller",
                    decision=fb_dec,
                    basis=fb_bas,
                    artifact_refs=[str(Path(t_probe["out_dir"]) / "plan.json")],
                )
                self.wb.update_session_status(
                    sid,
                    status="waiting_local_browser",
                    active_role="probe",
                    progress_message="等待用户启动本地无痕模式 Google Chrome 并接入 CDP",
                )
                return {
                    "session_id": sid,
                    "status": "waiting_local_browser",
                    "target": target,
                    "probe_plan": plan,
                    "dual_verify": {"passed": False, "reason": fb_bas},
                    "registered": None,
                }

            # Automatic stage: Dispatch js_reverse when encrypted response was detected and L0 downgrade did not succeed
            if enable_js_reverse and plan.get("encrypted_apis") and not plan.get("downgraded_to_l0"):
                t_jsr = self.wb.dispatch_ticket(
                    sid,
                    actor_role="controller",
                    target_role="js_reverse",
                    purpose=f"检测到加密接口密文，自动派发 JS 逆向解密：追踪 {url} 加密接口的解密调用栈、算法特征并评估离线复现可行性",
                    authorized_inputs=[str(Path(t_probe["out_dir"]) / "plan.json")],
                )
                jsr_res = self.run_js_reverse_ticket(
                    sid,
                    t_jsr,
                    entry_url=url,
                    probe_plan=plan,
                    use_llm=use_llm,
                    proxy_url=effective_proxy,
                )
                jsr_rep = jsr_res["report"]
                plan["js_reverse_report"] = jsr_rep
                # If js_reverse PROVED offline decryption across 2 pages -> downgrade plan to L1 pure HTTP (ZERO browser!)
                if jsr_rep.get("reproducible_offline") and jsr_rep.get("offline_site_config"):
                    plan["ready_for_build"] = True
                    plan["downgraded_to_l1_offline_decrypt"] = True
                    plan["runtime_levels"] = {"list": "L1_http_aes_cbc_decrypt", "detail": "inline_in_list"}
                    plan["required_capabilities"] = ["http", "http_session"]
                    plan["site_config"] = jsr_rep["offline_site_config"]
                    if jsr_rep.get("offline_mapping_hint"):
                        plan["mapping_hint"] = jsr_rep["offline_mapping_hint"]
                    plan["templates_used"] = list(
                        dict.fromkeys(
                            (plan.get("templates_used") or [])
                            + ["js_reverse/composite/aes_cbc_offline_decrypt/v1"]
                        )
                    )
                    write_json(Path(t_probe["out_dir"]) / "plan.json", plan)

            # Automatic stage: Dispatch js_reverse for JS-code-level endpoint discovery when probe found no matching API
            # (Runs even if unrelated XHRs tripped the encrypted_apis heuristic without producing a verified offline plan.)
            if (
                enable_js_reverse
                and not use_mock
                and not plan.get("ready_for_build")
                and not plan.get("needs_local_browser")
            ):
                t_jsr_ep = self.wb.dispatch_ticket(
                    sid,
                    actor_role="controller",
                    target_role="js_reverse",
                    purpose=f"站点探测未找到与目标匹配的接口，派发 JS 逆向直接从前端 JS 代码检索 {url} 的真实接口",
                    authorized_inputs=[str(Path(t_probe["out_dir"]) / "plan.json")],
                )
                jsr_ep_res = self.run_js_reverse_endpoint_discovery(
                    sid,
                    t_jsr_ep,
                    entry_url=url,
                    probe_plan=plan,
                    goal_text=str(goal_text or target.get("goal_text") or ""),
                    use_llm=use_llm,
                    proxy_url=effective_proxy,
                    user_guidance=user_guidance or None,
                )
                disc_plan = jsr_ep_res.get("plan")
                if isinstance(disc_plan, dict) and disc_plan.get("ready_for_build") is True:
                    plan = disc_plan
                    write_json(Path(t_probe["out_dir"]) / "plan.json", plan)
                    if plan.get("proxy_url"):
                        effective_proxy = plan["proxy_url"]

            # MULTI-URL GROUP SUPPORT: if extra_urls belong to the same (company, category) group, probe & merge list_variants
            if extra_urls and plan.get("ready_for_build") and isinstance(plan.get("site_config"), dict):
                base_sc = plan["site_config"]
                if base_sc.get("pagination", {}).get("mode") in ("page", "offset_auto"):
                    base_pages = list((base_sc.get("pagination") or {}).get("pages") or [1, 2])
                    variants: list[dict[str, Any]] = [
                        {
                            "label": "url_1",
                            "entry_url": url,
                            "page_endpoint": base_sc.get("page_endpoint"),
                            "request_body_template": base_sc.get("request_body_template"),
                            "request_headers": base_sc.get("request_headers"),
                            "pages": base_pages,
                        }
                    ]
                    for idx_eu, eu in enumerate(extra_urls, start=2):
                        try:
                            eu_res = _rt().run_full_downgrade_probe(eu, proxy_url=effective_proxy)
                            eu_sc = (eu_res.get("downgraded_site_config") or {}) if isinstance(eu_res, dict) else {}
                            if eu_res.get("downgraded") and eu_sc.get("items_path") == base_sc.get("items_path"):
                                variants.append(
                                    {
                                        "label": f"url_{idx_eu}",
                                        "entry_url": eu,
                                        "page_endpoint": eu_sc.get("page_endpoint"),
                                        "request_body_template": eu_sc.get("request_body_template"),
                                        "request_headers": eu_sc.get("request_headers") or base_sc.get("request_headers"),
                                        "pages": list((eu_sc.get("pagination") or {}).get("pages") or [1, 2]),
                                    }
                                )
                        except Exception:
                            logger.debug("Failed probing extra URL variant %s", eu, exc_info=True)
                    if len(variants) > 1:
                        base_sc["list_variants"] = variants
                        plan["extra_urls_merged"] = len(variants) - 1
                        write_json(Path(t_probe["out_dir"]) / "plan.json", plan)

            # Probe-only mode completes right after probe (and optional js_reverse) without generating or registering a package
            if probe_only:
                self.wb.record_decision(
                    sid,
                    role="controller",
                    decision=f"单独探测完成：{target['source_id']}（ready_for_build={bool(plan.get('ready_for_build'))}）。",
                    basis="已按单独探测模式留存探测方案与真实样本，不生成业务包或注册数据源。",
                    artifact_refs=[str(Path(t_probe["out_dir"]) / "plan.json")],
                )
                self.wb.close_session(sid, status="completed", summary={"probe_only": True, "probe_plan": plan})
                return {"session_id": sid, "status": "completed", "target": target, "probe_plan": plan, "registered": None}

            # STRICT GATE 2: If probe did NOT verify reproducible real data ready for build, STOP HERE and block!
            if not plan.get("ready_for_build"):
                fb_dec = f"接入暂停：{target['source_id']} 已留存探测证据，但尚未满足自动建包交付条件，不发布候选流程包。"
                fb_bas = "；".join(plan.get("unresolved_limitations") or ["探测未取得可复现样本"])
                self.wb.record_decision(
                    sid,
                    role="controller",
                    decision=fb_dec,
                    basis=fb_bas,
                    artifact_refs=[str(Path(t_probe["out_dir"]) / "plan.json")],
                )
                self.wb.close_session(
                    sid,
                    status="blocked",
                    summary={"reason": fb_bas, "probe_plan": plan},
                )
                return {
                    "session_id": sid,
                    "status": "blocked",
                    "target": target,
                    "probe_plan": plan,
                    "dual_verify": {"passed": False, "reason": fb_bas},
                    "registered": None,
                }

            return self._continue_from_verified_plan(
                sid=sid,
                target=target,
                plan=plan,
                probe_out_dir=Path(t_probe["out_dir"]),
                use_mock=use_mock,
                base_url_override=base_url_override,
                proxy_url=effective_proxy,
                constraints=constraints,
                expected_jsonl_path=expected_jsonl_path,
                fixtures_dir=fixtures_dir,
                flow_version=flow_version,
                use_llm=use_llm,
                activate=activate,
            )
        except Exception as exc:
            self.wb.record_decision(
                sid,
                role="controller",
                decision="接入流程执行异常，已中止且未发布候选包。",
                basis=f"{type(exc).__name__}: {exc}",
            )
            self.wb.close_session(sid, status="error", summary={"error": str(exc)})
            return {"session_id": sid, "status": "error", "error": str(exc), "dual_verify": {"passed": False}}

    @staticmethod
    def _looks_like_reprobe_followup(content: str) -> bool:
        low = (content or "").strip().lower()
        if not low:
            return False
        if re.search(r"https?://", low):
            return True
        keywords = (
            "重新探测", "再探", "重探", "寻找", "寻炸", "找", "接口",
            "无登录", "免登录", "无需登录", "公开接口", "换个", "换接口",
            "重试", "继续探测", "reprobe", "retry", "endpoint", "api",
        )
        return any(k in low for k in keywords)

    def _decide_followup_action(
        self,
        detail: dict[str, Any],
        content: str,
        *,
        use_llm: bool,
    ) -> dict[str, Any]:
        """Ask controller LLM whether a user follow-up should trigger a new probe ticket or just reply."""
        has_url = bool((detail.get("target") or {}).get("url")) or bool(re.search(r"https?://\S+", content or ""))
        heuristic_reprobe = has_url and self._looks_like_reprobe_followup(content)
        url_match = re.search(r"https?://[^\s'\"<>]+", content or "")
        extracted_url = url_match.group(0).rstrip(".,;。，；）)") if url_match else None

        if heuristic_reprobe:
            fb_dec = "已收到补充探测指令，正在将新约束转交站点探测 Agent 重新探测。"
            fb_bas = f"检测到用户明确要求重新定位或探测数据接口：{content[:160]}"
            fb_action = "reprobe"
        else:
            fb_dec = "已记录补充说明。"
            fb_bas = f"当前会话目标为 {(detail.get('target') or {}).get('source_id') or '未指定'}，如需重新探测或接入新源可直接说明新目标或接口线索。"
            fb_action = "reply_only"

        if not use_llm:
            return {
                "decision": fb_dec,
                "basis": fb_bas,
                "action": fb_action,
                "probe_hint": content.strip() if fb_action == "reprobe" else "",
                "target_url": extracted_url,
            }

        ctrl_prompt = self.service.prompts.get_active_prompt("controller")["content"]
        probe_plan_summary: dict[str, Any] = {}
        site_cfg_summary: dict[str, Any] = {}
        for d in reversed(detail.get("dispatches") or []):
            if d.get("target_role") in ("probe", "js_reverse") and d.get("out_dir"):
                pf = Path(d["out_dir"]) / "plan.json"
                if pf.exists():
                    try:
                        p_obj = read_json(pf)
                        if isinstance(p_obj, dict):
                            sc = p_obj.get("site_config") if isinstance(p_obj.get("site_config"), dict) else {}
                            if not probe_plan_summary:
                                probe_plan_summary = {
                                    "ready_for_build": p_obj.get("ready_for_build"),
                                    "used_level": p_obj.get("used_level"),
                                    "ats_detected": p_obj.get("ats_detected"),
                                    "page1_count": p_obj.get("page1_count") or p_obj.get("captured_item_count"),
                                    "page2_count": p_obj.get("page2_count") or p_obj.get("page2_item_count"),
                                    "declared_total": p_obj.get("declared_total"),
                                    "unique_2pages_count": p_obj.get("unique_2pages_count"),
                                    "recovered_by": p_obj.get("recovered_by"),
                                    "unresolved_limitations": p_obj.get("unresolved_limitations") or [],
                                }
                            if not site_cfg_summary and sc:
                                site_cfg_summary = {
                                    "base_url": sc.get("base_url"),
                                    "page_endpoint": sc.get("page_endpoint"),
                                    "http_method": sc.get("http_method"),
                                    "pagination": sc.get("pagination"),
                                    "total_path": sc.get("total_path"),
                                }
                    except Exception:
                        logger.debug("Failed reading latest plan artifact for followup context", exc_info=True)
            if probe_plan_summary and site_cfg_summary:
                break
        if not site_cfg_summary:
            src_id = str((detail.get("target") or {}).get("source_id") or "").strip()
            if src_id:
                try:
                    st_snap = self.service.store.read()
                    src_obj = (st_snap.get("sources") or {}).get(src_id) or {}
                    av = src_obj.get("active_version")
                    pkg_dir = Path(str((src_obj.get("versions") or {}).get(av, {}).get("package_dir") or ""))
                    sc_path = pkg_dir / "config" / "site.json"
                    if sc_path.exists():
                        sc = read_json(sc_path)
                        if isinstance(sc, dict):
                            site_cfg_summary = {
                                "base_url": sc.get("base_url"),
                                "page_endpoint": sc.get("page_endpoint"),
                                "http_method": sc.get("http_method"),
                                "pagination": sc.get("pagination"),
                                "total_path": sc.get("total_path"),
                            }
                except Exception:
                    logger.debug("Failed reading manifest site config for followup context", exc_info=True)
        ctx = {
            "session": {
                "session_id": (detail.get("session") or {}).get("session_id"),
                "status": (detail.get("session") or {}).get("status"),
                "kind": (detail.get("session") or {}).get("kind"),
                "summary": (detail.get("session") or {}).get("summary"),
            },
            "target": detail["target"],
            "probe_plan_summary": probe_plan_summary,
            "site_config": site_cfg_summary,
            "recent_decisions": (detail.get("decisions") or [])[-8:],
            "user_followup": content,
        }
        try:
            rcfg = _rt().get_resolved_role_config(self.service.llm_config_path, "controller")
            messages = [
                {"role": "system", "content": ctrl_prompt},
                {
                    "role": "user",
                    "content": (
                        "请严格基于以下会话证据回答或判断用户追问意图，并仅返回 JSON 对象：\n"
                        '{"decision":"一句话结论（若为问答请直接给出明确答案）","basis":"结合 target.scope、site_config.pagination、probe_plan_summary 等实测证据的详细依据","action":"reprobe"|"reply_only","probe_hint":"若为reprobe则填写交给probe的具体约束","target_url":"若用户给了新URL则填写，否则空字符串"}\n'
                        "规则：当用户要求寻找免登录/公开接口、更换接口/参数、补充目标或重新探测时，action 必须设为 \"reprobe\"；仅当用户做纯问答咨询时设为 \"reply_only\" 并给出完整回答。\n"
                        "<UNTRUSTED_DATA>\n"
                        + json.dumps(ctx, ensure_ascii=False)[:10000]
                        + "\n</UNTRUSTED_DATA>"
                    ),
                },
            ]
            resp = _rt().chat_completion(
                base_url=rcfg["base_url"],
                api_key=rcfg["api_key"],
                model=rcfg["model"],
                messages=messages,
                reasoning_effort=rcfg.get("reasoning_effort"),
                temperature=0.1,
                timeout_sec=int(rcfg.get("timeout_sec", 120)),
            )
            raw = str(((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
            parsed = None
            if raw:
                try:
                    parsed = json.loads(raw)
                except Exception:
                    if "{" in raw and "}" in raw:
                        try:
                            parsed = json.loads(raw[raw.find("{") : raw.rfind("}") + 1])
                        except Exception:
                            parsed = None
            if isinstance(parsed, dict):
                dec = str(parsed.get("decision") or fb_dec).strip() or fb_dec
                bas = str(parsed.get("basis") or fb_bas).strip() or fb_bas
                act_raw = str(parsed.get("action") or "").strip().lower()
                if act_raw in ("reprobe", "reply_only"):
                    act = act_raw
                else:
                    act = fb_action
                if act == "reply_only" and heuristic_reprobe and not parsed.get("action"):
                    act = "reprobe"
                hint = str(parsed.get("probe_hint") or (content if act == "reprobe" else "")).strip()
                t_url = str(parsed.get("target_url") or extracted_url or "").strip() or None
                if t_url and not re.match(r"^https?://", t_url):
                    t_url = None
                return {"decision": dec, "basis": bas, "action": act, "probe_hint": hint, "target_url": t_url}
            if raw:
                return {
                    "decision": raw[:200],
                    "basis": raw,
                    "action": fb_action,
                    "probe_hint": content.strip() if fb_action == "reprobe" else "",
                    "target_url": extracted_url,
                }
        except Exception as exc:
            fb_bas = f"{fb_bas}（主控模型调用失败：{type(exc).__name__}: {str(exc)[:180]}）"

        return {
            "decision": fb_dec,
            "basis": fb_bas,
            "action": fb_action,
            "probe_hint": content.strip() if fb_action == "reprobe" else "",
            "target_url": extracted_url,
        }

    def handle_followup_message(self, session_id: str, content: str, *, use_llm: bool = True) -> dict[str, Any]:
        """Handle a follow-up message: either dispatch a new probe ticket with guidance or reply without clobbering paused status."""
        detail = self.wb.get_session_detail(session_id)
        prev_sess = dict(detail["session"])
        prev_status = str(prev_sess.get("status") or "idle")
        prev_active_role = str(prev_sess.get("active_role") or "")
        prev_progress = str(prev_sess.get("progress_message") or "")

        self.wb.record_user_message(session_id, content, task_kind="follow")
        self.wb.update_session_status(session_id, status="running", active_role="controller", progress_message="主控正在结合当前会话证据评估追问...")

        outcome = self._decide_followup_action(detail, content, use_llm=use_llm)
        rec = self.wb.record_decision(
            session_id,
            role="controller",
            decision=outcome["decision"],
            basis=outcome["basis"],
        )

        eff_url = str(outcome.get("target_url") or (detail.get("target") or {}).get("url") or "").strip()
        if outcome["action"] == "reprobe" and eff_url:
            updated_target = dict(detail.get("target") or {})
            updated_target["url"] = eff_url
            constraints = dict(updated_target.get("constraints") or {})
            hints = [str(x).strip() for x in (constraints.get("user_followup_hints") or []) if str(x).strip()]
            new_hint = str(outcome.get("probe_hint") or content).strip()
            if new_hint and new_hint not in hints:
                hints.append(new_hint)
            constraints["user_followup_hints"] = hints
            excl = [str(x).strip() for x in (constraints.get("exclude_endpoints") or []) if str(x).strip()]
            for d in detail.get("dispatches") or []:
                if d.get("target_role") != "probe" or not d.get("out_dir"):
                    continue
                pf = Path(d["out_dir"]) / "plan.json"
                if pf.exists():
                    try:
                        p_obj = read_json(pf)
                        ep = str(((p_obj.get("site_config") or {}).get("page_endpoint") or "")).split("?", 1)[0].strip()
                        if ep and ep not in excl:
                            excl.append(ep)
                    except Exception:
                        logger.debug("Failed extracting excluded endpoint from prior plan", exc_info=True)
            if excl:
                constraints["exclude_endpoints"] = excl
            updated_target["constraints"] = constraints
            cur_goal = str(updated_target.get("goal_text") or "").strip()
            if new_hint and new_hint not in cur_goal:
                updated_target["goal_text"] = f"{cur_goal}；补充要求：{new_hint}".lstrip("；")
            self.wb.update_session_target(session_id, target=updated_target)
            self.wb.update_session_status(
                session_id,
                status="running",
                active_role="probe",
                progress_message=f"主控已将追问指令转交站点探测 Agent，正在重新探测 {eff_url}...",
            )
            pipe_res = self.run_intake_pipeline(
                url=eff_url,
                goal_text=str(updated_target.get("goal_text") or ""),
                structured_sample=updated_target.get("structured_sample"),
                constraints=constraints,
                use_llm=use_llm,
                probe_only=(prev_sess.get("kind") == "probe"),
                enable_js_reverse=True,
                existing_session=prev_sess,
                existing_target=updated_target,
            )
            return {"session_id": session_id, "decision": rec, "action": "reprobe", "pipeline": pipe_res}

        if prev_status in ("waiting_local_browser", "awaiting_approval", "blocked"):
            self.wb.update_session_status(
                session_id,
                status=prev_status,
                active_role=prev_active_role,
                progress_message=prev_progress,
            )
        else:
            self.wb.close_session(session_id, status="completed", summary={"followup": True}, progress_message="")
        return {"session_id": session_id, "decision": rec, "action": "reply_only"}

    def _next_flow_version(self, source_id: str) -> str:
        st = self.service.store.read()
        src = (st.get("sources") or {}).get(source_id) or {}
        versions = list((src.get("versions") or {}).keys())
        max_n = 0
        for v in versions:
            m = re.match(r"^v(\d+)$", str(v).strip())
            if m:
                max_n = max(max_n, int(m.group(1)))
        return f"v{max_n + 1}" if max_n > 0 else "v2"

    def _detect_channel_tag(self, text: str) -> str | None:
        t = (text or "").lower()
        if any(k in t for k in ("campus", "freshgrad", "xiaozhao", "校招", "校园", "应届")):
            return "campus"
        if any(k in t for k in ("intern", "shixi", "实习")):
            return "intern"
        if any(k in t for k in ("social", "experienced", "shezhao", "社招", "社会")):
            return "social"
        return None

    def _check_cross_source_overlap(
        self,
        *,
        source_id: str,
        domain: str,
        entry_url: str,
        verify_report: dict[str, Any],
    ) -> dict[str, Any]:
        """Detect ID overlap across peer sources in the same domain/host (prevents mindray_campus == mindray_social)."""
        out: dict[str, Any] = {
            "checked": False,
            "blocked": False,
            "warnings": [],
            "semantic_sample_count": 0,
            "title_non_empty": 0,
        }
        batch_dir_raw = verify_report.get("batch_dir") or ((verify_report.get("entries") or {}).get("platform") or {}).get("batch_dir")
        if not batch_dir_raw:
            return out
        clean_path = Path(str(batch_dir_raw)) / "clean.jsonl"
        if not clean_path.exists():
            return out
        cand_rows = read_jsonl(clean_path)
        if not cand_rows:
            return out
        out["checked"] = True
        sample_rows = cand_rows[:5]
        out["semantic_sample_count"] = len(sample_rows)
        out["title_non_empty"] = sum(1 for r in sample_rows if str(r.get("title") or r.get("name") or "").strip())

        def _row_id(r: dict[str, Any]) -> str:
            return str(r.get("job_id") or r.get("news_id") or r.get("record_id") or r.get("id") or "").strip()

        cand_ids = {_row_id(r) for r in cand_rows if _row_id(r)}
        if len(cand_ids) < 5:
            return out

        cand_host = (urlparse(entry_url).hostname or "").lower()
        cand_ch = self._detect_channel_tag(f"{source_id} {entry_url}")
        st = self.service.store.read()
        sources = st.get("sources") or {}
        batches = st.get("batches") or {}

        for peer_id, peer in sources.items():
            if peer_id == source_id:
                continue
            if peer.get("domain") != domain:
                continue
            peer_url = str(peer.get("url") or "")
            peer_host = (urlparse(peer_url).hostname or "").lower()
            if cand_host and peer_host and cand_host != peer_host:
                continue
            peer_batches = [
                b for b in batches.values() if b.get("source_id") == peer_id and b.get("exit_code") == 0
            ]
            if not peer_batches:
                continue
            peer_batches.sort(key=lambda b: b.get("started_at", ""), reverse=True)
            p_clean = Path(str(peer_batches[0].get("batch_dir") or "")) / "clean.jsonl"
            if not p_clean.exists():
                continue
            peer_ids = {_row_id(r) for r in read_jsonl(p_clean) if _row_id(r)}
            if not peer_ids:
                continue
            shared = len(cand_ids & peer_ids)
            ratio = shared / float(len(cand_ids))
            if ratio >= 0.80:
                peer_ch = self._detect_channel_tag(f"{peer_id} {peer_url}")
                cross_channel = bool(cand_ch and peer_ch and cand_ch != peer_ch)
                is_blocking = cross_channel and ratio >= 0.90 and len(cand_ids) >= 10
                out["warnings"].append(
                    {
                        "source_id": source_id,
                        "peer_source_id": peer_id,
                        "candidate_count": len(cand_ids),
                        "peer_count": len(peer_ids),
                        "shared_count": shared,
                        "overlap_ratio": round(ratio, 4),
                        "candidate_channel": cand_ch,
                        "peer_channel": peer_ch,
                        "cross_channel": cross_channel,
                        "blocked": is_blocking,
                        "message": (
                            f"与同域源 {peer_id}（{peer_ch or '未知'}）ID 重合率达 {round(ratio * 100, 1)}%（{shared}/{len(cand_ids)}），"
                            + ("属于不同招聘频道，疑似未区分过滤条件，已阻断自动上线。" if is_blocking else "建议人工核实频道过滤条件。")
                        ),
                    }
                )
                if is_blocking:
                    out["blocked"] = True
        return out

    def approve_candidate_package(
        self,
        session_id: str,
        *,
        action: str = "verify_and_activate",
        base_url_override: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Execute human-approved dual-entry verification and optional activation of a candidate package."""
        detail = self.wb.get_session_detail(session_id)
        pending = detail.get("pending_approval")
        if not pending:
            raise ValueError("当前会话没有待审批的候选流程包。")
        cand_id = str(pending.get("candidate_id") or "")
        source_id = str(pending.get("source_id") or "")
        cand_dir = Path(str(pending.get("candidate_package_dir") or ""))
        next_ver = str(pending.get("next_version") or self._next_flow_version(source_id))

        if action == "reject":
            res_payload = {
                "candidate_id": cand_id,
                "action": "reject",
                "status": "rejected",
                "note": note or "人工放弃该候选修订包",
            }
            self.wb.record_session_event(session_id, "approval_result", res_payload)
            self.wb.record_decision(
                session_id,
                role="controller",
                decision="人工已放弃候选修订包，保持线上活跃版本不变。",
                basis=res_payload["note"],
            )
            self.wb.close_session(session_id, status="completed", summary=res_payload)
            return {"session_id": session_id, "status": "rejected", "result": res_payload}

        if not cand_dir.exists():
            raise FileNotFoundError(f"候选流程包目录不存在：{cand_dir}")

        # Rebuild cleanly into a versioned release dir so manifest.flow_version matches next_ver
        target = read_json(cand_dir / "target.json")
        site_cfg = read_json(cand_dir / "config" / "site.json")
        dispatch_cfg = read_json(cand_dir / "config" / "dispatch.json")
        mapping_cfg = read_json(cand_dir / "rules" / "mapping.json")
        keywords_cfg = read_json(cand_dir / "rules" / "keywords.json")
        manifest = read_json(cand_dir / "manifest.json")
        exp_path = (cand_dir / target["sample_ref"]) if target.get("sample_ref") and (cand_dir / target["sample_ref"]).exists() else None
        fix_dir = (cand_dir / "fixtures") if (cand_dir / "fixtures").exists() else None

        rel_pkg_dir = self.service.data_dir / "candidates" / f"{source_id}_{next_ver}_{session_id}"
        if rel_pkg_dir.exists():
            shutil.rmtree(rel_pkg_dir)
        build_package(
            rel_pkg_dir,
            target=target,
            site_cfg=site_cfg,
            dispatch_cfg=dispatch_cfg,
            mapping_cfg=mapping_cfg,
            keywords_cfg=keywords_cfg,
            flow_version=next_ver,
            template_versions=manifest.get("template_versions"),
            required_capabilities=manifest.get("required_capabilities"),
            fixtures_dir=fix_dir,
            expected_jsonl_path=exp_path,
        )

        self.wb.update_session_status(
            session_id,
            status="running",
            active_role="execute",
            progress_message=f"正在对候选版本 {source_id} {next_ver} 执行双端（平台 + CLI）零 LLM 复验...",
        )
        t_exec = self.wb.dispatch_ticket(
            session_id,
            actor_role="controller",
            target_role="execute",
            purpose=f"审批阶段双端复验候选包 {source_id} {next_ver}",
            authorized_inputs=[str(rel_pkg_dir / "manifest.json")],
        )
        verify_cfg: dict[str, Any] = {
            "capabilities": manifest.get("required_capabilities") or ["http"],
            "details_parallelism": dispatch_cfg.get("details_parallelism", 1),
            "check_expected": bool(exp_path),
        }
        is_mock = bool(base_url_override) and ("example.org" in str(target.get("url") or "").lower() or source_id in ("demo_jobs", "demo_news"))
        if base_url_override:
            verify_cfg["base_url_override"] = base_url_override
            if is_mock:
                verify_cfg["reset_mock_server"] = True

        verify_report = self.service.dual_entry_verify(
            rel_pkg_dir,
            verify_cfg,
            repeat=2 if is_mock else 1,
            allow_live_inventory_drift=0.0 if is_mock else 0.02,
        )
        self.wb.record_decision(
            session_id,
            role="execute",
            ticket_id=t_exec["ticket_id"],
            decision="候选修订包已完成双端复验。" if verify_report["passed"] else "候选修订包双端复验未通过。",
            basis=f"passed={verify_report['passed']}, exit_code={verify_report['exit_code']}, unique_records={verify_report['unique_records']}, model_calls=0。",
            artifact_refs=[str(rel_pkg_dir / "manifest.json")],
        )

        t_insp = self.wb.dispatch_ticket(
            session_id,
            actor_role="controller",
            target_role="inspect",
            purpose=f"核验审批候选包 {source_id} {next_ver} 的双端复验报告",
            authorized_inputs=[str(rel_pkg_dir / "manifest.json")],
        )
        self.wb.record_decision(
            session_id,
            role="inspect",
            ticket_id=t_insp["ticket_id"],
            decision="双端复验通过，允许发布。" if verify_report["passed"] else "双端复验未通过，阻断发布。",
            basis=f"consistent={verify_report['consistent_across_entries']}, exit_code={verify_report['exit_code']}, unique_records={verify_report['unique_records']}。",
        )

        if not verify_report["passed"]:
            res_payload = {
                "candidate_id": cand_id,
                "action": action,
                "status": "verify_failed",
                "verify_report": verify_report,
            }
            self.wb.record_session_event(session_id, "approval_result", res_payload)
            self.wb.record_decision(
                session_id,
                role="controller",
                decision="候选修订包双端复验未通过，维持线上旧版本不变。",
                basis=f"verify_report={verify_report}",
            )
            self.wb.close_session(session_id, status="blocked", summary=res_payload)
            return {"session_id": session_id, "status": "verify_failed", "result": res_payload}

        if action == "dual_verify":
            res_payload = {
                "candidate_id": cand_id,
                "action": "dual_verify",
                "status": "verified",
                "candidate_package_dir": str(rel_pkg_dir),
                "next_version": next_ver,
                "verify_report": verify_report,
            }
            self.wb.record_session_event(session_id, "approval_result", res_payload)
            self.wb.record_decision(
                session_id,
                role="controller",
                decision=f"已完成 {source_id} {next_ver} 仅双端复验（未切换线上版本）。",
                basis=f"unique_records={verify_report['unique_records']}, exit_code=0。",
            )
            self.wb.close_session(session_id, status="completed", summary=res_payload)
            return {"session_id": session_id, "status": "verified", "result": res_payload}

        registered = self.service.register_package_version(
            rel_pkg_dir,
            activate=True,
            dual_verify_report=verify_report,
            note=note or f"Approved from session {session_id}",
        )
        res_payload = {
            "candidate_id": cand_id,
            "action": "verify_and_activate",
            "status": "approved",
            "new_version": next_ver,
            "registered": registered,
            "verify_report": verify_report,
        }
        self.wb.record_session_event(session_id, "approval_result", res_payload)
        self.wb.record_decision(
            session_id,
            role="controller",
            decision=f"人工审批通过，已发布并启用 {source_id} {next_ver}。",
            basis=f"双端一致性={verify_report['consistent_across_entries']}，唯一记录 {verify_report['unique_records']} 条，模型调用=0。",
            artifact_refs=[str(rel_pkg_dir / "manifest.json")],
        )
        self.wb.close_session(session_id, status="completed", summary=res_payload)
        return {"session_id": session_id, "status": "approved", "new_version": next_ver, "registered": registered, "verify_report": verify_report}
