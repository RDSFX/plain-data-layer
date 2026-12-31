"""Sandbox-enforced multi-step ReAct Tool-Calling runtime for specialist agents.

Brings data-flow's real tool-calling autonomy into plain-data-layer while keeping every
B-stage invariant intact:
- Every file read/write is gated by `Sandbox.check_read` / `Sandbox.check_write`.
- Prompt text is pinned to the ticket's dispatched version (A16).
- `finish_task` runs code-level `handoff_checker` before accepting completion; failures
  bounce back to the model so it fixes missing evidence instead of returning hollow text.
- Every `tool_call` and `tool_result` is appended to session `events.jsonl` tagged with
  `ticket_id` for transparent Workbench monitoring.
"""

from __future__ import annotations

import json
import logging
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from ..runner.diagnostics import classify_http_response
from ..runner.engine import replay
from ..runner.packager import build_package
from ..runner.utils import (
    append_jsonl,
    extract_embedded_json,
    extract_html_table_rows,
    extract_item_id,
    is_jsonp_text,
    parse_json_or_jsonp,
    read_dotted_path,
    read_json,
    read_jsonl,
    utc_now_iso,
    write_json,
)
from .cdp_helper import run_full_downgrade_probe, trace_js_decrypt_via_cdp
from .llm_client import chat_completion
from .sandbox import Sandbox, SandboxPermissionError
from .templates import TemplateLibrary

logger = logging.getLogger(__name__)


def _tool_schema(_tool_name: str, _description: str, *, required: tuple[str, ...] = (), **properties: Any) -> dict[str, Any]:
    params: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        params["required"] = list(required)
    return {"type": "function", "function": {"name": _tool_name, "description": _description, "parameters": params}}


def _prop(description: str, kind: str = "string", **extra: Any) -> dict[str, Any]:
    return {"type": kind, "description": description, **extra}


BASE_TOOLS = [
    _tool_schema(
        "read_file",
        "读取授权范围内的 UTF-8 文本文件（受 Sandbox 校验）。",
        required=("path",),
        path=_prop("文件路径（绝对路径或相对项目根目录）"),
        start_line=_prop("起始行号（从 1 开始，默认 1）", "integer"),
        end_line=_prop("结束行号（含，默认最多 250 行）", "integer"),
    ),
    _tool_schema(
        "list_files",
        "列出授权目录内的文件与子目录（受 Sandbox 校验）。",
        required=("path",),
        path=_prop("目录路径"),
    ),
    _tool_schema(
        "write_file",
        "写入当前工单目录或新模板版本目录（受 Sandbox 校验，UTF-8）。",
        required=("path", "content"),
        path=_prop("目标文件路径"),
        content=_prop("完整 UTF-8 文本内容"),
    ),
    _tool_schema(
        "edit_file",
        "精确替换当前工单目录内文件的文本片段（target 须唯一或精确匹配）。",
        required=("path", "target", "replacement"),
        path=_prop("目标文件路径"),
        target=_prop("要替换的原文"),
        replacement=_prop("替换后的新文本"),
    ),
    _tool_schema(
        "list_templates",
        "查询角色模板库（basic / composite）。",
        role=_prop("目标角色（省略则查当前角色）"),
        query=_prop("可选关键字过滤"),
    ),
    _tool_schema(
        "inspect_template",
        "读取指定模板的完整配方（README.md、recipe.json、meta.json），了解参数骨架、踩坑提示与自检清单。",
        required=("name",),
        role=_prop("目标角色（省略则查当前角色）"),
        kind=_prop("模板类型：basic 或 composite", enum=["basic", "composite"]),
        name=_prop("模板名称（如 static_header_json_api、item_cursor_stream）"),
        version=_prop("可选版本号（默认取最新版本）"),
    ),
]

PROBE_TOOLS = [
    _tool_schema(
        "http_probe",
        "发起轻量 L0/L1 HTTP GET/POST 探测（可选 bootstrap_url 先预热会话 Cookie），返回状态码、诊断分类、JSON 顶层键与正文预览。",
        required=("url",),
        url=_prop("目标 URL"),
        method=_prop("HTTP 方法：GET 或 POST（默认 GET）", enum=["GET", "POST"]),
        headers=_prop("可选请求头对象", "object"),
        body=_prop("可选 POST 请求体（JSON 对象或字符串）"),
        bootstrap_url=_prop("可选：先 GET 该入口页预热会话 Cookie 后再请求目标 URL"),
    ),
    _tool_schema(
        "search_page_scripts",
        "扫描目标页面 HTML 与应用 JS 脚本（自动跳过 moment/jquery/vue 等第三方库），提取候选 API URL、静态应用请求头（如 x-app-id/x-version）及关键字上下文。",
        required=("url",),
        url=_prop("目标页面 URL"),
        keywords=_prop("可选关键字列表（如 ['flash', 'get_flash_list', 'x-app-id']）", "array", items={"type": "string"}),
        script_urls=_prop("可选额外要扫描的 JS URL 列表", "array", items={"type": "string"}),
        max_scripts=_prop("最多扫描的应用脚本数量（默认 6，最大 8）", "integer"),
    ),
    _tool_schema(
        "fetch_script_snippet",
        "只读拉取目标 JS 脚本片段（支持按行列号或关键字定位，最多返回 2000 字符）。",
        required=("script_url",),
        script_url=_prop("外链 JS 脚本 URL"),
        line=_prop("可选行号（1-based）", "integer"),
        column=_prop("可选列号（1-based）", "integer"),
        keyword=_prop("可选关键字（未传行列时按首次命中截取上下文）"),
        radius=_prop("上下文字符半径（默认 600，最大 900）", "integer"),
    ),
    _tool_schema(
        "verify_two_pages",
        "按候选 site_config 在隔离 HTTP 上下文实测第 1、2 页是否返回不重复 ID（支持 page/offset_auto/offset_query/item_cursor/cursor/embedded_json/html_table 及顶层数组）；通过后自动写入工单 out/plan.json（ready_for_build=true）。",
        required=("site_config",),
        site_config=_prop(
            "候选站点配置对象（含 base_url、page_endpoint、http_method、request_headers、request_body_template、page_param 或 offset_param/offset_body_key、items_path、total_path、item_id_field、pagination、csrf_handshake 等）",
            "object",
        ),
        mapping_hint=_prop("可选字段映射线索对象"),
        ats_detected=_prop("可选站点类型标签（如 static_header_json_api / item_cursor_stream / js_data_script_feed）"),
        template_ref=_prop("可选实际参考的模板引用（如 probe/composite/item_cursor_stream/v1）"),
    ),
    _tool_schema(
        "run_cdp_probe",
        "运行有头 Chrome CDP 抓包与 L0/L1/L2 自动降级实测，结果写入工单 out/cdp_probe_raw.json。",
        required=("url",),
        url=_prop("目标入口 URL"),
        is_mokahr=_prop("是否已知为 MokaHR SPA", "boolean"),
    ),
]

JS_REVERSE_TOOLS = [
    _tool_schema(
        "trace_js_decrypt",
        "挂载只读 CDP 调试钩子追踪加密接口的调用栈、算法指纹与离线解密可行性。",
        required=("url",),
        url=_prop("目标入口 URL"),
        encrypted_api=_prop("探测到的加密接口信息对象", "object"),
        is_mokahr=_prop("是否 MokaHR 站点", "boolean"),
    ),
    _tool_schema(
        "search_page_scripts",
        "扫描目标页面 HTML 与应用 JS 脚本（自动跳过 moment/jquery/vue 等第三方库），提取候选 API URL、静态应用请求头（如 x-app-id/x-version）及关键字上下文。",
        required=("url",),
        url=_prop("目标页面 URL"),
        keywords=_prop("可选关键字列表（如 ['flash', 'get_flash_list', 'x-app-id']）", "array", items={"type": "string"}),
        script_urls=_prop("可选额外要扫描的 JS URL 列表", "array", items={"type": "string"}),
        max_scripts=_prop("最多扫描的应用脚本数量（默认 6，最大 8）", "integer"),
    ),
    _tool_schema(
        "fetch_script_snippet",
        "只读拉取目标 JS 脚本片段（支持按行列号或关键字定位，最多返回 2000 字符），用于定位接口定义、请求头或加解密算法与密钥。",
        required=("script_url",),
        script_url=_prop("外链 JS 脚本 URL"),
        line=_prop("可选行号（1-based）", "integer"),
        column=_prop("可选列号（1-based）", "integer"),
        keyword=_prop("可选关键字（未传行列时按首次命中截取上下文）"),
        radius=_prop("上下文字符半径（默认 600，最大 900）", "integer"),
    ),
    _tool_schema(
        "http_probe",
        "发起轻量 L0/L1 HTTP GET/POST 探测（可选 bootstrap_url 先预热会话 Cookie），验证从 JS 代码中发现的接口 URL 与请求头。",
        required=("url",),
        url=_prop("目标 URL"),
        method=_prop("HTTP 方法：GET 或 POST（默认 GET）", enum=["GET", "POST"]),
        headers=_prop("可选请求头对象", "object"),
        body=_prop("可选 POST 请求体（JSON 对象或字符串）"),
        bootstrap_url=_prop("可选：先 GET 该入口页预热会话 Cookie 后再请求目标 URL"),
    ),
    _tool_schema(
        "verify_two_pages",
        "按候选 site_config 在隔离 HTTP 上下文实测第 1、2 页是否返回不重复 ID（支持 page/offset_auto/offset_query/item_cursor/cursor/embedded_json/html_table 及顶层数组）；通过后自动写入工单 out/plan.json（ready_for_build=true）。",
        required=("site_config",),
        site_config=_prop(
            "候选站点配置对象（含 base_url、page_endpoint、http_method、request_headers、request_body_template、page_param 或 offset_param/offset_body_key、items_path、total_path、item_id_field、pagination、csrf_handshake 等）",
            "object",
        ),
        mapping_hint=_prop("可选字段映射线索对象"),
        ats_detected=_prop("可选站点类型标签（如 static_header_json_api / item_cursor_stream / js_data_script_feed）"),
        template_ref=_prop("可选实际参考的模板引用（如 probe/composite/item_cursor_stream/v1）"),
    ),
    _tool_schema(
        "test_offline_decrypt",
        "纯本地测试密文离线解密（支持 aes_cbc_pkcs7 与 base64_utf8），返回解密明文预览及是否为合法 JSON。",
        required=("ciphertext",),
        ciphertext=_prop("待解密密文字符串"),
        algorithm=_prop("解密算法", enum=["aes_cbc_pkcs7", "base64_utf8"]),
        key=_prop("AES 密钥字符串（UTF-8，16/24/32 字节）"),
        iv=_prop("AES IV 字符串（UTF-8，16 字节）"),
    ),
]

REPAIR_AND_CLEAN_TOOLS = [
    _tool_schema(
        "inspect_batch_anomalies",
        "读取批次目录的 quality.json 与 anomalies.json（含异常对照样本与签名）。",
        required=("batch_dir",),
        batch_dir=_prop("授权批次目录路径"),
    ),
    _tool_schema(
        "inspect_record_raw",
        "按 business_id 提取原始 list/detail 载荷与清洗结果对照。",
        required=("batch_dir", "business_id"),
        batch_dir=_prop("授权批次目录路径"),
        business_id=_prop("业务主键 ID"),
    ),
    _tool_schema(
        "run_offline_replay",
        "纯离线重放（0 网络请求）验证候选 mapping_override，输出修复前后 quality.json 对比。",
        required=("package_dir", "input_batch_dir"),
        package_dir=_prop("当前基准流程包目录"),
        input_batch_dir=_prop("原始批次目录"),
        mapping_override=_prop("可选字段映射覆盖（mapping.json 的完整对象或 fields 字典）", "object"),
    ),
]

CURATOR_TOOLS = [
    _tool_schema(
        "run_template_tests",
        "运行候选模板目录中的 tests/test_*.py 单元测试。",
        required=("candidate_dir",),
        candidate_dir=_prop("候选模板目录路径"),
    ),
    _tool_schema(
        "admit_template",
        "运行候选测试与旧版本全量回归，全绿后以不可变新版本号入库。",
        required=("target_role", "kind", "name", "version", "candidate_dir"),
        target_role=_prop("目标专职角色名"),
        kind=_prop("basic 或 composite", enum=["basic", "composite"]),
        name=_prop("模板名"),
        version=_prop("新版本号，如 v1、v2"),
        candidate_dir=_prop("候选模板目录路径"),
        depends_on=_prop("依赖模板列表", "array", items={"type": "string"}),
    ),
]

DATA_INSIGHT_TOOLS = [
    _tool_schema(
        "query_source_records",
        "只读检索授权批次中的 quality.json 与 clean.jsonl 记录样本及字段非空统计（受 Sandbox 校验）。",
        required=("batch_dir",),
        batch_dir=_prop("授权批次目录路径"),
        keyword=_prop("可选关键字过滤（匹配记录 JSON 文本）"),
        limit=_prop("返回最大样本条数（默认 20，最大 50）", "integer"),
    ),
]

FINISH_TOOL = _tool_schema(
    "finish_task",
    "完成工单并提交结构化交接（触发代码级 handoff 验收；缺证据会被驳回并要求补齐）。",
    required=("status", "decision", "basis"),
    status=_prop("终态：ok / blocked / error", enum=["ok", "blocked", "error"]),
    decision=_prop("给主控的简洁判断结论"),
    basis=_prop("支持该判断的实测依据与证据引用"),
    artifacts=_prop("产出文件路径列表", "array", items={"type": "string"}),
    category=_prop("仅 repair 使用：A / B / C / D", enum=["A", "B", "C", "D"]),
    disposition=_prop(
        "仅 repair 使用：fixed / accepted_source_limit / transient_noise / escalated / skipped",
        enum=["fixed", "accepted_source_limit", "transient_noise", "escalated", "skipped"],
    ),
    next_action=_prop("可选下一步建议（如回流 probe/build 或人工确认阈值）"),
)


def get_tools_for_role(role: str, *, tool_profile: str | None = None) -> list[dict[str, Any]]:
    tools = list(BASE_TOOLS)
    if tool_profile == "readonly_data":
        tools.extend(REPAIR_AND_CLEAN_TOOLS[:2])
        tools.extend(DATA_INSIGHT_TOOLS)
    elif tool_profile == "web_probe":
        tools.extend(PROBE_TOOLS[:2])
    elif tool_profile == "clean_replay":
        tools.extend(REPAIR_AND_CLEAN_TOOLS)
    elif tool_profile == "minimal":
        pass
    elif role == "probe":
        tools.extend(PROBE_TOOLS)
    elif role == "js_reverse":
        tools.extend(JS_REVERSE_TOOLS)
    elif role in ("clean", "repair"):
        tools.extend(REPAIR_AND_CLEAN_TOOLS)
    elif role == "template_curator":
        tools.extend(CURATOR_TOOLS)
    tools.append(FINISH_TOOL)
    return tools


def build_runtime_system_prompt(
    role: str,
    prompt_text: str,
    ticket: dict[str, Any],
    *,
    available_tools: list[dict[str, Any]],
) -> str:
    """Append concise, dynamic Sandbox & tool context to the ticket's pinned system_prompt."""
    tool_names = [t["function"]["name"] for t in available_tools]
    auth_inputs = ticket.get("authorized_inputs") or []
    lines = [
        prompt_text.strip(),
        "",
        "## 本次工单运行态上下文（系统自动注入）",
        f"- 角色：`{role}` | 工单：`{ticket.get('ticket_id', '')}` | 提示词版本：`{ticket.get('prompt_version', '')}`",
        f"- 可写目录：`{ticket.get('work_dir', '')}`（产出放入 `{ticket.get('out_dir', '')}`）",
        f"- 授权只读输入：`{json.dumps(auth_inputs, ensure_ascii=False)}`",
        f"- 可用工具：`{', '.join(tool_names)}`",
        "- 完成后必须调用 `finish_task` 提交结构化结果；若被 handoff 检查驳回，请按错误提示补齐证据后重试。",
    ]
    return "\n".join(lines)


def _default_handoff_check(role: str, ticket: dict[str, Any], args: dict[str, Any]) -> tuple[bool, str]:
    status = args.get("status")
    if status not in ("ok", "blocked", "error"):
        return False, "status 必须为 ok / blocked / error。"
    if not str(args.get("decision") or "").strip() or not str(args.get("basis") or "").strip():
        return False, "decision 与 basis 均为必填非空字符串。"
    if status != "ok":
        return True, ""

    out_dir = Path(ticket["out_dir"])
    if role == "probe":
        plan_file = out_dir / "plan.json"
        if not plan_file.exists():
            return False, "probe 报 ok 前必须先将有效 JSON 写入工单 out/plan.json。"
        try:
            plan = read_json(plan_file)
            if not isinstance(plan, dict) or "ready_for_build" not in plan:
                return False, "out/plan.json 缺少 ready_for_build 字段。"
            if plan.get("ready_for_build") is True:
                if not isinstance(plan.get("site_config"), dict) or not plan.get("site_config"):
                    return False, "ready_for_build=true 时 out/plan.json 必须包含非空 site_config，请先调用 verify_two_pages 验证。"
                if not (plan.get("first_ids") or []):
                    return False, "ready_for_build=true 时 out/plan.json 必须包含非空 first_ids 双页实测证据，请先调用 verify_two_pages。"
        except Exception as exc:
            return False, f"out/plan.json 无法解析：{exc}"

    elif role == "js_reverse":
        dec_file = out_dir / "decrypt_report.json"
        plan_file = out_dir / "plan.json"
        if not dec_file.exists() and not plan_file.exists():
            return False, "js_reverse 报 ok 前必须先产出 out/decrypt_report.json（密文逆向）或经 verify_two_pages 验证的 out/plan.json（JS 代码接口检索）。"
        if plan_file.exists() and not dec_file.exists():
            try:
                plan = read_json(plan_file)
                if not isinstance(plan, dict) or plan.get("ready_for_build") is not True:
                    return False, "js_reverse 产出的 out/plan.json 必须满足 ready_for_build=true。"
                if not isinstance(plan.get("site_config"), dict) or not plan.get("site_config"):
                    return False, "out/plan.json 缺少非空 site_config，请先调用 verify_two_pages。"
                if not (plan.get("first_ids") or []):
                    return False, "out/plan.json 缺少非空 first_ids 双页实测证据，请先调用 verify_two_pages。"
            except Exception as exc:
                return False, f"out/plan.json 无法解析：{exc}"

    elif role == "repair":
        rep_file = out_dir / "repair_report.json"
        if not rep_file.exists():
            return False, "repair 报 ok 前必须先将结构化归因报告写入工单 out/repair_report.json。"
        try:
            rep = read_json(rep_file)
            cat = rep.get("category") or args.get("category")
            disp = rep.get("disposition") or args.get("disposition")
            if cat not in ("A", "B", "C", "D"):
                return False, "repair_report.json 缺少合法 category（A/B/C/D）。"
            if disp not in ("fixed", "accepted_source_limit", "transient_noise", "escalated", "skipped"):
                return False, "repair_report.json 缺少合法 disposition。"
        except Exception as exc:
            return False, f"out/repair_report.json 无法解析：{exc}"

    elif role == "template_curator":
        rep_file = out_dir / "curation_report.json"
        if not rep_file.exists():
            return False, "template_curator 报 ok 前必须先将结果写入工单 out/curation_report.json。"
        try:
            rep = read_json(rep_file)
            if not isinstance(rep, dict) or "admitted" not in rep:
                return False, "out/curation_report.json 缺少 admitted 字段。"
        except Exception as exc:
            return False, f"out/curation_report.json 无法解析：{exc}"

    return True, ""


class AgentToolExecutor:
    """Executes specialist tool calls under strict Sandbox enforcement."""

    def __init__(
        self,
        *,
        project_root: Path,
        role: str,
        ticket: dict[str, Any],
        proxy_url: str | None = None,
        tool_profile: str | None = None,
        handoff_checker: Callable[[str, dict[str, Any], dict[str, Any]], tuple[bool, str]] | None = None,
    ) -> None:
        self.root = Path(project_root).resolve()
        self.role = role
        self.ticket = ticket
        self.ticket_id = str(ticket.get("ticket_id") or "")
        self.out_dir = Path(ticket["out_dir"]).resolve()
        self.authorized_inputs = [str(p) for p in (ticket.get("authorized_inputs") or [])]
        self.proxy_url = proxy_url
        self.tool_profile = tool_profile
        self.sandbox = Sandbox(self.root)
        self.templates = TemplateLibrary(self.root)
        self.handoff_checker = handoff_checker or _default_handoff_check
        self.finished_payload: dict[str, Any] | None = None
        self.last_replay_candidate_dir: str | None = None

    def _has_tool_access(self, tool_name: str) -> bool:
        if self.tool_profile == "readonly_data":
            return tool_name in ("inspect_batch_anomalies", "inspect_record_raw", "query_source_records")
        if self.tool_profile == "web_probe":
            return tool_name in ("http_probe", "verify_two_pages")
        if self.tool_profile == "clean_replay":
            return tool_name in ("inspect_batch_anomalies", "inspect_record_raw", "run_offline_replay")
        if self.tool_profile == "minimal":
            return False
        if tool_name == "run_cdp_probe":
            return self.role == "probe"
        if tool_name in ("http_probe", "search_page_scripts", "verify_two_pages", "fetch_script_snippet"):
            return self.role in ("probe", "js_reverse")
        if tool_name in ("trace_js_decrypt", "test_offline_decrypt"):
            return self.role == "js_reverse"
        if tool_name in ("inspect_batch_anomalies", "inspect_record_raw", "run_offline_replay"):
            return self.role in ("clean", "repair")
        if tool_name in ("run_template_tests", "admit_template"):
            return self.role == "template_curator"
        return False

    def _resolve_path(self, raw: str) -> Path:
        p = Path(str(raw).strip())
        return p.resolve() if p.is_absolute() else (self.root / p).resolve()

    def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "read_file":
                target = self.sandbox.check_read(
                    self.role,
                    self._resolve_path(args["path"]),
                    ticket_id=self.ticket_id,
                    authorized_inputs=self.authorized_inputs,
                )
                if not target.is_file():
                    return {"ok": False, "error": f"文件不存在：{target}"}
                lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
                start = max(1, int(args.get("start_line") or 1))
                end = min(len(lines), int(args.get("end_line") or (start + 249)))
                snippet = "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1))
                return {"ok": True, "path": str(target), "total_lines": len(lines), "start_line": start, "end_line": end, "content": snippet}

            if name == "list_files":
                target = self.sandbox.check_read(
                    self.role,
                    self._resolve_path(args["path"]),
                    ticket_id=self.ticket_id,
                    authorized_inputs=self.authorized_inputs,
                )
                if not target.is_dir():
                    return {"ok": False, "error": f"目录不存在：{target}"}
                entries = sorted(
                    {"name": p.name, "is_dir": p.is_dir(), "size": p.stat().st_size if p.is_file() else 0}
                    for p in target.iterdir()
                )
                return {"ok": True, "path": str(target), "entries": entries[:200]}

            if name == "write_file":
                target = self.sandbox.check_write(
                    self.role,
                    self._resolve_path(args["path"]),
                    ticket_id=self.ticket_id,
                )
                target.parent.mkdir(parents=True, exist_ok=True)
                content = str(args["content"])
                target.write_text(content, encoding="utf-8")
                return {"ok": True, "path": str(target), "bytes": len(content.encode("utf-8"))}

            if name == "edit_file":
                target = self.sandbox.check_read(
                    self.role,
                    self._resolve_path(args["path"]),
                    ticket_id=self.ticket_id,
                    authorized_inputs=self.authorized_inputs,
                )
                self.sandbox.check_write(self.role, target, ticket_id=self.ticket_id)
                text = target.read_text(encoding="utf-8")
                old = str(args["target"])
                if old not in text:
                    return {"ok": False, "error": "target 文本未在文件中精确匹配。"}
                new_text = text.replace(old, str(args["replacement"]), 1)
                target.write_text(new_text, encoding="utf-8")
                return {"ok": True, "path": str(target), "replaced": True}

            if name == "list_templates":
                q_role = str(args.get("role") or self.role)
                allowed_roles = {self.role}
                if self.role == "js_reverse":
                    allowed_roles.add("probe")
                if q_role not in allowed_roles and self.role != "template_curator":
                    return {"ok": False, "error": f"权限拒绝：角色 {self.role} 只能检索自身授权模板库。"}
                return {"ok": True, **self.templates.list_templates(q_role, query=str(args.get("query") or ""))}

            if name == "inspect_template":
                q_role = str(args.get("role") or self.role)
                allowed_roles = {self.role}
                if self.role == "js_reverse":
                    allowed_roles.add("probe")
                if q_role not in allowed_roles and self.role != "template_curator":
                    return {"ok": False, "error": f"权限拒绝：角色 {self.role} 只能查看自身授权模板库。"}
                t_name = str(args.get("name") or "").strip()
                if not t_name:
                    return {"ok": False, "error": "缺少模板 name。"}
                pref_kind = str(args.get("kind") or "").strip()
                kinds = [pref_kind] if pref_kind in ("basic", "composite") else ["composite", "basic"]
                found_dir = None
                found_kind = ""
                for k in kinds:
                    k_dir = self.root / "agents" / q_role / "templates" / k / t_name
                    if k_dir.exists():
                        ver = str(args.get("version") or "").strip()
                        if ver and (k_dir / ver).exists():
                            found_dir, found_kind = k_dir / ver, k
                            break
                        vers = sorted(p for p in k_dir.iterdir() if p.is_dir() and p.name.startswith("v"))
                        if vers:
                            found_dir, found_kind = vers[-1], k
                            break
                if not found_dir:
                    return {"ok": False, "error": f"未找到模板 {q_role}/{t_name}"}
                readme_txt = (found_dir / "README.md").read_text(encoding="utf-8") if (found_dir / "README.md").exists() else ""
                meta_obj = read_json(found_dir / "meta.json") if (found_dir / "meta.json").exists() else {}
                recipe_obj = read_json(found_dir / "recipe.json") if (found_dir / "recipe.json").exists() else None
                return {
                    "ok": True,
                    "ref": f"{q_role}/{found_kind}/{t_name}/{found_dir.name}",
                    "readme": readme_txt[:2000],
                    "meta": meta_obj,
                    "recipe": recipe_obj,
                }

            if name == "search_page_scripts" and self._has_tool_access("search_page_scripts"):
                import re as _re
                import time as _time
                from urllib.parse import urljoin as _urljoin

                target_url = str(args["url"])
                kw_list = [str(k).strip() for k in (args.get("keywords") or []) if str(k).strip()][:8]
                extra_scripts = [str(u).strip() for u in (args.get("script_urls") or []) if str(u).strip()]
                max_scripts = max(1, min(8, int(args.get("max_scripts") or 6)))
                t_deadline = _time.monotonic() + 18.0
                hdrs_sp = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36",
                    "Accept": "text/html,application/javascript,*/*;q=0.8",
                    "Referer": target_url,
                }
                handlers_sp = []
                if self.proxy_url:
                    handlers_sp.append(urllib.request.ProxyHandler({"http": self.proxy_url, "https": self.proxy_url}))
                opener_sp = urllib.request.build_opener(*handlers_sp)

                def _fetch_txt(u: str, cap: int = 1_500_000) -> str:
                    rq = urllib.request.Request(u, headers=hdrs_sp, method="GET")
                    with opener_sp.open(rq, timeout=6.0) as rr:
                        return rr.read(cap).decode("utf-8", errors="replace")

                try:
                    html_txt = _fetch_txt(target_url, cap=1_000_000)
                except Exception as exc:
                    return {"ok": False, "error": f"拉取页面 HTML 失败：{exc}"}

                vendor_skip = ("moment", "jquery", "vue", "react", "lodash", "echarts", "lottie", "gtag", "baidu", "analytics", "polyfill", "swiper", "sentry")
                discovered_scripts: list[str] = list(extra_scripts)
                for m_sc in _re.finditer(r'<script[^>]+src=["\']([^"\']+)["\']', html_txt, flags=_re.I):
                    su = _urljoin(target_url, m_sc.group(1).strip())
                    low_su = su.lower()
                    if any(v in low_su for v in vendor_skip):
                        continue
                    if su not in discovered_scripts:
                        discovered_scripts.append(su)
                # Prefer app/api/flash/news/index scripts first
                priority_toks = ("flash", "news", "newest", "index", "app", "main", "api", "data")
                discovered_scripts.sort(key=lambda u: (0 if any(t in u.lower() for t in priority_toks) else 1, len(u)))

                api_re = _re.compile(r"https?://[A-Za-z0-9._-]+(?:/[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]*)?")
                hdr_re = _re.compile(r"(x-app-id|x-version|handleerror|pa-accept-language|x-csrf-token|x-xsrf-token|app-id)", flags=_re.I)
                api_tokens = ("api", "flash", "news", "newest", "list", "search", "query", "feed", "get_", "article", "job", "position", "quote", "stock", "/v1/", "/v2/")
                found_apis: list[str] = []
                header_clues: list[dict[str, str]] = []
                kw_hits: list[dict[str, str]] = []
                scanned: list[str] = []

                def _scan_blob(src_label: str, blob: str) -> None:
                    for am in api_re.finditer(blob):
                        cand_u = am.group(0).rstrip("',\"`);)}")
                        low_cu = cand_u.lower()
                        if any(skip in low_cu for skip in (".png", ".jpg", ".css", ".svg", ".woff", ".ico", "w3.org", "schemas.", "gstatic", "googleapis")):
                            continue
                        if any(t in low_cu for t in api_tokens) or any(k.lower() in low_cu for k in kw_list):
                            if cand_u not in found_apis and len(found_apis) < 40:
                                found_apis.append(cand_u[:220])
                    for hm in hdr_re.finditer(blob):
                        if len(header_clues) >= 16:
                            break
                        s_i = max(0, hm.start() - 40)
                        e_i = min(len(blob), hm.end() + 100)
                        header_clues.append({"source": src_label, "header": hm.group(1), "context": blob[s_i:e_i].replace("\n", " ")[:180]})
                    for kw in kw_list:
                        low_kw = kw.lower()
                        pos = blob.lower().find(low_kw)
                        if pos >= 0 and len(kw_hits) < 20:
                            s_i = max(0, pos - 80)
                            e_i = min(len(blob), pos + len(kw) + 120)
                            kw_hits.append({"source": src_label, "keyword": kw, "snippet": blob[s_i:e_i].replace("\n", " ")[:240]})

                _scan_blob("html", html_txt)
                for su in discovered_scripts[:max_scripts]:
                    if _time.monotonic() >= t_deadline:
                        break
                    try:
                        sc_txt = _fetch_txt(su, cap=1_500_000)
                        scanned.append(su)
                        _scan_blob(su.split("/")[-1][:40], sc_txt)
                    except Exception:
                        continue

                return {
                    "ok": True,
                    "scanned_scripts": scanned,
                    "total_candidate_scripts": len(discovered_scripts),
                    "candidate_api_urls": found_apis,
                    "header_clues": header_clues,
                    "keyword_hits": kw_hits,
                }

            if name == "http_probe" and self._has_tool_access("http_probe"):
                import http.cookiejar as _cj_mod
                url = str(args["url"])
                method = str(args.get("method") or "GET").upper()
                hdrs = {
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36",
                    **(args.get("headers") or {}),
                }
                raw_body = args.get("body")
                data_bytes = None
                if raw_body is not None and method == "POST":
                    ctype_req = next((str(v).lower() for k, v in hdrs.items() if k.lower() == "content-type"), "")
                    if isinstance(raw_body, dict) and "application/x-www-form-urlencoded" in ctype_req:
                        from urllib.parse import urlencode as _urlencode
                        data_bytes = _urlencode([(str(k), "" if v is None else str(v)) for k, v in raw_body.items()]).encode("utf-8")
                    elif isinstance(raw_body, (dict, list)):
                        data_bytes = json.dumps(raw_body, ensure_ascii=False).encode("utf-8")
                        if not any(k.lower() == "content-type" for k in hdrs):
                            hdrs["Content-Type"] = "application/json"
                    else:
                        data_bytes = str(raw_body).encode("utf-8")
                handlers = []
                if self.proxy_url:
                    handlers.append(urllib.request.ProxyHandler({"http": self.proxy_url, "https": self.proxy_url}))
                cj_probe = _cj_mod.CookieJar()
                bootstrap_url = str(args.get("bootstrap_url") or "").strip()
                if bootstrap_url:
                    handlers.append(urllib.request.HTTPCookieProcessor(cj_probe))
                opener = urllib.request.build_opener(*handlers)
                cookie_names: list[str] = []
                if bootstrap_url:
                    try:
                        b_req = urllib.request.Request(bootstrap_url, headers={"User-Agent": hdrs["User-Agent"]}, method="GET")
                        with opener.open(b_req, timeout=8.0) as _br:
                            _br.read(4096)
                        cookie_names = [ck.name for ck in cj_probe]
                    except Exception:
                        logger.debug("Cookie bootstrap probe failed for url=%s", url, exc_info=True)
                req = urllib.request.Request(url, data=data_bytes, headers=hdrs, method=method)
                try:
                    with opener.open(req, timeout=12.0) as resp:
                        st = getattr(resp, "status", 200)
                        ctype = resp.headers.get("Content-Type", "")
                        body = resp.read().decode("utf-8", errors="replace")
                except urllib.error.HTTPError as exc:
                    st = exc.code
                    ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
                    body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
                diag = classify_http_response(st, body, ctype)
                top_keys: list[str] = []
                is_jp = is_jsonp_text(body)
                if "json" in ctype.lower() or "javascript" in ctype.lower() or body.lstrip().startswith(("{", "[")) or is_jp:
                    try:
                        parsed = parse_json_or_jsonp(body)
                        if isinstance(parsed, dict):
                            top_keys = list(parsed.keys())
                        elif isinstance(parsed, list):
                            top_keys = [f"[array:{len(parsed)}]"]
                    except Exception:
                        logger.debug("Response body JSON parse skipped for url=%s", url, exc_info=True)
                return {"ok": True, "method": method, "status": st, "content_type": ctype, "is_jsonp": is_jp, "cookie_names": cookie_names, "diagnostic": diag, "body_length": len(body), "json_top_keys": top_keys, "preview": body[:1800]}

            if name == "verify_two_pages" and self._has_tool_access("verify_two_pages"):
                import copy as _copy
                import http.cookiejar
                from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
                from ..runner.cdp_runtime import infer_mapping_from_sample

                def get_by_path(obj: Any, path: str) -> Any:
                    if not path:
                        return None
                    ok_p, val_p = read_dotted_path(obj, path)
                    return val_p if ok_p else None

                def set_by_path(obj: dict[str, Any], path: str, val: Any) -> None:
                    parts = path.split(".")
                    cur: Any = obj
                    for p in parts[:-1]:
                        if not isinstance(cur.get(p), dict):
                            cur[p] = {}
                        cur = cur[p]
                    cur[parts[-1]] = val

                sc = dict(args.get("site_config") or {})
                base_url = str(sc.get("base_url") or "").rstrip("/")
                page_ep = str(sc.get("page_endpoint") or "")
                if not base_url or not page_ep:
                    return {"ok": False, "error": "site_config 必须包含 base_url 与 page_endpoint。"}
                method = str(sc.get("http_method") or "GET").upper()
                first_fmt = str(sc.get("first_page_format") or "json")
                pag_cfg = dict(sc.get("pagination") or {})
                pag_mode = str(pag_cfg.get("mode") or "offset_auto")
                hdrs = {
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36",
                    "Accept": "application/json, text/plain, text/html, */*",
                    **(sc.get("request_headers") or {}),
                }
                handlers: list[Any] = []
                if self.proxy_url:
                    handlers.append(urllib.request.ProxyHandler({"http": self.proxy_url, "https": self.proxy_url}))
                cj = http.cookiejar.CookieJar()
                handlers.append(urllib.request.HTTPCookieProcessor(cj))
                opener = urllib.request.build_opener(*handlers)

                csrf = sc.get("csrf_handshake")
                used_level = "L0"
                if isinstance(csrf, dict) and csrf.get("endpoint"):
                    used_level = "L1"
                    c_url = urljoin(base_url + "/", str(csrf["endpoint"]).lstrip("/"))
                    c_hdrs = {**hdrs, **(csrf.get("headers") or {})}
                    c_body = json.dumps(csrf.get("body") or {}).encode("utf-8") if str(csrf.get("method") or "POST").upper() == "POST" else None
                    if c_body is not None and not any(k.lower() == "content-type" for k in c_hdrs):
                        c_hdrs["Content-Type"] = "application/json"
                    creq = urllib.request.Request(c_url, data=c_body, headers=c_hdrs, method=str(csrf.get("method") or "POST").upper())
                    with opener.open(creq, timeout=12.0) as cr:
                        ctext = cr.read().decode("utf-8", errors="replace")
                    tok = None
                    try:
                        tok = get_by_path(parse_json_or_jsonp(ctext), str(csrf.get("token_path") or "data.token"))
                    except Exception:
                        logger.debug("CSRF JSON token parse failed for endpoint=%s", csrf.get("endpoint"), exc_info=True)
                    if not tok and csrf.get("cookie_name"):
                        for ck in cj:
                            if ck.name == csrf["cookie_name"]:
                                tok = ck.value
                                break
                    if tok:
                        hdrs[str(csrf.get("header_name") or "x-csrf-token")] = str(tok)

                def _parse_resp(raw_text: str) -> dict[str, Any]:
                    if first_fmt == "html_table":
                        return {"items": extract_html_table_rows(raw_text)}
                    if first_fmt == "embedded_json":
                        sel = str(sc.get("selector") or "script#__NEXT_DATA__")
                        parsed_emb = extract_embedded_json(raw_text, sel)
                        return parsed_emb if isinstance(parsed_emb, dict) else {"items": parsed_emb}
                    parsed_j = parse_json_or_jsonp(raw_text)
                    return parsed_j if isinstance(parsed_j, dict) else {"items": parsed_j}

                detected_jsonp = False

                def _fetch_page(page_idx: int, *, cursor_val: Any = None) -> tuple[int, dict[str, Any]]:
                    nonlocal detected_jsonp
                    url = urljoin(base_url + "/", page_ep.lstrip("/")) if not page_ep.startswith("http") else page_ep
                    p_param = sc.get("page_param")
                    p_body_key = sc.get("page_body_key")
                    off_param = sc.get("offset_param")
                    off_key = sc.get("offset_body_key")
                    cursor_param = sc.get("cursor_param")
                    cursor_body_key = sc.get("cursor_body_key")
                    step = int(sc.get("offset_step") or 0)
                    body_tpl = sc.get("request_body_template")
                    req_body = _copy.deepcopy(body_tpl) if isinstance(body_tpl, dict) else None
                    ctype_hdr = next((str(v).lower() for k, v in hdrs.items() if k.lower() == "content-type"), "")
                    is_form = sc.get("body_format") == "form" or "application/x-www-form-urlencoded" in ctype_hdr

                    if method == "POST":
                        req_body = req_body or {}
                        if cursor_val is not None and cursor_body_key:
                            set_by_path(req_body, str(cursor_body_key), cursor_val)
                        elif off_key:
                            base_off = int(get_by_path(req_body, str(off_key)) or 0)
                            set_by_path(req_body, str(off_key), base_off + (page_idx - 1) * (step or 20))
                        elif p_body_key:
                            base_p = int(get_by_path(req_body, str(p_body_key)) or sc.get("page_base", 1))
                            set_by_path(req_body, str(p_body_key), base_p + (page_idx - 1))
                        elif p_param:
                            base_p = int(get_by_path(req_body, str(p_param)) or sc.get("page_base", 1))
                            set_by_path(req_body, str(p_param), base_p + (page_idx - 1))
                        if is_form:
                            data_b = urlencode([(str(k), "" if v is None else str(v)) for k, v in req_body.items()]).encode("utf-8")
                            if not any(k.lower() == "content-type" for k in hdrs):
                                hdrs["Content-Type"] = "application/x-www-form-urlencoded"
                        else:
                            data_b = json.dumps(req_body, ensure_ascii=False).encode("utf-8")
                            if not any(k.lower() == "content-type" for k in hdrs):
                                hdrs["Content-Type"] = "application/json"
                        rq = urllib.request.Request(url, data=data_b, headers=hdrs, method="POST")
                    else:
                        pu = urlparse(url)
                        qs = dict(parse_qsl(pu.query, keep_blank_values=True))
                        if cursor_val is not None and cursor_param:
                            qs[str(cursor_param)] = str(cursor_val)
                        elif off_param:
                            base_off = int(qs.get(str(off_param)) or 0)
                            qs[str(off_param)] = str(base_off + (page_idx - 1) * (step or 20))
                        elif p_param:
                            base_p = int(qs.get(str(p_param)) or sc.get("page_base", 1))
                            qs[str(p_param)] = str(base_p + (page_idx - 1) * (step if step > 1 and off_key else 1))
                        elif off_key:
                            base_off = int(qs.get(str(off_key)) or 0)
                            qs[str(off_key)] = str(base_off + (page_idx - 1) * (step or 20))
                        url_q = urlunparse(pu._replace(query=urlencode(qs)))
                        rq = urllib.request.Request(url_q, headers=hdrs, method="GET")
                    try:
                        with opener.open(rq, timeout=12.0) as rr:
                            raw_txt = rr.read().decode("utf-8", errors="replace")
                            if first_fmt == "json" and is_jsonp_text(raw_txt):
                                detected_jsonp = True
                            return getattr(rr, "status", 200), _parse_resp(raw_txt)
                    except urllib.error.HTTPError as exc:
                        return exc.code, {}

                st1, d1 = _fetch_page(1)
                items_path = "items" if first_fmt == "html_table" else str(sc.get("items_path") or "items")
                id_field = str(sc.get("item_id_field") or "id")
                total_path = str(sc.get("total_path") or "")
                items1 = get_by_path(d1, items_path) or []
                if not isinstance(items1, list):
                    items1 = []

                single_page_mode = (pag_mode == "page" and pag_cfg.get("pages") == [1]) or first_fmt in ("html_table", "embedded_json")
                if pag_mode == "item_cursor":
                    c_field = str(pag_cfg.get("cursor_source_field") or "time")
                    direction = str(pag_cfg.get("direction") or "older").lower()
                    selector = str(pag_cfg.get("cursor_selector") or ("min" if direction == "older" else "last")).lower()
                    c_vals = [str(v).strip() for it in items1 if isinstance(it, dict) and (v := get_by_path(it, c_field)) is not None and str(v).strip()]
                    next_cur = (min(c_vals) if selector == "min" else (max(c_vals) if selector == "max" else c_vals[-1])) if c_vals else None
                    if next_cur:
                        if not (sc.get("cursor_param") or pag_cfg.get("cursor_param") or sc.get("cursor_body_key") or pag_cfg.get("cursor_body_key")):
                            sc["cursor_param"] = "max_time"
                        sc.setdefault("cursor_param", pag_cfg.get("cursor_param") or "max_time")
                        st2, d2 = _fetch_page(2, cursor_val=next_cur)
                    else:
                        st2, d2 = st1, {}
                elif pag_mode == "cursor":
                    next_path = str(sc.get("next_path") or "next")
                    next_cur = get_by_path(d1, next_path)
                    if next_cur is not None and str(next_cur).strip():
                        st2, d2 = _fetch_page(2, cursor_val=next_cur)
                    else:
                        st2, d2 = st1, {}
                elif pag_mode == "offset_query":
                    sc.setdefault("offset_param", pag_cfg.get("offset_param") or "skip")
                    sc.setdefault("offset_step", int(pag_cfg.get("offset_step") or sc.get("offset_step") or 20))
                    st2, d2 = _fetch_page(2)
                elif single_page_mode and not (sc.get("page_param") or sc.get("page_body_key") or sc.get("offset_param") or sc.get("offset_body_key")):
                    st2, d2 = st1, {}
                else:
                    st2, d2 = _fetch_page(2)

                items2 = get_by_path(d2, items_path) or []
                if not isinstance(items2, list):
                    items2 = []
                ids1 = [rid for it in items1 if (rid := extract_item_id(it, id_field))]
                ids2 = [rid for it in items2 if (rid := extract_item_id(it, id_field))]
                declared_total = get_by_path(d1, total_path) if total_path else None
                try:
                    declared_total_int = int(declared_total) if declared_total is not None else None
                except Exception:
                    declared_total_int = None
                new_p2_ids = [i for i in ids2 if i not in set(ids1)]
                single_page_complete = (
                    (declared_total_int is not None and len(ids1) >= declared_total_int and len(ids1) > 0)
                    or (single_page_mode and len(ids1) >= 2)
                    or (not ids2 and st2 == 200 and len(ids1) >= 2)
                )
                ok_2p = bool(st1 == 200 and ids1 and (bool(new_p2_ids) or single_page_complete))
                if not ok_2p:
                    return {
                        "ok": False,
                        "verified": False,
                        "status_p1": st1,
                        "status_p2": st2,
                        "page1_count": len(ids1),
                        "page2_count": len(ids2),
                        "new_p2_count": len(new_p2_ids),
                        "declared_total": declared_total_int,
                        "reason": "未通过双页不重复校验：请检查 HTTP 方法、first_page_format、items_path、item_id_field 或分页参数。",
                    }
                if detected_jsonp and first_fmt == "json":
                    sc["first_page_format"] = "jsonp"
                else:
                    sc.setdefault("first_page_format", first_fmt)
                sc.setdefault("details_required", False)
                sc.setdefault("pagination", {"mode": "page", "pages": [1]} if (single_page_complete and not new_p2_ids) else {"mode": pag_mode or "offset_auto", "max_pages": 200})
                sc.setdefault("retry_timeout", 1)
                raw_mh = args.get("mapping_hint")
                if isinstance(raw_mh, str):
                    try:
                        parsed_mh = json.loads(raw_mh)
                        raw_mh = parsed_mh if isinstance(parsed_mh, dict) else None
                    except Exception:
                        raw_mh = None
                final_mapping = raw_mh if (isinstance(raw_mh, dict) and raw_mh and all(isinstance(v, dict) for v in raw_mh.values())) else {}
                inferred_fields = None
                if not final_mapping and items1:
                    inf = infer_mapping_from_sample(items1[0], items1, domain=str(args.get("domain") or "general"))
                    final_mapping = inf["mapping_hint"]
                    inferred_fields = inf["inferred_fields"]
                plan = {
                    "ok": True,
                    "ready_for_build": True,
                    "probe_react_recovered": True,
                    "downgraded_to_l0": True,
                    "used_level": used_level,
                    "entry_url": str(sc.get("entry_url") or base_url),
                    "ats_detected": str(args.get("ats_detected") or "react_verified_json_api"),
                    "runtime_levels": {"list": used_level, "detail": "inline_in_list"},
                    "required_capabilities": ["http", "http_session"] if used_level == "L1" else ["http"],
                    "templates_used": [str(args.get("template_ref") or "probe/composite/page_json_api/v1")],
                    "first_ids": ids1[:5],
                    "second_ids": ids2[:5],
                    "unique_2pages_count": len(dict.fromkeys(ids1 + ids2)),
                    "declared_total": declared_total_int,
                    "page1_count": len(ids1),
                    "page2_count": len(ids2),
                    "page2_verified": True,
                    "sample_item": items1[0] if items1 else None,
                    "item_id_field": id_field,
                    "inferred_fields": inferred_fields,
                    "site_config": sc,
                    "mapping_hint": final_mapping,
                    "unresolved_limitations": [],
                    **({"recovered_by": "js_reverse", "js_reverse_endpoint_discovered": True} if self.role == "js_reverse" else {}),
                }
                write_json(self.out_dir / "plan.json", plan)
                return {
                    "ok": True,
                    "verified": True,
                    "saved_to": str(self.out_dir / "plan.json"),
                    "page1_count": len(ids1),
                    "page2_count": len(ids2),
                    "unique_2pages_count": plan["unique_2pages_count"],
                    "declared_total": declared_total_int,
                    "first_ids": ids1[:5],
                    "second_ids": ids2[:5],
                }

            if name == "run_cdp_probe" and self.role == "probe":
                res = run_full_downgrade_probe(
                    str(args["url"]),
                    is_mokahr=bool(args.get("is_mokahr", False)),
                    wait_sec=12.0,
                    proxy_url=self.proxy_url,
                )
                write_json(self.out_dir / "cdp_probe_raw.json", res)
                return {
                    "ok": bool(res.get("ok")),
                    "saved_to": str(self.out_dir / "cdp_probe_raw.json"),
                    "chosen_level": res.get("chosen_level"),
                    "captured_item_count": res.get("captured_item_count"),
                    "page2_verified": res.get("page2_verified"),
                    "declared_total": res.get("declared_total"),
                    "l0_downgrade_ok": bool((res.get("l0_downgrade") or {}).get("ok")),
                    "encrypted_apis_count": len(res.get("encrypted_apis") or []),
                }

            if name == "trace_js_decrypt" and self.role == "js_reverse":
                res = trace_js_decrypt_via_cdp(
                    str(args["url"]),
                    encrypted_api=args.get("encrypted_api"),
                    is_mokahr=bool(args.get("is_mokahr", False)),
                    wait_sec=12.0,
                    proxy_url=self.proxy_url,
                )
                write_json(self.out_dir / "decrypt_report.json", res)
                return {"ok": True, "saved_to": str(self.out_dir / "decrypt_report.json"), "reproducible_offline": res.get("reproducible_offline"), "caller": res.get("caller"), "cipher_analysis": res.get("cipher_analysis")}

            if name == "fetch_script_snippet" and self._has_tool_access("fetch_script_snippet"):
                script_url = str(args["script_url"])
                radius = max(100, min(900, int(args.get("radius") or 600)))
                req = urllib.request.Request(
                    script_url,
                    headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36"},
                    method="GET",
                )
                handlers = [urllib.request.ProxyHandler({"http": self.proxy_url, "https": self.proxy_url})] if self.proxy_url else []
                with urllib.request.build_opener(*handlers).open(req, timeout=15.0) as resp:
                    code = resp.read().decode("utf-8", errors="replace")
                snippet = ""
                line = args.get("line")
                col = args.get("column")
                kw = str(args.get("keyword") or "").strip()
                if line:
                    lines = code.splitlines()
                    li = max(0, min(len(lines) - 1, int(line) - 1))
                    row = lines[li] if lines else ""
                    ci = max(0, int(col or 1) - 1)
                    snippet = row[max(0, ci - radius) : ci + radius]
                elif kw:
                    pos = code.find(kw)
                    if pos >= 0:
                        snippet = code[max(0, pos - radius) : pos + len(kw) + radius]
                if not snippet:
                    snippet = code[: min(2000, radius * 2)]
                return {"ok": True, "script_url": script_url, "total_length": len(code), "snippet": snippet[:2000]}

            if name == "test_offline_decrypt" and self._has_tool_access("test_offline_decrypt"):
                import base64 as _b64
                from ..runner.crypto_decrypt import decrypt_aes_cbc_pkcs7
                algo = str(args.get("algorithm") or "aes_cbc_pkcs7")
                ct = str(args.get("ciphertext") or "")
                try:
                    if algo == "base64_utf8":
                        pt = _b64.b64decode(ct + "=" * (-len(ct) % 4)).decode("utf-8", errors="replace")
                    else:
                        pt = decrypt_aes_cbc_pkcs7(ct, str(args.get("key") or ""), str(args.get("iv") or ""))
                    is_json = False
                    top_keys: list[str] = []
                    try:
                        pj = json.loads(pt)
                        is_json = True
                        if isinstance(pj, dict):
                            top_keys = list(pj.keys())[:16]
                    except Exception:
                        logger.debug("Decrypted plaintext is not JSON (algo=%s)", algo, exc_info=True)
                    return {"ok": True, "algorithm": algo, "is_json": is_json, "json_top_keys": top_keys, "plaintext_preview": pt[:1200]}
                except Exception as exc:
                    return {"ok": False, "algorithm": algo, "error": str(exc)}

            if name == "inspect_batch_anomalies" and self._has_tool_access("inspect_batch_anomalies"):
                bdir = self.sandbox.check_read(
                    self.role,
                    self._resolve_path(args["batch_dir"]),
                    ticket_id=self.ticket_id,
                    authorized_inputs=self.authorized_inputs,
                )
                q = read_json(bdir / "quality.json") if (bdir / "quality.json").exists() else {}
                a = read_json(bdir / "anomalies.json") if (bdir / "anomalies.json").exists() else {}
                return {"ok": True, "quality": q, "anomalies": a}

            if name == "inspect_record_raw" and self._has_tool_access("inspect_record_raw"):
                bdir = self.sandbox.check_read(
                    self.role,
                    self._resolve_path(args["batch_dir"]),
                    ticket_id=self.ticket_id,
                    authorized_inputs=self.authorized_inputs,
                )
                bid = str(args["business_id"])
                raws = [r for r in read_jsonl(bdir / "records.jsonl") if str(r.get("business_id") or "") == bid]
                cleans = [r for r in read_jsonl(bdir / "clean.jsonl") if str(r.get("job_id") or r.get("news_id") or r.get("id") or "") == bid]
                return {"ok": True, "business_id": bid, "raw_records": raws, "clean_records": cleans}

            if name == "run_offline_replay" and self._has_tool_access("run_offline_replay"):
                pkg_dir = self.sandbox.check_read(
                    self.role,
                    self._resolve_path(args["package_dir"]),
                    ticket_id=self.ticket_id,
                    authorized_inputs=self.authorized_inputs,
                )
                in_dir = self.sandbox.check_read(
                    self.role,
                    self._resolve_path(args["input_batch_dir"]),
                    ticket_id=self.ticket_id,
                    authorized_inputs=self.authorized_inputs,
                )
                override = args.get("mapping_override")
                use_pkg = pkg_dir
                if isinstance(override, dict) and override:
                    cand_pkg = self.out_dir / "candidate_replay_pkg"
                    if cand_pkg.exists():
                        import shutil
                        shutil.rmtree(cand_pkg)
                    target = read_json(pkg_dir / "target.json")
                    site_cfg = read_json(pkg_dir / "config" / "site.json")
                    dispatch_cfg = read_json(pkg_dir / "config" / "dispatch.json")
                    mapping_cfg = read_json(pkg_dir / "rules" / "mapping.json")
                    keywords_cfg = read_json(pkg_dir / "rules" / "keywords.json")
                    manifest = read_json(pkg_dir / "manifest.json")
                    new_mapping = dict(mapping_cfg)
                    if "fields" in override and isinstance(override["fields"], dict):
                        new_mapping["fields"] = override["fields"]
                        if "rule_version" in override:
                            new_mapping["rule_version"] = override["rule_version"]
                    else:
                        merged_fields = dict(mapping_cfg.get("fields") or {})
                        merged_fields.update(override)
                        new_mapping["fields"] = merged_fields
                    exp_path = (pkg_dir / target["sample_ref"]) if target.get("sample_ref") and (pkg_dir / target["sample_ref"]).exists() else None
                    fix_dir = (pkg_dir / "fixtures") if (pkg_dir / "fixtures").exists() else None
                    build_package(
                        cand_pkg,
                        target=target,
                        site_cfg=site_cfg,
                        dispatch_cfg=dispatch_cfg,
                        mapping_cfg=new_mapping,
                        keywords_cfg=keywords_cfg,
                        flow_version=str(manifest.get("flow_version", "v1")) + "_cand",
                        template_versions=manifest.get("template_versions"),
                        required_capabilities=manifest.get("required_capabilities"),
                        fixtures_dir=fix_dir,
                        expected_jsonl_path=exp_path,
                    )
                    use_pkg = cand_pkg
                    self.last_replay_candidate_dir = str(cand_pkg)
                with tempfile.TemporaryDirectory(prefix="tool_replay_") as tmp:
                    rep = replay(use_pkg, in_dir, Path(tmp))
                    q = read_json(Path(rep["batch_dir"]) / "quality.json")
                return {
                    "ok": True,
                    "site_requests": rep["site_requests"],
                    "model_calls": rep["model_calls"],
                    "candidate_package_dir": str(use_pkg),
                    "exit_code": q["exit_code"],
                    "reasons": q["reasons"],
                    "source_missing": q["source_missing"],
                    "clean_missing": q["clean_missing"],
                    "expected_check": q.get("expected_check"),
                }

            if name == "query_source_records" and self._has_tool_access("query_source_records"):
                bdir = self.sandbox.check_read(
                    self.role,
                    self._resolve_path(args["batch_dir"]),
                    ticket_id=self.ticket_id,
                    authorized_inputs=self.authorized_inputs,
                )
                limit = max(1, min(50, int(args.get("limit") or 20)))
                kw = str(args.get("keyword") or "").strip().lower()
                q = read_json(bdir / "quality.json") if (bdir / "quality.json").exists() else {}
                rows = read_jsonl(bdir / "clean.jsonl") if (bdir / "clean.jsonl").exists() else []
                if kw:
                    rows = [r for r in rows if kw in json.dumps(r, ensure_ascii=False).lower()]
                field_counts: dict[str, int] = {}
                for r in rows:
                    for k, v in r.items():
                        if v is not None and (not isinstance(v, (str, list, dict)) or len(v) > 0):
                            field_counts[k] = field_counts.get(k, 0) + 1
                return {
                    "ok": True,
                    "batch_dir": str(bdir),
                    "total_matched": len(rows),
                    "quality_summary": {
                        "exit_code": q.get("exit_code"),
                        "unique_records": q.get("unique_records"),
                        "source_missing": q.get("source_missing"),
                        "clean_missing": q.get("clean_missing"),
                    },
                    "field_non_empty_counts": field_counts,
                    "samples": rows[:limit],
                }

            if name == "run_template_tests" and self.role == "template_curator":
                cand = self.sandbox.check_read(
                    self.role,
                    self._resolve_path(args["candidate_dir"]),
                    ticket_id=self.ticket_id,
                    authorized_inputs=self.authorized_inputs,
                )
                return {"ok": True, **self.templates.run_template_tests(cand)}

            if name == "admit_template" and self.role == "template_curator":
                cand = self.sandbox.check_read(
                    self.role,
                    self._resolve_path(args["candidate_dir"]),
                    ticket_id=self.ticket_id,
                    authorized_inputs=self.authorized_inputs,
                )
                res = self.templates.admit_template(
                    str(args["target_role"]),
                    kind=str(args["kind"]),
                    name=str(args["name"]),
                    version=str(args["version"]),
                    candidate_dir=cand,
                    depends_on=args.get("depends_on"),
                )
                return {"ok": bool(res.get("admitted")), **res}

            if name == "finish_task":
                passed, err = self.handoff_checker(self.role, self.ticket, args)
                if not passed:
                    return {"ok": False, "handoff_rejected": True, "error": err}
                self.finished_payload = dict(args)
                return {"ok": True, "accepted": True, "status": args.get("status")}

            return {"ok": False, "error": f"未知或当前角色未授权的工具：{name}"}
        except SandboxPermissionError as exc:
            return {"ok": False, "permission_denied": True, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def run_agent_tool_loop(
    *,
    project_root: Path,
    session_dir: Path,
    role: str,
    ticket: dict[str, Any],
    prompt_text: str,
    user_task_message: str,
    llm_cfg: dict[str, Any] | None = None,
    llm_fn: Callable[..., dict[str, Any]] | None = None,
    max_steps: int | None = None,
    proxy_url: str | None = None,
    tool_profile: str | None = None,
    handoff_checker: Callable[[str, dict[str, Any], dict[str, Any]], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Drive a bounded multi-step OpenAI-compatible ReAct tool loop with full event logging."""
    resolved_max_steps = max(1, int(max_steps if max_steps is not None else ((llm_cfg or {}).get("max_steps") or 24)))
    tools = get_tools_for_role(role, tool_profile=tool_profile)
    sys_prompt = build_runtime_system_prompt(role, prompt_text, ticket, available_tools=tools)
    executor = AgentToolExecutor(
        project_root=project_root,
        role=role,
        ticket=ticket,
        proxy_url=proxy_url,
        tool_profile=tool_profile,
        handoff_checker=handoff_checker,
    )
    events_path = session_dir / "events.jsonl"
    ticket_id = str(ticket.get("ticket_id") or "")

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_task_message},
    ]

    caller = llm_fn or (
        lambda **kw: chat_completion(
            base_url=llm_cfg["base_url"],  # type: ignore[index]
            api_key=llm_cfg["api_key"],  # type: ignore[index]
            model=llm_cfg["model"],  # type: ignore[index]
            reasoning_effort=llm_cfg.get("reasoning_effort") if llm_cfg else None,
            timeout_sec=int((llm_cfg or {}).get("timeout_sec", 120)),
            **kw,
        )
    )

    tool_trace: list[dict[str, Any]] = []
    for step in range(1, resolved_max_steps + 1):
        resp = caller(messages=messages, tools=tools)
        msg = (resp.get("choices") or [{}])[0].get("message") or {}
        tool_calls = msg.get("tool_calls") or []
        content = msg.get("content")

        assistant_msg: dict[str, Any] = {"role": "assistant", "content": content}
        if tool_calls:
            assistant_msg["tool_calls"] = tool_calls
        if msg.get("reasoning_content") is not None:
            assistant_msg["reasoning_content"] = msg["reasoning_content"]
        messages.append(assistant_msg)

        if not tool_calls:
            # If the model responded without calling finish_task, prompt it once to conclude properly
            if step == resolved_max_steps:
                return {
                    "completed": False,
                    "steps": step,
                    "tool_trace": tool_trace,
                    "finish": {
                        "status": "blocked",
                        "decision": "达到最大推理步数仍未调用 finish_task。",
                        "basis": str(content or "")[:600],
                    },
                }
            messages.append(
                {
                    "role": "user",
                    "content": "请继续调用工具完成必要取证，或调用 `finish_task` 提交最终结构化结果。",
                }
            )
            continue

        for tc in tool_calls:
            tc_id = str(tc.get("id") or f"call_{step}")
            fn = tc.get("function") or {}
            fname = str(fn.get("name") or "")
            raw_args = fn.get("arguments")
            if isinstance(raw_args, dict):
                fargs = raw_args
            elif isinstance(raw_args, str) and raw_args.strip():
                try:
                    fargs = json.loads(raw_args)
                except Exception as exc:
                    fargs = {}
                    res = {"ok": False, "error": f"工具参数 JSON 解析失败：{exc}"}
                    append_jsonl(
                        events_path,
                        {
                            "type": "tool_result",
                            "timestamp": utc_now_iso(),
                            "data": {"ticket_id": ticket_id, "role": role, "step": step, "tool": fname, "ok": False, "result": res},
                        },
                    )
                    messages.append({"role": "tool", "tool_call_id": tc_id, "name": fname, "content": json.dumps(res, ensure_ascii=False)})
                    continue
            else:
                fargs = {}

            append_jsonl(
                events_path,
                {
                    "type": "tool_call",
                    "timestamp": utc_now_iso(),
                    "data": {"ticket_id": ticket_id, "role": role, "step": step, "tool": fname, "args": fargs},
                },
            )
            res = executor.execute(fname, fargs)
            compact_res = json.dumps(res, ensure_ascii=False)
            if len(compact_res) > 4000:
                compact_res = compact_res[:4000] + "...(truncated)"
            append_jsonl(
                events_path,
                {
                    "type": "tool_result",
                    "timestamp": utc_now_iso(),
                    "data": {"ticket_id": ticket_id, "role": role, "step": step, "tool": fname, "ok": bool(res.get("ok")), "summary": compact_res[:500]},
                },
            )
            tool_trace.append({"step": step, "tool": fname, "args": fargs, "ok": bool(res.get("ok")), "result": res})
            messages.append({"role": "tool", "tool_call_id": tc_id, "name": fname, "content": compact_res})

            if executor.finished_payload is not None:
                return {
                    "completed": True,
                    "steps": step,
                    "tool_trace": tool_trace,
                    "finish": executor.finished_payload,
                    "candidate_package_dir": executor.last_replay_candidate_dir,
                }

    return {
        "completed": False,
        "steps": resolved_max_steps,
        "tool_trace": tool_trace,
        "finish": {
            "status": "blocked",
            "decision": f"达到最大步数上限（{resolved_max_steps}）未完成交接。",
            "basis": f"共执行 {len(tool_trace)} 次工具调用。",
        },
    }
