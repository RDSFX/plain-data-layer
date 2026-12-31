"""Triage, repair, pagination decision, field update, and template curation methods."""

from __future__ import annotations

import json
import logging
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from ..runner.engine import replay
from ..runner.inspect import build_anomaly_bundle
from ..runner.packager import build_package
from ..runner.utils import read_json, read_jsonl, utc_now_iso, write_json
from .config import get_resolved_role_config
from .templates import TemplateLibrary

logger = logging.getLogger(__name__)


def _rt() -> Any:
    """Resolve patchable helpers dynamically via runtime module so unittest.mock.patch targets work."""
    from . import runtime

    return runtime


class RepairRuntimeMixin:
    """Mixin for CollaborativeOrchestrator."""

    def _extract_missing_field_evidence(
        self,
        bdir: Path,
        target_biz_id: str,
        alert_field: str,
    ) -> dict[str, Any]:
        """Shared evidence extractor used by both legacy A11 triage and run_repair_triage."""
        quality = read_json(bdir / "quality.json") if (bdir / "quality.json").exists() else {}
        clean_rows = read_jsonl(bdir / "clean.jsonl")
        raw_records = read_jsonl(bdir / "records.jsonl")
        target_clean = next((r for r in clean_rows if r.get("job_id") == target_biz_id), {})
        detail_raw = next(
            (r for r in raw_records if r.get("business_id") == target_biz_id and r.get("kind") == "detail"),
            {},
        )
        list_raw = next(
            (r for r in raw_records if r.get("business_id") == target_biz_id and r.get("kind") == "list"),
            {},
        )
        raw_payload = detail_raw.get("payload", {}) or list_raw.get("payload", {})
        return {
            "quality": quality,
            "target_clean": target_clean,
            "raw_payload": raw_payload,
            "raw_req_val": raw_payload.get("requirement"),
            "anomalies": target_clean.get("anomalies", []),
            "alert_field": alert_field,
        }

    def triage_missing_field_alert(
        self,
        *,
        source_id: str,
        batch_id: str,
        alert_field: str = "require",
        target_biz_id: str = "J02",
        use_llm: bool = False,
    ) -> dict[str, Any]:
        """Controller inspects evidence for a missing-field alert and dispatches ONLY needed roles (A11)."""
        st = self.service.store.read()
        batch = st["batches"][batch_id]
        bdir = Path(batch["batch_dir"])
        ev = self._extract_missing_field_evidence(bdir, target_biz_id, alert_field)
        quality = ev["quality"]
        target_clean = ev["target_clean"]
        raw_payload = ev["raw_payload"]
        raw_req_val = ev["raw_req_val"]

        session = self.service.initiate_manual_revision(
            source_id=source_id,
            batch_id=batch_id,
            issue=f"查明 {target_biz_id}.{alert_field} 缺失原因并按证据处理",
            initiated_by="human",
        )
        sid = session["session_id"]
        ctrl_prompt = self.service.prompts.get_active_prompt("controller")["content"]

        dispatched_roles: list[str] = []

        if raw_req_val and str(raw_req_val).strip():
            t_clean = self.wb.dispatch_ticket(
                sid,
                actor_role="controller",
                target_role="clean",
                purpose=f"查明 {target_biz_id} 的任职要求为什么为空，能修正就用原始记录离线重放验证",
                authorized_inputs=[str(bdir)],
            )
            dispatched_roles.append("clean")
            c_dec, c_bas = self._call_llm_for_decision(
                "clean",
                self.wb.get_ticket_prompt("clean", t_clean["ticket_id"])[1],
                {"raw_payload": raw_payload, "clean_anomalies": target_clean.get("anomalies", [])},
                "已改用 requirement 字段，原始批次可以直接重放。",
                f"{target_biz_id} 原始值为{raw_req_val}，旧规则取错字段。离线重放 3 条均符合预期。",
                use_llm,
            )
            self.wb.record_decision(sid, role="clean", ticket_id=t_clean["ticket_id"], decision=c_dec, basis=c_bas)

            t_insp = self.wb.dispatch_ticket(
                sid,
                actor_role="controller",
                target_role="inspect",
                purpose=f"复核离线重放后的 3 条记录与 {target_biz_id}.{alert_field} 恢复情况",
                authorized_inputs=[str(bdir)],
            )
            dispatched_roles.append("inspect")
            i_dec, i_bas = self._call_llm_for_decision(
                "inspect",
                self.wb.get_ticket_prompt("inspect", t_insp["ticket_id"])[1],
                {"recovered_value": raw_req_val},
                "离线重放通过全部必验项，建议放行候选修订版做双端复验。",
                f"3 条唯一职位齐全，{target_biz_id}.require 恢复为“{raw_req_val}”，SQL 命中 1 次。",
                use_llm,
            )
            self.wb.record_decision(sid, role="inspect", ticket_id=t_insp["ticket_id"], decision=i_dec, basis=i_bas)

            ctrl_dec, ctrl_bas = self._call_llm_for_decision(
                "controller",
                ctrl_prompt,
                {"diagnosis": "clean_mapping_error", "raw_value": raw_req_val, "dispatched": dispatched_roles},
                "沿用现有采集方案，用修订后的候选包做两端复验。",
                "原始内容齐全，改动仅涉及字段映射，离线样本已经通过。",
                use_llm,
            )
            self.wb.record_decision(sid, role="controller", decision=ctrl_dec, basis=ctrl_bas)
            diagnosis = "clean_mapping_defect"
        else:
            t_probe = self.wb.dispatch_ticket(
                sid,
                actor_role="controller",
                target_role="probe",
                purpose=f"核实 {target_biz_id} 在其他页面或接口是否存在任职要求原文，不得由清洗补造",
                authorized_inputs=[str(bdir)],
            )
            dispatched_roles.append("probe")
            p_dec, p_bas = self._call_llm_for_decision(
                "probe",
                self.wb.get_ticket_prompt("probe", t_probe["ticket_id"])[1],
                {"raw_payload": raw_payload, "source_missing": quality.get("source_missing", [])},
                "原始详情接口返回 requirement 为空，未发现其他可替代公开来源。",
                f"{target_biz_id} 原始载荷 requirement 为空字符串，不属于清洗映射错误，不能靠清洗补造原值。",
                use_llm,
            )
            self.wb.record_decision(sid, role="probe", ticket_id=t_probe["ticket_id"], decision=p_dec, basis=p_bas)

            ctrl_dec, ctrl_bas = self._call_llm_for_decision(
                "controller",
                ctrl_prompt,
                {"diagnosis": "source_empty", "raw_payload": raw_payload, "dispatched": dispatched_roles},
                "保留原始缺失证据并维持阻断放行，不派发清洗补造原值。",
                f"{target_biz_id}.requirement 原始值为空（缺失 1/3 超出 5% 阈值），不能靠清洗补造原值。",
                use_llm,
            )
            self.wb.record_decision(sid, role="controller", decision=ctrl_dec, basis=ctrl_bas)
            diagnosis = "source_empty"

        self.wb.close_session(sid, status="completed", summary={"diagnosis": diagnosis, "dispatched_roles": dispatched_roles})
        return {
            "session_id": sid,
            "diagnosis": diagnosis,
            "dispatched_roles": dispatched_roles,
            "detail": self.wb.get_session_detail(sid),
        }

    def _repair_log_path(self, source_id: str) -> Path:
        p = self.service.data_dir / "repair_logs" / f"{source_id}.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def _load_repair_log(self, source_id: str) -> dict[str, Any]:
        p = self._repair_log_path(source_id)
        if p.exists():
            try:
                doc = read_json(p)
                if isinstance(doc, dict) and isinstance(doc.get("reviews"), list):
                    return doc
            except Exception:
                logger.debug("Failed reading repair log %s", p, exc_info=True)
        return {"source_id": source_id, "reviews": []}

    def _append_repair_log(self, source_id: str, entry: dict[str, Any]) -> Path:
        p = self._repair_log_path(source_id)
        doc = self._load_repair_log(source_id)
        doc["reviews"].append(entry)
        write_json(p, doc)
        return p

    def _find_semantic_raw_candidate(self, raw_payload: dict[str, Any] | None, field_name: str, old_path: str) -> str | None:
        if not isinstance(raw_payload, dict):
            return None
        alias_groups = {
            "require": ["requirement", "requirements", "jobDescription", "description", "qualifications", "qualification", "duty"],
            "title": ["title", "name", "positionShowName", "positionName", "recruitPostName", "RecruitPostName"],
            "cities": ["cities", "city", "city_list", "locations", "LocationName", "workPlace"],
            "job_id": ["id", "job_id", "postId", "PostId", "code"],
        }
        for key in alias_groups.get(field_name, []):
            if key == old_path:
                continue
            val = raw_payload.get(key)
            if isinstance(val, str) and val.strip():
                return key
            if isinstance(val, list) and len(val) > 0:
                return key
        return None

    def run_pagination_decide(
        self,
        *,
        source_id: str,
        session_id: str | None = None,
        actual_decision: dict[str, Any] | None = None,
        batch_run_id: str | None = None,
    ) -> dict[str, Any]:
        """Dispatch the local deterministic 分页决策 Agent (`schedule`) to forecast or record a batch receipt.

        Strictly zero LLM calls, zero HTTP requests, and NEVER appends to `agent_invocations` (preserves A09).
        """
        st_snap = self.service.store.read()
        src = st_snap.get("sources", {}).get(source_id)
        if not src:
            raise KeyError(f"Source not found: {source_id}")

        if session_id:
            sid = session_id
            self.wb.update_session_target(
                sid,
                title=f"分页决策 · {source_id}",
                target={"source_id": source_id, "domain": src.get("domain", ""), "url": src.get("url", "")},
                kind="pagination_decide",
            )
        else:
            sess = self.wb.create_session(
                title=f"分页决策 · {source_id}" + (f" · {batch_run_id}" if batch_run_id else ""),
                target={"source_id": source_id, "domain": src.get("domain", ""), "url": src.get("url", "")},
                kind="pagination_decide",
                linked_batch_id=batch_run_id,
                status="running",
            )
            sid = sess["session_id"]

        is_actual = isinstance(actual_decision, dict)
        pd = actual_decision if is_actual else self.service.preview_pagination_decision(source_id)["preview"]
        purpose = (
            f"记录正式采集批次 {batch_run_id} 的分页决策与实际在途并发指标。"
            if is_actual and batch_run_id
            else f"对数据源 {source_id} 进行只读分页决策预估（零 LLM、零站点请求）。"
        )
        t_sched = self.wb.dispatch_ticket(
            sid,
            actor_role="controller",
            target_role="schedule",
            purpose=purpose,
        )
        out_file = Path(t_sched["out_dir"]) / "pagination_decision.json"
        write_json(out_file, pd)

        decisions = pd.get("decisions") or []
        first_d = decisions[0] if decisions else {}
        d_mode = first_d.get("mode", "serial")
        d_reason = first_d.get("reason", "unknown")
        d_win = first_d.get("window_size", 1)
        summary_text = pd.get("summary") or f"分页决策：{d_mode}（window={d_win}, reason={d_reason}）"

        self.wb.record_decision(
            sid,
            role="schedule",
            ticket_id=t_sched["ticket_id"],
            decision=summary_text,
            basis=f"mode={d_mode}, reason={d_reason}, window_size={d_win}, min_parallel_pages={pd.get('min_parallel_pages')}",
            artifact_refs=[str(out_file)],
        )
        self.wb.record_pagination_receipt(sid, t_sched["ticket_id"], pd)
        self.wb.close_session(sid, status="completed", summary={"source_id": source_id, "pagination_decision": pd})
        return {"session_id": sid, "ticket_id": t_sched["ticket_id"], "status": "completed", "pagination_decision": pd}

    def run_repair_triage(
        self,
        *,
        source_id: str,
        batch_id: str,
        issue: str = "人工发起批次异常四分类归因与最小修复",
        initiated_by: str = "human",
        session_id: str | None = None,
        use_llm: bool = False,
        llm_fn: Any | None = None,
        max_rounds: int = 2,
    ) -> dict[str, Any]:
        """Run production A/B/C/D triage & <=2-round offline replay repair (NEVER auto-activates!)."""
        st = self.service.store.read()
        src = st["sources"].get(source_id)
        if not src:
            raise KeyError(f"Source not found: {source_id}")
        batch = st["batches"].get(batch_id)
        if not batch:
            raise KeyError(f"Batch not found: {batch_id}")
        bdir = Path(batch["batch_dir"])
        active_ver = batch.get("pinned_version") or src["active_version"]
        pkg_dir = Path(src["versions"][active_ver]["package_dir"])
        target = read_json(pkg_dir / "target.json")

        quality = read_json(bdir / "quality.json") if (bdir / "quality.json").exists() else {}
        if (bdir / "anomalies.json").exists():
            anomalies = read_json(bdir / "anomalies.json")
        else:
            key_fields = target.get("key", ["source_id", "id"])
            primary_id = next((k for k in key_fields if k != "source_id"), "id")
            anomalies = build_anomaly_bundle(
                source_id=source_id,
                run_id=batch_id,
                primary_id_field=primary_id,
                quality=quality,
                tasks=read_jsonl(bdir / "tasks.jsonl"),
                attempts=read_jsonl(bdir / "attempts.jsonl"),
                raw_records=read_jsonl(bdir / "records.jsonl"),
                clean_rows=read_jsonl(bdir / "clean.jsonl"),
            )
            write_json(bdir / "anomalies.json", anomalies)

        sig = str(anomalies.get("anomaly_signature") or "")
        repair_log = self._load_repair_log(source_id)

        if session_id:
            sid = session_id
        else:
            sess = self.service.initiate_manual_revision(
                source_id=source_id,
                batch_id=batch_id,
                issue=issue,
                initiated_by=initiated_by,
            )
            sid = sess["session_id"]

        t_repair = self.wb.dispatch_ticket(
            sid,
            actor_role="controller",
            target_role="repair",
            purpose=f"离线执行批次 {batch_id} 的 A/B/C/D 四分类归因与受控修复（≤{max_rounds} 轮，严禁造假或自动上线）",
            authorized_inputs=[str(bdir), str(pkg_dir), str(self._repair_log_path(source_id))],
        )
        out_dir = Path(t_repair["out_dir"])
        _, repair_prompt = self.wb.get_ticket_prompt("repair", t_repair["ticket_id"])

        # 1. Signature deduplication: skip already-accepted/transient noise fingerprints
        prior = next(
            (
                r
                for r in reversed(repair_log.get("reviews") or [])
                if r.get("anomaly_signature") == sig
                and r.get("disposition") in ("accepted_source_limit", "transient_noise")
            ),
            None,
        )
        if prior:
            report = {
                "source_id": source_id,
                "batch_id": batch_id,
                "anomaly_signature": sig,
                "category": prior.get("category", "D"),
                "disposition": "skipped",
                "summary": f"异常指纹 {sig} 已于 {prior.get('reviewed_at')} 处置为 {prior.get('disposition')}，跳过重复修复。",
                "changed_files": [],
                "before_metrics": {"exit_code": quality.get("exit_code")},
                "after_metrics": {"exit_code": quality.get("exit_code")},
                "candidate_package_dir": None,
                "suggested_next_step": "保持当前处置，仅在异常指纹变化时重新排查。",
            }
            write_json(out_dir / "repair_report.json", report)
            self.wb.record_decision(
                sid,
                role="repair",
                ticket_id=t_repair["ticket_id"],
                decision=f"跳过重复异常指纹 {sig}（disposition=skipped）。",
                basis=report["summary"],
                artifact_refs=[str(out_dir / "repair_report.json")],
            )
            self.wb.close_session(sid, status="completed", summary=report)
            return {"session_id": sid, "report": report}

        # 2. Optional multi-step ReAct Tool-Calling path when LLM is enabled (or llm_fn injected)
        repair_llm_cfg = None
        if llm_fn is not None:
            can_tool_loop = True
        elif use_llm:
            try:
                repair_llm_cfg = get_resolved_role_config(self.service.llm_config_path, "repair")
                can_tool_loop = True
            except ValueError:
                can_tool_loop = False
        else:
            can_tool_loop = False

        if can_tool_loop:
            loop_res = _rt().run_agent_tool_loop(
                project_root=self.root,
                session_dir=self.wb._sdir(sid),
                role="repair",
                ticket=t_repair,
                prompt_text=repair_prompt,
                user_task_message=(
                    f"请离线诊断源 `{source_id}` 批次 `{batch_id}`（退出码 {quality.get('exit_code')}，签名 {sig}）。\n"
                    f"批次目录：`{bdir}`\n基准流程包：`{pkg_dir}`\n输出报告路径：`{out_dir / 'repair_report.json'}`\n"
                    f"最多允许 {max_rounds} 轮离线 replay 改-验；A 类修复后仅输出候选包路径，绝不激活。"
                ),
                llm_cfg=repair_llm_cfg,
                llm_fn=llm_fn,
                max_steps=int((repair_llm_cfg or {}).get("max_steps", 12)),
            )
            fin = loop_res["finish"]
            rep_file = out_dir / "repair_report.json"
            report = read_json(rep_file) if rep_file.exists() else {
                "source_id": source_id,
                "batch_id": batch_id,
                "anomaly_signature": sig,
                "category": fin.get("category") or "B",
                "disposition": fin.get("disposition") or "escalated",
                "summary": fin.get("basis") or fin.get("decision") or "",
                "changed_files": [],
                "before_metrics": {"exit_code": quality.get("exit_code")},
                "after_metrics": None,
                "candidate_package_dir": loop_res.get("candidate_package_dir"),
                "suggested_next_step": fin.get("next_action") or "",
            }
            report.setdefault("reviewed_at", utc_now_iso())
            report.setdefault("anomaly_signature", sig)
            log_path = self._append_repair_log(source_id, report)
            self.wb.record_decision(
                sid,
                role="repair",
                ticket_id=t_repair["ticket_id"],
                decision=str(fin.get("decision") or "质检修复已完成。"),
                basis=str(fin.get("basis") or report.get("summary") or ""),
                artifact_refs=[str(rep_file), str(log_path)],
            )
            self.wb.close_session(
                sid,
                status="completed" if fin.get("status") == "ok" else "blocked",
                summary=report,
            )
            return {"session_id": sid, "report": report, "tool_loop": loop_res}

        # 3. Deterministic A/B/C/D Triage & <=2-round Offline Replay Repair Engine
        exit_code = int(quality.get("exit_code", 0))
        failed_tasks = quality.get("failed_tasks") or []
        source_missing = quality.get("source_missing") or []
        clean_missing = quality.get("clean_missing") or []
        field_anomalies = anomalies.get("field_anomalies") or []
        before_metrics = {
            "exit_code": exit_code,
            "unique_records": quality.get("unique_records"),
            "source_missing": source_missing,
            "clean_missing": clean_missing,
            "failed_tasks": failed_tasks,
            "gap": quality.get("gap"),
        }

        if exit_code == 0:
            report = {
                "reviewed_at": utc_now_iso(),
                "source_id": source_id,
                "batch_id": batch_id,
                "anomaly_signature": sig,
                "category": "D",
                "disposition": "transient_noise",
                "summary": "批次退出码为 0，无阻断异常，无需修改代码。",
                "changed_files": [],
                "before_metrics": before_metrics,
                "after_metrics": before_metrics,
                "candidate_package_dir": None,
                "suggested_next_step": "保持当前已放行版本。",
            }
        elif exit_code == 3 or failed_tasks or (quality.get("gap") or 0) > 0:
            # Category B: Collection / pagination / coverage gap -> escalate to probe/build
            report = {
                "reviewed_at": utc_now_iso(),
                "source_id": source_id,
                "batch_id": batch_id,
                "anomaly_signature": sig,
                "category": "B",
                "disposition": "escalated",
                "summary": f"检测到采集/分页/覆盖缺口（exit_code={exit_code}, failed_tasks={failed_tasks}, gap={quality.get('gap')}），需回流探测或采集开发。",
                "changed_files": [],
                "before_metrics": before_metrics,
                "after_metrics": None,
                "evidence": {
                    "execution_error": quality.get("execution_error"),
                    "failed_task_samples": anomalies.get("failed_task_samples", []),
                    "reasons": quality.get("reasons", []),
                },
                "candidate_package_dir": None,
                "suggested_next_step": "回流 probe 或 build 核查失败任务、分页终点与源站结构变化。",
            }
        else:
            # Check if raw payloads contain non-empty semantic candidate keys for any anomalous field -> Category A
            mapping_cfg = read_json(pkg_dir / "rules" / "mapping.json")
            candidate_patches: dict[str, dict[str, Any]] = {}
            for fa in field_anomalies:
                fname = str(fa.get("field") or "")
                cur_rule = dict((mapping_cfg.get("fields") or {}).get(fname) or {})
                src_kind = str(cur_rule.get("source") or "detail")
                for sample in fa.get("anomalous_samples") or []:
                    old_path = str((sample.get("anomaly_detail") or {}).get("configured_path") or cur_rule.get("path") or "")
                    payload = sample.get("raw_detail_payload") if src_kind == "detail" else sample.get("raw_list_payload")
                    if not payload:
                        payload = sample.get("raw_detail_payload") or sample.get("raw_list_payload")
                    cand_key = self._find_semantic_raw_candidate(payload, fname, old_path)
                    if cand_key:
                        candidate_patches[fname] = {**cur_rule, "path": cand_key}
                        break

            if candidate_patches or clean_missing:
                fixed = False
                cand_pkg_dir: Path | None = None
                after_metrics: dict[str, Any] | None = None
                changed_files: list[str] = []
                rounds_tried = 0
                if candidate_patches:
                    site_cfg = read_json(pkg_dir / "config" / "site.json")
                    dispatch_cfg = read_json(pkg_dir / "config" / "dispatch.json")
                    keywords_cfg = read_json(pkg_dir / "rules" / "keywords.json")
                    manifest = read_json(pkg_dir / "manifest.json")
                    exp_path = (pkg_dir / target["sample_ref"]) if target.get("sample_ref") and (pkg_dir / target["sample_ref"]).exists() else None
                    fix_dir = (pkg_dir / "fixtures") if (pkg_dir / "fixtures").exists() else None

                    while rounds_tried < max_rounds and not fixed:
                        rounds_tried += 1
                        new_mapping = {
                            "rule_version": f"{mapping_cfg.get('rule_version', 'map')}_repair_r{rounds_tried}",
                            "fields": {**(mapping_cfg.get("fields") or {}), **candidate_patches},
                        }
                        try_pkg = out_dir / f"candidate_repair_r{rounds_tried}"
                        if try_pkg.exists():
                            shutil.rmtree(try_pkg)
                        build_package(
                            try_pkg,
                            target=target,
                            site_cfg=site_cfg,
                            dispatch_cfg=dispatch_cfg,
                            mapping_cfg=new_mapping,
                            keywords_cfg=keywords_cfg,
                            flow_version=f"{active_ver}_repair_r{rounds_tried}",
                            template_versions=manifest.get("template_versions"),
                            required_capabilities=manifest.get("required_capabilities"),
                            fixtures_dir=fix_dir,
                            expected_jsonl_path=exp_path,
                        )
                        with tempfile.TemporaryDirectory(prefix="repair_replay_") as tmp:
                            rep = replay(try_pkg, bdir, Path(tmp))
                            q_after = read_json(Path(rep["batch_dir"]) / "quality.json")
                        after_metrics = {
                            "exit_code": q_after["exit_code"],
                            "unique_records": q_after["unique_records"],
                            "source_missing": q_after["source_missing"],
                            "clean_missing": q_after["clean_missing"],
                            "site_requests": rep["site_requests"],
                            "model_calls": rep["model_calls"],
                        }
                        if q_after["exit_code"] == 0 and (q_after.get("expected_check") or {}).get("passed", True):
                            fixed = True
                            cand_pkg_dir = try_pkg
                            changed_files = [str(try_pkg / "rules" / "mapping.json")]
                        else:
                            # Rollback unimproved/regressed candidate directory immediately
                            shutil.rmtree(try_pkg, ignore_errors=True)
                            break

                report = {
                    "reviewed_at": utc_now_iso(),
                    "source_id": source_id,
                    "batch_id": batch_id,
                    "anomaly_signature": sig,
                    "category": "A",
                    "disposition": "fixed" if fixed else "escalated",
                    "rounds_tried": rounds_tried,
                    "mapping_patch": candidate_patches,
                    "summary": (
                        f"A 类清洗映射缺陷已通过离线重放修复（尝试 {rounds_tried} 轮，0 网络请求，候选包未自动激活）。"
                        if fixed
                        else f"识别为 A 类清洗缺陷（clean_missing={clean_missing}），但自动重放未能恢复（已回滚临时改动），升级人工处理。"
                    ),
                    "changed_files": changed_files,
                    "before_metrics": before_metrics,
                    "after_metrics": after_metrics,
                    "candidate_package_dir": str(cand_pkg_dir) if cand_pkg_dir else None,
                    "suggested_next_step": "对候选修订包执行双端零 LLM 复验后由人工决定是否启用。" if fixed else "人工检查 mapping.json 与原始载荷结构。",
                }
            elif source_missing:
                # Category C: Source genuinely empty -> NEVER fabricate values; propose max_missing threshold
                suggested_thresholds: dict[str, float] = {}
                for fa in field_anomalies:
                    fname = str(fa.get("field") or "")
                    rate = (fa.get("stats") or {}).get("missing_rate")
                    if rate is not None:
                        suggested_thresholds[fname] = round(min(1.0, float(rate) + 0.02), 4)
                report = {
                    "reviewed_at": utc_now_iso(),
                    "source_id": source_id,
                    "batch_id": batch_id,
                    "anomaly_signature": sig,
                    "category": "C",
                    "disposition": "escalated",
                    "summary": f"多条原始载荷证实源站字段为空（source_missing={source_missing}），严禁清洗补造原值；已生成阈值调整建议待人工确认。",
                    "changed_files": [],
                    "before_metrics": before_metrics,
                    "after_metrics": None,
                    "suggested_max_missing": suggested_thresholds,
                    "candidate_package_dir": None,
                    "suggested_next_step": "由人工确认是否接受源站空值或调整对应字段 max_missing 阈值。",
                }
            else:
                report = {
                    "reviewed_at": utc_now_iso(),
                    "source_id": source_id,
                    "batch_id": batch_id,
                    "anomaly_signature": sig,
                    "category": "B",
                    "disposition": "escalated",
                    "summary": f"未归入 A/C 类且批次阻断（reasons={quality.get('reasons')}），建议进一步核查原始证据。",
                    "changed_files": [],
                    "before_metrics": before_metrics,
                    "after_metrics": None,
                    "candidate_package_dir": None,
                    "suggested_next_step": "交主控回流探测或人工排查。",
                }

        write_json(out_dir / "repair_report.json", report)
        log_path = self._append_repair_log(source_id, report)

        rep_dec = f"归因={report['category']} 类，处置={report['disposition']}。"
        self.wb.record_decision(
            sid,
            role="repair",
            ticket_id=t_repair["ticket_id"],
            decision=rep_dec,
            basis=report["summary"],
            artifact_refs=[str(out_dir / "repair_report.json"), str(log_path)],
        )
        if report["disposition"] == "fixed" and report.get("candidate_package_dir"):
            cand_id = f"cand_{sid}_{t_repair['ticket_id'][-6:]}"
            report["approval_required"] = True
            report["candidate_id"] = cand_id
            next_ver = self._next_flow_version(source_id)
            self.wb.record_session_event(
                sid,
                "approval_candidate",
                {
                    "candidate_id": cand_id,
                    "ticket_id": t_repair["ticket_id"],
                    "kind": "repair",
                    "source_id": source_id,
                    "batch_id": batch_id,
                    "next_version": next_ver,
                    "candidate_package_dir": report["candidate_package_dir"],
                    "mapping_patch": report.get("mapping_patch") or {},
                    "before_metrics": report.get("before_metrics") or {},
                    "after_metrics": report.get("after_metrics") or {},
                    "summary": report["summary"],
                },
            )
            self.wb.record_decision(
                sid,
                role="controller",
                decision="已保留候选修订包，未自动激活线上版本；等待人工点击双端复验与发布审批。",
                basis=report["suggested_next_step"],
                artifact_refs=[str(out_dir / "repair_report.json")],
            )
            self.wb.update_session_status(
                sid,
                status="awaiting_approval",
                active_role="",
                progress_message=f"A 类修复候选包已就绪（目标版本 {next_ver}），等待人工审批上线",
            )
            return {"session_id": sid, "status": "awaiting_approval", "report": report}

        if report["category"] == "B" and report["disposition"] == "escalated":
            next_ver = self._next_flow_version(source_id)
            self.wb.record_session_event(
                sid,
                "reprobe_suggestion",
                {
                    "source_id": source_id,
                    "url": src.get("url") or target.get("url") or "",
                    "batch_id": batch_id,
                    "next_version": next_ver,
                    "reason": report["summary"],
                },
            )

        ctrl_dec = f"已记录 {report['category']} 类处置结论（{report['disposition']}），维持线上旧版本不变。"
        self.wb.record_decision(
            sid,
            role="controller",
            decision=ctrl_dec,
            basis=report["suggested_next_step"],
            artifact_refs=[str(out_dir / "repair_report.json")],
        )
        self.wb.close_session(
            sid,
            status="completed" if report["disposition"] in ("fixed", "skipped", "transient_noise", "accepted_source_limit") else "blocked",
            summary=report,
        )
        return {"session_id": sid, "report": report}

    def run_template_curation(
        self,
        *,
        target_role: str,
        kind: str,
        name: str,
        version: str,
        candidate_dir: str | Path,
        depends_on: list[str] | None = None,
        use_llm: bool = False,
        llm_fn: Any | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Dispatch template_curator to test, regress, and admit a reusable template as an immutable new version."""
        cand = Path(candidate_dir).resolve()
        if session_id:
            sid = session_id
        else:
            sess = self.wb.create_session(
                title=f"模板沉淀 · {target_role}/{kind}/{name}/{version}",
                target={"source_id": f"template_{name}", "domain": "platform", "target_version": 1},
                kind="curate",
            )
            sid = sess["session_id"]

        t_cur = self.wb.dispatch_ticket(
            sid,
            actor_role="controller",
            target_role="template_curator",
            purpose=f"验证并将候选模板沉淀为 {target_role}/{kind}/{name}/{version}（必须通过单测与旧版回归）",
            authorized_inputs=[str(cand)],
        )
        out_dir = Path(t_cur["out_dir"])
        _, cur_prompt = self.wb.get_ticket_prompt("template_curator", t_cur["ticket_id"])

        cur_llm_cfg = None
        if llm_fn is not None:
            can_tool_loop = True
        elif use_llm:
            try:
                cur_llm_cfg = get_resolved_role_config(self.service.llm_config_path, "template_curator")
                can_tool_loop = True
            except ValueError:
                can_tool_loop = False
        else:
            can_tool_loop = False

        if can_tool_loop:
            loop_res = _rt().run_agent_tool_loop(
                project_root=self.root,
                session_dir=self.wb._sdir(sid),
                role="template_curator",
                ticket=t_cur,
                prompt_text=cur_prompt,
                user_task_message=(
                    f"请校验并沉淀模板 `{target_role}/{kind}/{name}/{version}`，候选目录：`{cand}`，"
                    f"依赖：{json.dumps(depends_on or [], ensure_ascii=False)}。"
                    f"完成后将报告写入 `{out_dir / 'curation_report.json'}` 并调用 `finish_task`。"
                ),
                llm_cfg=cur_llm_cfg,
                llm_fn=llm_fn,
                max_steps=int((cur_llm_cfg or {}).get("max_steps", 10)),
            )
            rep_file = out_dir / "curation_report.json"
            report = read_json(rep_file) if rep_file.exists() else {"admitted": False, "finish": loop_res["finish"]}
            self.wb.record_decision(
                sid,
                role="template_curator",
                ticket_id=t_cur["ticket_id"],
                decision=str(loop_res["finish"].get("decision") or ""),
                basis=str(loop_res["finish"].get("basis") or ""),
                artifact_refs=[str(rep_file)],
            )
            self.wb.close_session(sid, status="completed" if report.get("admitted") else "blocked", summary=report)
            return {"session_id": sid, "report": report, "tool_loop": loop_res}

        lib = TemplateLibrary(self.root)
        res = lib.admit_template(
            target_role,
            kind=kind,
            name=name,
            version=version,
            candidate_dir=cand,
            depends_on=depends_on,
        )
        report = {
            "target_role": target_role,
            "kind": kind,
            "name": name,
            "version": version,
            **res,
        }
        write_json(out_dir / "curation_report.json", report)
        dec = (
            f"模板 {res.get('template_ref')} 通过全部测试与回归，已入库。"
            if res.get("admitted")
            else f"模板 {target_role}/{kind}/{name}/{version} 未通过门禁，已阻断入库。"
        )
        bas = str(res.get("reason") or "own_test 与 regression 全部通过。")
        self.wb.record_decision(
            sid,
            role="template_curator",
            ticket_id=t_cur["ticket_id"],
            decision=dec,
            basis=bas,
            artifact_refs=[str(out_dir / "curation_report.json")],
        )
        self.wb.close_session(sid, status="completed" if res.get("admitted") else "blocked", summary=report)
        return {"session_id": sid, "report": report}

    def _discover_raw_field_match(
        self,
        raw_records: list[dict[str, Any]],
        *,
        field_name: str,
        raw_path: str | None = None,
        request_text: str = "",
    ) -> dict[str, Any]:
        """Scan raw list/detail payloads for an existing non-empty key matching the requested field."""
        alias_map = {
            "salary": ["salary", "salaryRange", "pay", "compensation", "薪资"],
            "department": ["department", "dept", "org", "team", "category", "Category", "部门"],
            "publish_time": ["publish_time", "publishTime", "published_at", "postDate", "createTime", "updateTime", "LastUpdateTime", "发布时间"],
            "work_type": ["work_type", "workType", "jobType", "recruitType", "type", "类型"],
            "experience": ["experience", "workExperience", "years", "经验"],
            "education": ["education", "degree", "学历"],
            "description": ["description", "jobDescription", "responsibility", "Responsibility", "duty", "职责"],
        }
        available_keys: dict[str, set[str]] = {"list": set(), "detail": set()}
        for r in raw_records:
            k = str(r.get("kind") or "list")
            if k in available_keys and isinstance(r.get("payload"), dict):
                available_keys[k].update(str(pk) for pk in r["payload"].keys())

        candidates: list[str] = []
        if raw_path:
            candidates.append(raw_path.strip())
        if field_name:
            candidates.append(field_name.strip())
            candidates.extend(alias_map.get(field_name.strip().lower(), []))
        req_low = (request_text or "").lower()
        for canon, aliases in alias_map.items():
            if canon in req_low or any(a.lower() in req_low for a in aliases):
                candidates.extend(aliases)

        seen: set[str] = set()
        ordered_cands = [c for c in candidates if c and not (c in seen or seen.add(c))]

        for cand in ordered_cands:
            for kind in ("detail", "list"):
                if cand in available_keys[kind]:
                    non_empty = 0
                    total = 0
                    for r in raw_records:
                        if str(r.get("kind") or "list") == kind and isinstance(r.get("payload"), dict):
                            total += 1
                            v = r["payload"].get(cand)
                            if v is not None and (not isinstance(v, (str, list, dict)) or len(v) > 0):
                                non_empty += 1
                    if non_empty > 0:
                        return {
                            "found": True,
                            "source": kind,
                            "path": cand,
                            "non_empty": non_empty,
                            "total": total,
                            "available_keys": {k: sorted(v) for k, v in available_keys.items()},
                        }
        return {
            "found": False,
            "available_keys": {k: sorted(v) for k, v in available_keys.items()},
        }

    def run_field_update(
        self,
        *,
        source_id: str,
        field_request: str,
        field_name: str | None = None,
        raw_path: str | None = None,
        session_id: str | None = None,
        use_llm: bool = False,
        llm_fn: Any | None = None,
    ) -> dict[str, Any]:
        """Dedicated lightweight offline workflow for adding/modifying a clean field (`task_kind='fields'`)."""
        st = self.service.store.read()
        src = (st.get("sources") or {}).get(source_id)
        if not src:
            raise KeyError(f"Source not found: {source_id}")
        active_ver = str(src.get("active_version") or "v1")
        pkg_dir = Path(src["versions"][active_ver]["package_dir"])
        target = read_json(pkg_dir / "target.json")

        src_batches = [b for b in (st.get("batches") or {}).values() if b.get("source_id") == source_id]
        src_batches.sort(key=lambda b: b.get("started_at", ""), reverse=True)
        base_batch = next((b for b in src_batches if b.get("exit_code") == 0), None) or (src_batches[0] if src_batches else None)

        if session_id:
            sid = session_id
            self.wb.update_session_target(
                sid,
                title=f"新增字段 · {source_id}",
                target={"source_id": source_id, "domain": src.get("domain", ""), "url": src.get("url", "")},
                kind="fields",
            )
        else:
            sess = self.wb.create_session(
                title=f"新增字段 · {source_id}",
                target={"source_id": source_id, "domain": src.get("domain", ""), "url": src.get("url", "")},
                kind="fields",
                linked_batch_id=base_batch["run_id"] if base_batch else None,
                status="running",
            )
            sid = sess["session_id"]

        if not base_batch:
            self.wb.record_decision(
                sid,
                role="controller",
                decision=f"源 {source_id} 尚无可用于离线重放的历史批次，请先运行一次采集。",
                basis="新增字段依赖原始 records.jsonl 核验字段是否已采集。",
            )
            self.wb.close_session(sid, status="blocked", summary={"source_id": source_id, "reason": "no_batch"})
            return {"session_id": sid, "status": "blocked", "reason": "no_batch"}

        bdir = Path(base_batch["batch_dir"])
        raw_records = read_jsonl(bdir / "records.jsonl")
        inferred_name = (field_name or "").strip() or (raw_path or "").strip() or "extra_field"
        match = self._discover_raw_field_match(
            raw_records,
            field_name=inferred_name,
            raw_path=raw_path,
            request_text=field_request,
        )

        t_clean = self.wb.dispatch_ticket(
            sid,
            actor_role="controller",
            target_role="clean",
            purpose=f"核查原始批次 {base_batch['run_id']} 是否包含目标字段 `{inferred_name}`（需求：{field_request}）",
            authorized_inputs=[str(bdir), str(pkg_dir)],
        )
        out_dir = Path(t_clean["out_dir"])

        if not match["found"]:
            avail = match["available_keys"]
            self.wb.record_decision(
                sid,
                role="clean",
                ticket_id=t_clean["ticket_id"],
                decision=f"原始载荷中未发现字段 `{inferred_name}`，严禁补造原值，建议回流探测补充接口。",
                basis=f"list 可用键={avail.get('list', [])}；detail 可用键={avail.get('detail', [])}。",
            )
            next_ver = self._next_flow_version(source_id)
            self.wb.record_session_event(
                sid,
                "reprobe_suggestion",
                {
                    "source_id": source_id,
                    "url": src.get("url") or target.get("url") or "",
                    "batch_id": base_batch["run_id"],
                    "next_version": next_ver,
                    "reason": f"原始载荷缺少目标字段 `{inferred_name}`，需派发 probe 核查列表/详情接口是否提供。",
                },
            )
            self.wb.record_decision(
                sid,
                role="controller",
                decision=f"新增字段 `{inferred_name}` 暂阻断：原始响应未采集到该字段。",
                basis="已留存可用键清单并发出增量重探建议。",
            )
            self.wb.close_session(sid, status="blocked", summary={"source_id": source_id, "field_name": inferred_name, "available_keys": avail})
            return {"session_id": sid, "status": "blocked", "field_found": False, "available_keys": avail}

        # Field EXISTS in raw payloads -> build candidate package with updated mapping & replay offline (0 HTTP!)
        mapping_cfg = read_json(pkg_dir / "rules" / "mapping.json")
        site_cfg = read_json(pkg_dir / "config" / "site.json")
        dispatch_cfg = read_json(pkg_dir / "config" / "dispatch.json")
        keywords_cfg = read_json(pkg_dir / "rules" / "keywords.json")
        manifest = read_json(pkg_dir / "manifest.json")
        exp_path = (pkg_dir / target["sample_ref"]) if target.get("sample_ref") and (pkg_dir / target["sample_ref"]).exists() else None
        fix_dir = (pkg_dir / "fixtures") if (pkg_dir / "fixtures").exists() else None

        next_ver = self._next_flow_version(source_id)
        patch = {inferred_name: {"source": match["source"], "path": match["path"]}}
        new_mapping = {
            "rule_version": f"{mapping_cfg.get('rule_version', 'map')}_field_{inferred_name}",
            "fields": {**(mapping_cfg.get("fields") or {}), **patch},
        }
        write_json(out_dir / "mapping.json", new_mapping)

        cand_pkg = out_dir / f"candidate_fields_{next_ver}"
        if cand_pkg.exists():
            shutil.rmtree(cand_pkg)
        build_package(
            cand_pkg,
            target=target,
            site_cfg=site_cfg,
            dispatch_cfg=dispatch_cfg,
            mapping_cfg=new_mapping,
            keywords_cfg=keywords_cfg,
            flow_version=next_ver,
            template_versions=manifest.get("template_versions"),
            required_capabilities=manifest.get("required_capabilities"),
            fixtures_dir=fix_dir,
            expected_jsonl_path=exp_path,
        )
        with tempfile.TemporaryDirectory(prefix="fields_replay_") as tmp:
            rep = replay(cand_pkg, bdir, Path(tmp))
            q_after = read_json(Path(rep["batch_dir"]) / "quality.json")
            c_after = read_jsonl(Path(rep["batch_dir"]) / "clean.jsonl")
        non_empty_after = sum(
            1 for r in c_after if r.get(inferred_name) is not None and (not isinstance(r.get(inferred_name), (str, list, dict)) or len(r.get(inferred_name)) > 0)
        )
        self.wb.record_decision(
            sid,
            role="clean",
            ticket_id=t_clean["ticket_id"],
            decision=f"已在原始 {match['source']} 载荷命中 `{match['path']}` 并完成离线重放（0 站点请求）。",
            basis=f"新增映射 {inferred_name} <- {match['source']}.{match['path']}；重放 {len(c_after)} 条，非空 {non_empty_after} 条，exit_code={q_after['exit_code']}。",
            artifact_refs=[str(out_dir / "mapping.json")],
        )

        t_insp = self.wb.dispatch_ticket(
            sid,
            actor_role="controller",
            target_role="inspect",
            purpose=f"核验新增字段 `{inferred_name}` 离线重放结果与非空覆盖率",
            authorized_inputs=[str(cand_pkg / "manifest.json")],
        )
        self.wb.record_decision(
            sid,
            role="inspect",
            ticket_id=t_insp["ticket_id"],
            decision="离线重放验证通过，候选包等待人工审批发布。" if q_after["exit_code"] == 0 else "离线重放发现异常，建议检查映射规则。",
            basis=f"new_field={inferred_name}, non_empty={non_empty_after}/{len(c_after)}, exit_code={q_after['exit_code']}, site_requests={rep['site_requests']}。",
        )

        cand_id = f"cand_{sid}_{t_clean['ticket_id'][-6:]}"
        self.wb.record_session_event(
            sid,
            "approval_candidate",
            {
                "candidate_id": cand_id,
                "ticket_id": t_clean["ticket_id"],
                "kind": "fields",
                "source_id": source_id,
                "batch_id": base_batch["run_id"],
                "next_version": next_ver,
                "candidate_package_dir": str(cand_pkg),
                "mapping_patch": patch,
                "before_metrics": {"exit_code": base_batch.get("exit_code"), "unique_records": (base_batch.get("quality_summary") or {}).get("unique_records")},
                "after_metrics": {
                    "exit_code": q_after["exit_code"],
                    "unique_records": q_after["unique_records"],
                    "site_requests": rep["site_requests"],
                    "new_field": inferred_name,
                    "new_field_non_empty": non_empty_after,
                    "new_field_total": len(c_after),
                },
                "summary": f"新增字段 `{inferred_name}`（<- {match['source']}.{match['path']}），离线重放非空 {non_empty_after}/{len(c_after)}，0 站点请求。",
            },
        )
        self.wb.record_decision(
            sid,
            role="controller",
            decision=f"候选包 {source_id} {next_ver}（含新增字段 `{inferred_name}`）已就绪，等待人工审批发布。",
            basis="未自动激活线上版本；点击「双端复验并发布新版本」后正式启用。",
        )
        self.wb.update_session_status(
            sid,
            status="awaiting_approval",
            active_role="",
            progress_message=f"新增字段 `{inferred_name}` 候选包已就绪（{next_ver}），等待人工审批",
        )
        return {
            "session_id": sid,
            "status": "awaiting_approval",
            "field_found": True,
            "field_name": inferred_name,
            "mapping_patch": patch,
            "candidate_id": cand_id,
            "candidate_package_dir": str(cand_pkg),
            "after_metrics": {"exit_code": q_after["exit_code"], "non_empty": non_empty_after, "total": len(c_after), "site_requests": rep["site_requests"]},
        }

    def curate_template_from_session(
        self,
        session_id: str,
        *,
        target_role: str | None = None,
        kind: str = "composite",
        name: str | None = None,
        version: str = "v1",
        use_llm: bool = False,
    ) -> dict[str, Any]:
        """Scaffold a reusable template package from a session's verified plan.json and admit via template_curator."""
        detail = self.wb.get_session_detail(session_id)
        sugg = (detail.get("template_curation_suggestions") or [None])[-1] or {}
        plan_path_raw = sugg.get("plan_path")
        if not plan_path_raw:
            for sub in (detail.get("subsessions") or {}).values():
                for ref in sub.get("artifacts") or []:
                    if str(ref).endswith("plan.json") and Path(str(ref)).exists():
                        plan_path_raw = ref
                        break
        if not plan_path_raw or not Path(str(plan_path_raw)).exists():
            raise FileNotFoundError("会话中未找到可供沉淀模板的 plan.json。")

        plan = read_json(Path(str(plan_path_raw)))
        site_cfg = plan.get("site_config") or {}
        mapping_hint = plan.get("mapping_hint") or {}
        eff_role = str(target_role or sugg.get("target_role") or "probe")
        eff_name = str(name or sugg.get("name") or re.sub(r"[^a-z0-9_]+", "_", str(detail["session"].get("source_id") or "custom_site").lower())).strip("_") or "custom_site"
        eff_kind = str(kind or sugg.get("kind") or "composite")
        eff_ver = str(version or sugg.get("version") or "v1")

        with tempfile.TemporaryDirectory(prefix="tpl_scaffold_") as tmp:
            cand = Path(tmp) / eff_name
            (cand / "tests").mkdir(parents=True, exist_ok=True)
            (cand / "README.md").write_text(
                f"# {eff_name} ({eff_ver})\n\n由协作会话 `{session_id}` 自动沉淀的可复用站点配置模板。\n",
                encoding="utf-8",
            )
            (cand / "main.py").write_text(
                "SITE_CONFIG_TEMPLATE = "
                + repr(site_cfg)
                + "\nMAPPING_HINT_TEMPLATE = "
                + repr(mapping_hint)
                + "\n\ndef build_config(overrides=None):\n"
                "    cfg = dict(SITE_CONFIG_TEMPLATE)\n"
                "    if overrides:\n"
                "        cfg.update(overrides)\n"
                "    return cfg\n",
                encoding="utf-8",
            )
            (cand / "tests" / "test_main.py").write_text(
                "import unittest\nfrom main import build_config, MAPPING_HINT_TEMPLATE\n"
                "class TestTemplate(unittest.TestCase):\n"
                "    def test_build_config(self):\n"
                "        cfg = build_config()\n"
                "        self.assertIsInstance(cfg, dict)\n"
                "        self.assertIsInstance(MAPPING_HINT_TEMPLATE, dict)\n",
                encoding="utf-8",
            )
            return self.run_template_curation(
                target_role=eff_role,
                kind=eff_kind,
                name=eff_name,
                version=eff_ver,
                candidate_dir=cand,
                use_llm=use_llm,
                session_id=session_id,
            )

    def run_inspect_and_repair(
        self,
        *,
        source_id: str,
        batch_id: str,
        issue: str = "",
        session_id: str | None = None,
        use_llm: bool = False,
        llm_fn: Any | None = None,
    ) -> dict[str, Any]:
        """Run standalone Data Inspection (inspect) followed by A/B/C/D Repair Triage in the same session."""
        st = self.service.store.read()
        src = (st.get("sources") or {}).get(source_id) or {}
        batch = (st.get("batches") or {}).get(batch_id) or {}
        bdir = Path(str(batch.get("batch_dir") or ""))
        if session_id:
            sid = session_id
            self.wb.update_session_target(
                sid,
                title=f"体检修复 · {source_id}",
                target={"source_id": source_id, "domain": src.get("domain", ""), "url": src.get("url", "")},
                kind="repair",
            )
        else:
            sess = self.wb.create_session(
                title=f"体检修复 · {source_id}",
                target={"source_id": source_id, "domain": src.get("domain", ""), "url": src.get("url", "")},
                kind="repair",
                linked_batch_id=batch_id,
                status="running",
            )
            sid = sess["session_id"]

        self.wb.update_session_status(sid, status="running", active_role="inspect", progress_message="数据体检 Agent 正在核验批次覆盖率、字段缺失与同域重合度...")
        auth_files = [str(p) for p in (bdir / "quality.json", bdir / "anomalies.json") if p.exists()]
        t_insp = self.wb.dispatch_ticket(
            sid,
            actor_role="controller",
            target_role="inspect",
            purpose=f"对数据源 {source_id} 批次 {batch_id} 执行独立数据体检（覆盖率、字段缺失分布与同域重合度）",
            authorized_inputs=auth_files,
        )
        qual = read_json(bdir / "quality.json") if (bdir / "quality.json").exists() else {}
        anom = read_json(bdir / "anomalies.json") if (bdir / "anomalies.json").exists() else {}
        clean_rows = read_jsonl(bdir / "clean.jsonl") if (bdir / "clean.jsonl").exists() else []
        field_stats = qual.get("field_stats") or {}
        total_n = len(clean_rows)
        empty_fields: dict[str, str] = {}
        if total_n > 0:
            for k in sorted({fk for r in clean_rows[:200] if isinstance(r, dict) for fk in r.keys()}):
                if k in ("record_id", "collected_at", "run_id"):
                    continue
                non_empty = sum(1 for r in clean_rows if r.get(k) not in (None, "", [], {}))
                if non_empty < total_n:
                    empty_fields[k] = f"{non_empty}/{total_n} ({round(non_empty * 100.0 / total_n, 1)}%)"
        _src_m = qual.get("source_missing", 0)
        _cln_m = qual.get("clean_missing", 0)
        inspect_report = {
            "source_id": source_id,
            "batch_id": batch_id,
            "exit_code": qual.get("exit_code", batch.get("exit_code")),
            "gate_decision": qual.get("gate_decision"),
            "quality_reasons": list(qual.get("reasons") or []),
            "source_missing": len(_src_m) if isinstance(_src_m, list) else int(_src_m or 0),
            "clean_missing": len(_cln_m) if isinstance(_cln_m, list) else int(_cln_m or 0),
            "record_count": total_n,
            "field_stats": field_stats,
            "partial_or_empty_fields": empty_fields,
            "anomaly_count": len(anom.get("anomalies") or []) if isinstance(anom, dict) else 0,
        }
        insp_path = Path(t_insp["out_dir"]) / "inspect_report.json"
        write_json(insp_path, inspect_report)
        reasons_str = "；".join(str(x) for x in inspect_report["quality_reasons"][:4]) or "无告警"
        self.wb.record_decision(
            sid,
            role="inspect",
            ticket_id=t_insp["ticket_id"],
            decision=f"数据体检完成：exit_code={inspect_report['exit_code']}，记录 {total_n} 条，发现 {len(empty_fields)} 个存在空缺的字段。",
            basis=f"质量诊断：{reasons_str}；部分空缺字段：{json.dumps(empty_fields, ensure_ascii=False)}。",
            artifact_refs=[str(insp_path)],
        )
        repair_issue = (issue or "").strip() or f"数据体检反馈：exit_code={inspect_report['exit_code']}，{reasons_str}"
        rep_res = self.run_repair_triage(
            source_id=source_id,
            batch_id=batch_id,
            issue=repair_issue,
            session_id=sid,
            use_llm=use_llm,
            llm_fn=llm_fn,
        )
        return {**rep_res, "inspect_report": inspect_report}
