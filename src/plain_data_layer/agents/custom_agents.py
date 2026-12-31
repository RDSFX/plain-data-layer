"""User-defined custom/personalized agent registry with preset templates and safe tool profiles."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

from ..runner.utils import read_json, utc_now_iso, write_json
from .config import AGENT_ROLES

ROLE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
RESERVED_ROLE_IDS = set(AGENT_ROLES) | {"_shared", "designer", "all", "system"}

TOOL_PROFILES: dict[str, dict[str, Any]] = {
    "readonly_data": {
        "label": "只读数据分析",
        "description": "可读取授权批次质量报告、原始记录与清洗明细，执行洞察/合规审查，不可修改或发起网络请求。",
        "tools": ["inspect_batch_anomalies", "inspect_record_raw", "query_source_records"],
    },
    "web_probe": {
        "label": "定制站点探测",
        "description": "可发起受控 HTTP GET/POST 探测并验证两页不重复，适用于定制站点结构分析。",
        "tools": ["http_probe", "verify_two_pages"],
    },
    "clean_replay": {
        "label": "清洗与离线重放",
        "description": "可检查异常样本并在零网络请求下执行离线重放校验。",
        "tools": ["inspect_batch_anomalies", "inspect_record_raw", "run_offline_replay"],
    },
    "minimal": {
        "label": "纯文档 / 基础沙箱",
        "description": "仅开放工单目录读写与模板检索工具，最小权限。",
        "tools": [],
    },
}

HOOK_STAGES: dict[str, str] = {
    "manual": "仅手动派发（协作台 / API）",
    "post_inspect": "新源接入验收后附加复核",
}

CUSTOM_AGENT_PRESETS: list[dict[str, Any]] = [
    {
        "preset_id": "salary_insight",
        "role_id": "salary_insight",
        "name": "薪资与技能洞察 Agent",
        "short_label": "洞察",
        "description": "对指定数据源的最新批次做字段分布、城市分布与高频关键词洞察摘要。",
        "tool_profile": "readonly_data",
        "hook_stage": "manual",
        "execution_mode": "llm",
        "inherit_llm_from": "controller",
        "system_prompt": (
            "# 薪资与技能洞察 Agent\n\n"
            "你是专注于招聘/业务数据洞察分析的个性化专职 Agent。\n"
            "1. 仅基于授权批次中的真实 `quality.json` 与 `clean.jsonl` 样本进行分析，严禁编造数字。\n"
            "2. 使用 `query_source_records` 读取样本与字段覆盖率，输出结构化洞察到工单 `out/result.json`。\n"
            "3. 完成后调用 `finish_task(status='ok', decision=..., basis=...)` 汇报关键发现与证据。\n"
        ),
    },
    {
        "preset_id": "compliance_reviewer",
        "role_id": "compliance_reviewer",
        "name": "数据合规审查 Agent",
        "short_label": "合规",
        "description": "在新源接入验收后或手动触发时，复核隐私字段（手机号/邮箱/身份证等）暴露风险。",
        "tool_profile": "readonly_data",
        "hook_stage": "post_inspect",
        "execution_mode": "llm",
        "inherit_llm_from": "controller",
        "system_prompt": (
            "# 数据合规审查 Agent\n\n"
            "你是数据合规与隐私审查专职 Agent。\n"
            "1. 抽检授权批次样本，核查是否存在手机号、个人邮箱、证件号或敏感信息泄露风险。\n"
            "2. 将审查结果（risk_level / findings / recommendations）写入工单 `out/result.json`。\n"
            "3. 完成后调用 `finish_task` 提交清晰结论。\n"
        ),
    },
    {
        "preset_id": "field_auditor",
        "role_id": "field_auditor",
        "name": "业务字段专项巡检 Agent",
        "short_label": "巡检",
        "description": "针对关键业务字段进行专项离线核查与重放校验，不访问目标站点。",
        "tool_profile": "clean_replay",
        "hook_stage": "manual",
        "execution_mode": "local",
        "inherit_llm_from": "controller",
        "system_prompt": (
            "# 业务字段专项巡检 Agent\n\n"
            "你负责对指定数据源的关键字段完整性、空值比例与异常记录进行专项巡检。\n"
            "严禁补造源站缺失原值，仅基于原始与清洗数据如实汇报。\n"
        ),
    },
]


class CustomAgentRegistry:
    """Manages user-defined agents persisted in `config/agents/custom_agents.json`."""

    def __init__(self, project_root: str | Path) -> None:
        self.root = Path(project_root).resolve()
        self.config_file = self.root / "config" / "agents" / "custom_agents.json"
        self.agents_dir = self.root / "agents"

    def _load_doc(self) -> dict[str, Any]:
        if not self.config_file.exists():
            return {"agents": []}
        try:
            doc = read_json(self.config_file)
            if isinstance(doc, dict) and isinstance(doc.get("agents"), list):
                return doc
        except Exception:
            pass
        return {"agents": []}

    def _save_doc(self, doc: dict[str, Any]) -> None:
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        write_json(self.config_file, doc)

    def list_agents(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        items = list(self._load_doc().get("agents") or [])
        if enabled_only:
            items = [a for a in items if a.get("enabled", True)]
        return items

    def role_ids(self) -> list[str]:
        return [str(a["role_id"]) for a in self.list_agents() if a.get("role_id")]

    def is_custom_role(self, role_id: str) -> bool:
        return any(a.get("role_id") == role_id for a in self.list_agents())

    def get_agent(self, role_id: str) -> dict[str, Any] | None:
        for a in self.list_agents():
            if a.get("role_id") == role_id:
                return dict(a)
        return None

    def _validate_role_id(self, role_id: str) -> str:
        rid = str(role_id or "").strip().lower()
        if not ROLE_ID_RE.match(rid):
            raise ValueError(f"role_id '{rid}' 非法：仅允许小写字母开头，2-32 位小写字母/数字/下划线。")
        if rid in RESERVED_ROLE_IDS:
            raise ValueError(f"role_id '{rid}' 与内置保留角色冲突，请换一个标识。")
        return rid

    def _bootstrap_agent_dir(self, role_id: str, system_prompt: str) -> None:
        rdir = self.agents_dir / role_id
        (rdir / "work").mkdir(parents=True, exist_ok=True)
        (rdir / "templates").mkdir(parents=True, exist_ok=True)
        pfile = rdir / "system_prompt.md"
        pfile.write_text(system_prompt.strip() + "\n", encoding="utf-8")
        # Initialize prompt_versions/v1.md via PromptManager semantics
        from .prompts import PromptManager

        pm = PromptManager(self.root)
        pm._ensure_meta(role_id)

    def create_agent(
        self,
        *,
        role_id: str,
        name: str,
        short_label: str = "",
        description: str = "",
        tool_profile: str = "readonly_data",
        hook_stage: str = "manual",
        execution_mode: str = "llm",
        inherit_llm_from: str = "controller",
        system_prompt: str = "",
        enabled: bool = True,
    ) -> dict[str, Any]:
        rid = self._validate_role_id(role_id)
        doc = self._load_doc()
        if any(a.get("role_id") == rid for a in doc["agents"]):
            raise ValueError(f"自定义 Agent '{rid}' 已存在。")
        if tool_profile not in TOOL_PROFILES:
            raise ValueError(f"未知 tool_profile '{tool_profile}'，可选：{sorted(TOOL_PROFILES)}")
        if hook_stage not in HOOK_STAGES:
            raise ValueError(f"未知 hook_stage '{hook_stage}'，可选：{sorted(HOOK_STAGES)}")
        exec_mode = "local" if str(execution_mode).strip() == "local" else "llm"
        disp_name = str(name or "").strip() or rid
        slabel = str(short_label or "").strip()[:4] or disp_name[:2]
        prompt_text = str(system_prompt or "").strip() or f"# {disp_name}\n\n{description or '个性化专职 Agent。'}\n"
        now = utc_now_iso()

        entry = {
            "role_id": rid,
            "name": disp_name,
            "short_label": slabel,
            "description": str(description or "").strip(),
            "tool_profile": tool_profile,
            "hook_stage": hook_stage,
            "execution_mode": exec_mode,
            "inherit_llm_from": str(inherit_llm_from or "controller").strip() or "controller",
            "enabled": bool(enabled),
            "custom": True,
            "created_at": now,
            "updated_at": now,
        }
        doc["agents"].append(entry)
        self._save_doc(doc)
        self._bootstrap_agent_dir(rid, prompt_text)
        return {**entry, "system_prompt": prompt_text}

    def update_agent(self, role_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        rid = str(role_id or "").strip().lower()
        if rid in RESERVED_ROLE_IDS:
            raise ValueError(f"内置角色 '{rid}' 不允许通过个性化 Agent 接口修改。")
        doc = self._load_doc()
        target = next((a for a in doc["agents"] if a.get("role_id") == rid), None)
        if not target:
            raise FileNotFoundError(f"未找到自定义 Agent：{rid}")

        if "name" in patch and str(patch["name"]).strip():
            target["name"] = str(patch["name"]).strip()
        if "short_label" in patch:
            sl = str(patch["short_label"]).strip()
            if sl:
                target["short_label"] = sl[:4]
        if "description" in patch:
            target["description"] = str(patch["description"] or "").strip()
        if "tool_profile" in patch:
            tp = str(patch["tool_profile"]).strip()
            if tp not in TOOL_PROFILES:
                raise ValueError(f"未知 tool_profile '{tp}'")
            target["tool_profile"] = tp
        if "hook_stage" in patch:
            hs = str(patch["hook_stage"]).strip()
            if hs not in HOOK_STAGES:
                raise ValueError(f"未知 hook_stage '{hs}'")
            target["hook_stage"] = hs
        if "execution_mode" in patch:
            target["execution_mode"] = "local" if str(patch["execution_mode"]).strip() == "local" else "llm"
        if "inherit_llm_from" in patch:
            target["inherit_llm_from"] = str(patch["inherit_llm_from"] or "controller").strip() or "controller"
        if "enabled" in patch:
            target["enabled"] = bool(patch["enabled"])
        target["updated_at"] = utc_now_iso()
        self._save_doc(doc)

        if "system_prompt" in patch and str(patch["system_prompt"]).strip():
            from .prompts import PromptManager

            pm = PromptManager(self.root)
            pm.save_and_enable_prompt(
                rid,
                str(patch["system_prompt"]).strip() + "\n",
                actor_role="designer",
                note=str(patch.get("prompt_note") or "通过个性化 Agent 设置更新"),
                enable=True,
            )
        return dict(target)

    def delete_agent(self, role_id: str) -> dict[str, Any]:
        rid = str(role_id or "").strip().lower()
        if rid in RESERVED_ROLE_IDS:
            raise ValueError(f"内置保留角色 '{rid}' 禁止删除。")
        doc = self._load_doc()
        before = len(doc["agents"])
        doc["agents"] = [a for a in doc["agents"] if a.get("role_id") != rid]
        if len(doc["agents"]) == before:
            raise FileNotFoundError(f"未找到自定义 Agent：{rid}")
        self._save_doc(doc)
        rdir = self.agents_dir / rid
        if rdir.exists():
            shutil.rmtree(rdir, ignore_errors=True)
        return {"deleted": rid}
