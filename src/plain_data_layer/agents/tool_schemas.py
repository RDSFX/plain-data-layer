"""Tool JSON schemas, role-tool bindings, runtime prompt builder, and handoff checks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..runner.utils import read_json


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
