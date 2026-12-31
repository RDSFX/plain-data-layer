"""User-manageable Agent Orchestration registry & builtin workflow blueprints with per-orchestration prompt templates."""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

from ..runner.utils import read_json, utc_now_iso, write_json
from .config import AGENT_ROLES, ROLE_LABELS
from .custom_agents import CustomAgentRegistry

ORCH_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
FIELD_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

ORCH_CATEGORIES: dict[str, str] = {
    "intake": "新源接入",
    "probe": "站点探测",
    "maintenance": "维护修复",
    "scheduling": "分页调度",
    "analysis": "数据分析",
    "custom": "自定义编排",
}

STEP_CONDITIONS: dict[str, str] = {
    "always": "始终执行",
    "on_prev_ok": "上一步通过时",
    "on_prev_blocked": "上一步阻断时",
    "on_encrypted_api": "检测到加密接口时",
    "on_encrypted_or_no_api": "遇密文或未找到目标接口时",
}

FAILURE_POLICIES: dict[str, str] = {
    "block": "阻断中止",
    "continue": "记录告警并继续",
    "await_approval": "暂停待人工审批",
}

PROMPT_FIELD_TYPES: dict[str, str] = {
    "text": "单行文本",
    "textarea": "多行文本",
    "source_select": "数据源下拉",
    "proxy_select": "代理出口节点",
    "custom_agent_select": "个性化 Agent 下拉",
    "session_select": "协作会话下拉",
    "json": "JSON 结构",
    "checkbox": "勾选开关",
}

SPECIAL_STEP_ROLES: dict[str, dict[str, str]] = {
    "approval_gate": {"label": "人工审批门禁", "short_label": "审批"},
}


def _step(
    step_id: str,
    role: str,
    label: str,
    purpose: str,
    *,
    condition: str = "always",
    on_failure: str = "block",
    enabled: bool = True,
) -> dict[str, Any]:
    return {
        "step_id": step_id,
        "role": role,
        "label": label,
        "purpose": purpose,
        "condition": condition,
        "on_failure": on_failure,
        "enabled": enabled,
    }


def _field(
    key: str,
    label: str,
    ftype: str = "text",
    *,
    required: bool = False,
    wide: bool = False,
    placeholder: str = "",
    default: Any = "",
) -> dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "type": ftype,
        "required": required,
        "wide": wide,
        "placeholder": placeholder,
        "default": default,
    }


BUILTIN_ORCHESTRATIONS: list[dict[str, Any]] = [
    {
        "orch_id": "orch_intake_full",
        "name": "新源接入标准编排",
        "description": "完整的新数据源接入流程：探测 → 自动 JS 逆向（遇密文或未找到目标接口时触发）→ 开发 → 分页决策 → 清洗 → 双端复验交付（质量情况仅作反馈，体检独立编排）。",
        "category": "intake",
        "builtin": True,
        "base_template": "intake",
        "enabled": True,
        "input_hint": "url",
        "prompt_template": {
            "hint": "接入新数据源并完成探测 → 自动 JS 逆向（遇密文或未找到目标接口时触发）→ 开发 → 分页决策 → 清洗 → 双端验收交付（字段空缺仅反馈不拦截）。",
            "submit_label": "提交接入",
            "show_target_preview": True,
            "fields": [
                _field("url", "入口 URL", "text", required=True, placeholder="https://example.com/...（支持招聘、金融行情、新闻及各类公开数据页）", default=""),
                _field("source_id", "数据源 ID（可选）", "text", placeholder="留空自动推导"),
                _field("proxy_node_id", "探测出口节点（可选）", "proxy_select", wide=True),
                _field("goal_text", "数据目标", "textarea", wide=True, placeholder="简述采集目标与关注字段（留空将按入口 URL 与结构自动识别大类与字段）", default=""),
                _field("structured_sample", "结构化样例 JSON（可选）", "json", wide=True, placeholder='{"title":"示例名称","code":"001"}'),
            ],
        },
        "steps": [
            _step("s_probe", "probe", "站点探测", "实测入口、分页参数与最小依赖（L0 → CDP 降级 → ReAct 兜底）"),
            _step("s_js", "js_reverse", "JS 逆向（遇密文/未找到接口）", "遇密文或探测未找到目标接口时，自动从 JS 代码检索接口或追踪解密调用栈", condition="on_encrypted_or_no_api", on_failure="continue", enabled=True),
            _step("s_build", "build", "采集开发", "命中标准蓝图零 LLM 编译 site.json，非标则按探测结果构建"),
            _step("s_sched", "schedule", "分页决策", "本地确定性 PaginationScheduler 生成串并策略与回执"),
            _step("s_clean", "clean", "清洗规范", "生成字段映射 mapping.json 与词表规则 keywords.json"),
            _step("s_exec", "execute", "双端实施", "平台 + 独立 CLI 零 LLM 双端复验并反馈字段质量情况"),
        ],
    },
    {
        "orch_id": "orch_probe_only",
        "name": "站点独立探测编排",
        "description": "仅执行入口探测、分页验证与最小依赖评估，不生成业务包也不注册数据源。",
        "category": "probe",
        "builtin": True,
        "base_template": "probe_only",
        "enabled": True,
        "input_hint": "url",
        "prompt_template": {
            "hint": "仅派发站点探测验证入口、分页与最小依赖，不生成业务包。",
            "submit_label": "提交探测",
            "show_target_preview": True,
            "fields": [
                _field("url", "入口 URL", "text", required=True, placeholder="https://..."),
                _field("source_id", "数据源 ID（可选）", "text", placeholder="留空自动推导"),
                _field("proxy_node_id", "探测出口节点（可选）", "proxy_select", wide=True),
                _field("goal_text", "探测关注目标", "textarea", wide=True, placeholder="可选：说明需要验证的列表字段或翻页特征"),
            ],
        },
        "steps": [
            _step("s_probe", "probe", "站点探测", "实测入口、分页规则与样本结构，输出 plan.json"),
            _step("s_js", "js_reverse", "JS 逆向（遇密文/未找到接口）", "遇密文或探测未找到目标接口时，自动从 JS 代码检索接口或追踪解密调用栈", condition="on_encrypted_or_no_api", on_failure="continue", enabled=True),
        ],
    },
    {
        "orch_id": "orch_repair_abcd",
        "name": "数据体检与质检修复编排",
        "description": "独立的数据体检与质检序列：先对最新或指定批次做覆盖率/字段缺失/同域重合度体检，再执行 A/B/C/D 四分类离线归因与修复，经人工审批门禁后双端复验发布新版本。",
        "category": "maintenance",
        "builtin": True,
        "base_template": "repair",
        "enabled": True,
        "input_hint": "source_id",
        "prompt_template": {
            "hint": "对已有数据源先执行数据体检，再进行 A/B/C/D 四分类离线质检归因与修复（0 实时请求）。",
            "submit_label": "开始体检与修复",
            "show_target_preview": False,
            "fields": [
                _field("source_id", "数据源", "source_select", required=True),
                _field("focus_field", "关注字段（可选）", "text", placeholder="如 require, cities, title"),
                _field("content", "补充说明（可选）", "textarea", required=False, wide=True, placeholder="可选：描述缺失、阻断或异常现象..."),
            ],
        },
        "steps": [
            _step("s_insp", "inspect", "数据体检", "核验最新批次字段覆盖率、异常分布与同域跨频道重合度"),
            _step("s_repair", "repair", "四分类质检修复", "离线执行 A/B/C/D 归因与 ≤2 轮 replay 修复（0 实时请求）"),
            _step("s_gate", "approval_gate", "人工审批门禁", "暂停在 awaiting_approval，等待人工确认候选修订包"),
            _step("s_exec", "execute", "双端复验", "审批后执行平台 + 独立 CLI 零 LLM 双端复验"),
        ],
    },
    {
        "orch_id": "orch_fields_offline",
        "name": "离线新增字段编排",
        "description": "从历史原始 records.jsonl 核查目标字段，命中则 0 站点请求离线重放并进入审批门禁。",
        "category": "maintenance",
        "builtin": True,
        "base_template": "fields",
        "enabled": True,
        "input_hint": "fields",
        "prompt_template": {
            "hint": "基于历史原始载荷离线验证新增字段并重放，0 站点请求生成候选包待审批。",
            "submit_label": "提交新增字段",
            "show_target_preview": False,
            "fields": [
                _field("source_id", "数据源", "source_select", required=True),
                _field("field_name", "目标字段名", "text", required=True, placeholder="如 salary / department / publish_time"),
                _field("raw_path", "原始载荷键路径（可选）", "text", placeholder="留空自动匹配常见中英文别名"),
                _field("content", "需求说明", "text", placeholder="如：提取薪资范围字段"),
            ],
        },
        "steps": [
            _step("s_clean", "clean", "原始字段扫描与重放", "扫描原始载荷匹配目标键并离线重放（0 站点请求）"),
            _step("s_insp", "inspect", "覆盖率核验", "统计新字段非空率与质量退出码"),
            _step("s_gate", "approval_gate", "人工审批门禁", "等待人工点击双端复验并发布新版本"),
            _step("s_exec", "execute", "双端复验发布", "零 LLM 双端复验通过后发布新版本"),
        ],
    },
    {
        "orch_id": "orch_pagination_decide",
        "name": "分页决策评估编排",
        "description": "调用本地确定性分页决策 Agent（零 LLM、零站点请求），评估串行或波次并发窗口。",
        "category": "scheduling",
        "builtin": True,
        "base_template": "pagination_decide",
        "enabled": True,
        "input_hint": "source_id",
        "prompt_template": {
            "hint": "派发本地确定性分页决策 Agent（零 LLM、零站点请求）输出串并预估。",
            "submit_label": "执行分页决策",
            "show_target_preview": False,
            "fields": [
                _field("source_id", "选择数据源（执行只读分页决策预估）", "source_select", required=True, wide=True),
            ],
        },
        "steps": [
            _step("s_sched", "schedule", "分页决策", "基于历史批次耗时、响应体与绑定节点池评估并发窗口"),
        ],
    },
    {
        "orch_id": "orch_custom_agent",
        "name": "个性化 Agent 独立派发编排",
        "description": "选择并派发用户创建的个性化 Agent（受 Sandbox 沙箱约束），可绑定数据源自动授权只读最新批次。",
        "category": "analysis",
        "builtin": True,
        "base_template": "custom_agent",
        "enabled": True,
        "input_hint": "custom_agent",
        "prompt_template": {
            "hint": "选择并派发你创建的个性化 Agent（受 Sandbox 沙箱约束）。",
            "submit_label": "派发自定义 Agent",
            "show_target_preview": False,
            "fields": [
                _field("role_id", "个性化 Agent", "custom_agent_select", required=True),
                _field("source_id", "关联数据源（可选，只读授权最新批次）", "source_select"),
                _field("content", "任务指令", "textarea", required=True, wide=True, placeholder="输入希望该 Agent 完成的具体分析/审查/巡检目标..."),
            ],
        },
        "steps": [
            _step("s_custom", "inspect", "动态派发所选自定义 Agent", "运行时按提问模板中选择的个性化 Agent 派发独立工单"),
        ],
    },
    {
        "orch_id": "orch_template_curate",
        "name": "模板沉淀入库编排",
        "description": "验证候选站点模板并通过单测与旧版回归门禁后，以不可变新版本入库。",
        "category": "maintenance",
        "builtin": True,
        "base_template": "curate",
        "enabled": True,
        "input_hint": "session_id",
        "prompt_template": {
            "hint": "从已完成探测且包含 plan.json 的协作会话中沉淀可复用站点模板。",
            "submit_label": "执行模板沉淀",
            "show_target_preview": False,
            "fields": [
                _field("source_session_id", "来源协作会话", "session_select", required=True, wide=True),
                _field("name", "模板名称（可选）", "text", placeholder="留空按数据源 ID 自动推导"),
                _field("version", "新版本号", "text", default="v1", placeholder="如 v1 / v2"),
            ],
        },
        "steps": [
            _step("s_curate", "template_curator", "模板沉淀与回归", "执行候选模板单测及旧版本回归门禁后入库"),
        ],
    },
]


def default_prompt_template(name: str = "自定义编排") -> dict[str, Any]:
    return {
        "hint": f"填写参数后按「{name}」步骤顺序执行。",
        "submit_label": "开始运行编排",
        "show_target_preview": False,
        "fields": [
            _field("source_id", "关联数据源（可选）", "source_select"),
            _field("content", "任务指令 / 说明", "textarea", wide=True, required=True, placeholder="支持在环节指令中用 {field_key} 引用输入字段值"),
        ],
    }


class OrchestrationRegistry:
    """Persists custom orchestrations and overrides of builtin orchestrations in `config/agents/orchestrations.json`."""

    def __init__(self, project_root: str | Path) -> None:
        self.root = Path(project_root).resolve()
        self.config_file = self.root / "config" / "agents" / "orchestrations.json"

    def _load_doc(self) -> dict[str, Any]:
        if not self.config_file.exists():
            return {"overrides": {}, "custom": []}
        try:
            doc = read_json(self.config_file)
            if isinstance(doc, dict):
                return {
                    "overrides": doc.get("overrides") if isinstance(doc.get("overrides"), dict) else {},
                    "custom": doc.get("custom") if isinstance(doc.get("custom"), list) else [],
                }
        except Exception:
            pass
        return {"overrides": {}, "custom": []}

    def _save_doc(self, doc: dict[str, Any]) -> None:
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        write_json(self.config_file, doc)

    def available_roles(self) -> list[dict[str, Any]]:
        """Return built-in roles, special gates, and user-defined custom agents for the visual designer."""
        items: list[dict[str, Any]] = []
        short_map = {
            "controller": "主控",
            "probe": "探测",
            "js_reverse": "逆向",
            "build": "开发",
            "schedule": "分页",
            "execute": "实施",
            "clean": "清洗",
            "inspect": "体检",
            "repair": "修复",
            "template_curator": "沉淀",
        }
        for r in AGENT_ROLES:
            if r == "controller":
                continue
            items.append(
                {
                    "role": r,
                    "label": ROLE_LABELS.get(r, r),
                    "short_label": short_map.get(r, r[:2]),
                    "kind": "builtin",
                }
            )
        for r, meta in SPECIAL_STEP_ROLES.items():
            items.append({"role": r, "label": meta["label"], "short_label": meta["short_label"], "kind": "gate"})
        for ca in CustomAgentRegistry(self.root).list_agents():
            items.append(
                {
                    "role": ca["role_id"],
                    "label": ca["name"],
                    "short_label": ca.get("short_label") or ca["name"][:2],
                    "kind": "custom",
                    "enabled": ca.get("enabled", True),
                }
            )
        return items

    def _is_valid_role(self, role: str) -> bool:
        if role in AGENT_ROLES or role in SPECIAL_STEP_ROLES:
            return True
        return CustomAgentRegistry(self.root).is_custom_role(role)

    def _normalize_prompt_template(self, raw: Any, *, name: str = "自定义编排") -> dict[str, Any]:
        if raw is None:
            return default_prompt_template(name)
        if not isinstance(raw, dict):
            raise ValueError("prompt_template 必须是对象。")
        raw_fields = raw.get("fields")
        if not isinstance(raw_fields, list) or len(raw_fields) == 0:
            raise ValueError("提问模板至少需要配置 1 个输入字段（fields）。")
        fields: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        for idx, rf in enumerate(raw_fields, start=1):
            if not isinstance(rf, dict):
                raise ValueError(f"第 {idx} 个提问字段格式错误。")
            key = str(rf.get("key") or f"field_{idx}").strip().lower()
            if not FIELD_KEY_RE.match(key):
                raise ValueError(f"提问字段键名 '{key}' 非法：仅允许小写字母开头，1-32 位小写字母/数字/下划线。")
            if key in seen_keys:
                raise ValueError(f"提问字段键名 '{key}' 重复。")
            seen_keys.add(key)
            ftype = str(rf.get("type") or "text").strip()
            if ftype not in PROMPT_FIELD_TYPES:
                raise ValueError(f"未知提问字段类型 '{ftype}'，可选：{sorted(PROMPT_FIELD_TYPES)}")
            label = str(rf.get("label") or key).strip()
            fields.append(
                {
                    "key": key,
                    "label": label,
                    "type": ftype,
                    "required": bool(rf.get("required", False)),
                    "wide": bool(rf.get("wide", False)),
                    "placeholder": str(rf.get("placeholder") or ""),
                    "default": rf.get("default") if rf.get("default") is not None else "",
                }
            )
        return {
            "hint": str(raw.get("hint") or f"填写参数后按「{name}」步骤顺序执行。").strip(),
            "submit_label": str(raw.get("submit_label") or "开始运行编排").strip(),
            "show_target_preview": bool(raw.get("show_target_preview", False)),
            "fields": fields,
        }

    def _normalize_steps(self, steps: Any) -> list[dict[str, Any]]:
        if not isinstance(steps, list) or not steps:
            raise ValueError("编排至少需要包含 1 个环节（steps）。")
        out: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for idx, raw in enumerate(steps, start=1):
            if not isinstance(raw, dict):
                raise ValueError(f"第 {idx} 个环节格式错误。")
            role = str(raw.get("role") or "").strip()
            if not self._is_valid_role(role):
                raise ValueError(f"未知环节角色：{role}")
            sid = str(raw.get("step_id") or f"s_{idx}_{role}").strip()
            while sid in seen_ids:
                sid = f"{sid}_{idx}"
            seen_ids.add(sid)
            cond = str(raw.get("condition") or "always").strip()
            if cond not in STEP_CONDITIONS:
                cond = "always"
            on_fail = str(raw.get("on_failure") or "block").strip()
            if on_fail not in FAILURE_POLICIES:
                on_fail = "block"
            default_label = SPECIAL_STEP_ROLES.get(role, {}).get("label") or ROLE_LABELS.get(role, role)
            out.append(
                {
                    "step_id": sid,
                    "role": role,
                    "label": str(raw.get("label") or default_label).strip(),
                    "purpose": str(raw.get("purpose") or "").strip(),
                    "condition": cond,
                    "on_failure": on_fail,
                    "enabled": bool(raw.get("enabled", True)),
                }
            )
        return out

    def _builtin_map(self) -> dict[str, dict[str, Any]]:
        return {b["orch_id"]: copy.deepcopy(b) for b in BUILTIN_ORCHESTRATIONS}

    def list_orchestrations(self, *, category: str | None = None) -> list[dict[str, Any]]:
        doc = self._load_doc()
        overrides = doc["overrides"]
        items: list[dict[str, Any]] = []
        for b in BUILTIN_ORCHESTRATIONS:
            item = copy.deepcopy(b)
            if b["orch_id"] in overrides:
                ov = overrides[b["orch_id"]]
                for k in ("name", "description", "category", "enabled", "steps", "prompt_template", "updated_at"):
                    if k in ov:
                        item[k] = copy.deepcopy(ov[k])
                item["is_modified"] = True
            else:
                item["is_modified"] = False
            items.append(item)
        for c in doc["custom"]:
            item = copy.deepcopy(c)
            item["builtin"] = False
            item["is_modified"] = False
            if not isinstance(item.get("prompt_template"), dict) or not (item["prompt_template"].get("fields")):
                item["prompt_template"] = default_prompt_template(item.get("name") or item.get("orch_id") or "自定义编排")
            items.append(item)
        if category and category != "all":
            if category == "builtin":
                items = [x for x in items if x.get("builtin")]
            elif category == "custom_only":
                items = [x for x in items if not x.get("builtin")]
            else:
                items = [x for x in items if x.get("category") == category]
        return items

    def get_orchestration(self, orch_id: str) -> dict[str, Any] | None:
        for item in self.list_orchestrations():
            if item.get("orch_id") == orch_id:
                return item
        return None

    def create_orchestration(
        self,
        *,
        orch_id: str,
        name: str,
        description: str = "",
        category: str = "custom",
        steps: list[dict[str, Any]],
        prompt_template: dict[str, Any] | None = None,
        enabled: bool = True,
        base_template: str = "custom",
        input_hint: str = "source_id",
    ) -> dict[str, Any]:
        oid = str(orch_id or "").strip().lower()
        if not ORCH_ID_RE.match(oid):
            raise ValueError(f"orch_id '{oid}' 非法：仅允许小写字母开头，2-48 位小写字母/数字/下划线。")
        if oid in self._builtin_map():
            raise ValueError(f"orch_id '{oid}' 与系统内置编排冲突。")
        doc = self._load_doc()
        if any(c.get("orch_id") == oid for c in doc["custom"]):
            raise ValueError(f"编排 '{oid}' 已存在。")
        cat = str(category or "custom").strip()
        if cat not in ORCH_CATEGORIES:
            cat = "custom"
        disp_name = str(name or "").strip() or oid
        now = utc_now_iso()
        entry = {
            "orch_id": oid,
            "name": disp_name,
            "description": str(description or "").strip(),
            "category": cat,
            "builtin": False,
            "base_template": str(base_template or "custom"),
            "input_hint": str(input_hint or "source_id"),
            "enabled": bool(enabled),
            "prompt_template": self._normalize_prompt_template(prompt_template, name=disp_name),
            "steps": self._normalize_steps(steps),
            "created_at": now,
            "updated_at": now,
        }
        doc["custom"].append(entry)
        self._save_doc(doc)
        return copy.deepcopy(entry)

    def update_orchestration(self, orch_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        oid = str(orch_id or "").strip().lower()
        doc = self._load_doc()
        bmap = self._builtin_map()
        now = utc_now_iso()

        if oid in bmap:
            ov = dict(doc["overrides"].get(oid) or {})
            if "name" in patch and str(patch["name"]).strip():
                ov["name"] = str(patch["name"]).strip()
            if "description" in patch:
                ov["description"] = str(patch["description"] or "").strip()
            if "category" in patch and str(patch["category"]).strip() in ORCH_CATEGORIES:
                ov["category"] = str(patch["category"]).strip()
            if "enabled" in patch:
                ov["enabled"] = bool(patch["enabled"])
            if "steps" in patch:
                ov["steps"] = self._normalize_steps(patch["steps"])
            if "prompt_template" in patch and patch["prompt_template"] is not None:
                ov["prompt_template"] = self._normalize_prompt_template(
                    patch["prompt_template"], name=ov.get("name") or bmap[oid]["name"]
                )
            ov["updated_at"] = now
            doc["overrides"][oid] = ov
            self._save_doc(doc)
            return self.get_orchestration(oid) or bmap[oid]

        target = next((c for c in doc["custom"] if c.get("orch_id") == oid), None)
        if not target:
            raise FileNotFoundError(f"未找到编排：{oid}")
        if "name" in patch and str(patch["name"]).strip():
            target["name"] = str(patch["name"]).strip()
        if "description" in patch:
            target["description"] = str(patch["description"] or "").strip()
        if "category" in patch and str(patch["category"]).strip() in ORCH_CATEGORIES:
            target["category"] = str(patch["category"]).strip()
        if "enabled" in patch:
            target["enabled"] = bool(patch["enabled"])
        if "steps" in patch:
            target["steps"] = self._normalize_steps(patch["steps"])
        if "prompt_template" in patch and patch["prompt_template"] is not None:
            target["prompt_template"] = self._normalize_prompt_template(
                patch["prompt_template"], name=target["name"]
            )
        target["updated_at"] = now
        self._save_doc(doc)
        return copy.deepcopy(target)

    def clone_orchestration(self, src_orch_id: str, new_orch_id: str, new_name: str | None = None) -> dict[str, Any]:
        src = self.get_orchestration(src_orch_id)
        if not src:
            raise FileNotFoundError(f"未找到源编排：{src_orch_id}")
        return self.create_orchestration(
            orch_id=new_orch_id,
            name=(new_name or f"{src['name']}（副本）").strip(),
            description=src.get("description", ""),
            category="custom",
            steps=copy.deepcopy(src["steps"]),
            prompt_template=copy.deepcopy(src.get("prompt_template")),
            enabled=True,
            base_template=src.get("base_template", "custom"),
            input_hint=src.get("input_hint", "source_id"),
        )

    def reset_builtin(self, orch_id: str) -> dict[str, Any]:
        oid = str(orch_id or "").strip().lower()
        if oid not in self._builtin_map():
            raise ValueError(f"'{oid}' 不是系统内置编排，无法恢复默认。")
        doc = self._load_doc()
        doc["overrides"].pop(oid, None)
        self._save_doc(doc)
        return self.get_orchestration(oid)  # type: ignore[return-value]

    def delete_orchestration(self, orch_id: str) -> dict[str, Any]:
        oid = str(orch_id or "").strip().lower()
        if oid in self._builtin_map():
            raise ValueError(f"系统内置编排 '{oid}' 不可删除（如需重置请使用恢复默认）。")
        doc = self._load_doc()
        before = len(doc["custom"])
        doc["custom"] = [c for c in doc["custom"] if c.get("orch_id") != oid]
        if len(doc["custom"]) == before:
            raise FileNotFoundError(f"未找到自定义编排：{oid}")
        self._save_doc(doc)
        return {"deleted": oid}
