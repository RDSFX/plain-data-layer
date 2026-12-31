"""Deterministic blueprint classifier & zero-LLM fast-path artifact compiler.

When `probe` (or `js_reverse`) produces a verified `plan.json` matching a known blueprint,
this module compiles `site_cfg`, `dispatch_cfg`, `mapping_cfg`, `keywords_cfg`, and
`template_versions` deterministically with ZERO LLM calls.
Non-standard sites fall through to `manual_review` for multi-step specialist Tool-Calling.
"""

from __future__ import annotations

from typing import Any

from .local_scheduler import decide_dispatch_strategy

SUPPORTED_BLUEPRINTS = {
    "tencent_career_api": "probe/composite/page_json_api/v1",
    "feishu_hire": "probe/composite/feishu_hire/v1",
    "beisen_zhiye": "probe/composite/beisen_zhiye/v1",
    "mokahr_spa": "probe/composite/mokahr_spa/v1",
    "xhr_downgraded_l0": "probe/composite/page_json_api/v1",
    "xhr_downgraded_l1_csrf": "probe/composite/csrf_auto_downgrade/v1",
    "jobs_cursor": "probe/composite/jobs_cursor/v1",
    "page_json_api": "probe/composite/page_json_api/v1",
    "static_header_json_api": "probe/composite/static_header_json_api/v1",
    "item_cursor_stream": "probe/composite/item_cursor_stream/v1",
    "offset_skip_take_api": "probe/composite/offset_skip_take_api/v1",
    "ssr_html_list": "probe/composite/ssr_html_list/v1",
    "js_data_script_feed": "probe/composite/js_data_script_feed/v1",
    "react_verified_json_api": "probe/composite/static_header_json_api/v1",
}


def classify_probe_blueprint(plan: dict[str, Any]) -> dict[str, Any]:
    """Classify whether a probe plan qualifies for the zero-LLM blueprint fast path."""
    if not isinstance(plan, dict) or not plan.get("ready_for_build"):
        return {
            "supported": False,
            "blueprint_id": "manual_review",
            "reason": "探测报告未达 ready_for_build=true，需人工或专职 Agent 多步排查。",
        }

    site_cfg = plan.get("site_config")
    if not isinstance(site_cfg, dict) or not site_cfg:
        return {
            "supported": False,
            "blueprint_id": "manual_review",
            "reason": "探测报告缺少可执行 site_config。",
        }

    ats = str(plan.get("ats_detected") or "").strip()
    if ats in SUPPORTED_BLUEPRINTS:
        return {
            "supported": True,
            "blueprint_id": ats,
            "template_ref": SUPPORTED_BLUEPRINTS[ats],
            "reason": f"命中标准蓝图 {ats}，可走零 LLM 确定性快车道出包。",
        }

    # Mock / fixture cursor plan produced by run_probe_ticket (has site_config + pagination.mode == cursor)
    if (site_cfg.get("pagination") or {}).get("mode") == "cursor" and site_cfg.get("selector"):
        return {
            "supported": True,
            "blueprint_id": "jobs_cursor",
            "template_ref": SUPPORTED_BLUEPRINTS["jobs_cursor"],
            "reason": "命中静态内嵌 JSON + 游标分页标准蓝图，可走零 LLM 快车道出包。",
        }

    if (site_cfg.get("pagination") or {}).get("mode") in ("page", "offset_auto", "offset_query", "item_cursor", "cursor") and site_cfg.get("page_endpoint"):
        return {
            "supported": True,
            "blueprint_id": "page_json_api",
            "template_ref": SUPPORTED_BLUEPRINTS["page_json_api"],
            "reason": "命中标准参数化分页蓝图，可走零 LLM 快车道出包。",
        }

    return {
        "supported": False,
        "blueprint_id": "manual_review",
        "reason": f"未匹配内置标准蓝图（ats_detected={ats or 'unknown'}），转入定制开发流程。",
    }


def compile_blueprint_artifacts(
    target: dict[str, Any],
    plan: dict[str, Any],
    *,
    constraints: dict[str, Any] | None = None,
    flow_version: str = "v1",
    nodes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Deterministically compile build/schedule/clean artifacts from a verified blueprint plan."""
    bp = classify_probe_blueprint(plan)
    site_cfg = dict(plan["site_config"])
    dispatch_cfg = decide_dispatch_strategy(
        site_cfg,
        target=target,
        nodes=nodes,
        constraints=constraints,
        independent_pages=plan.get("independent_pages"),
    )

    source_id = str(target.get("source_id") or "source")
    dom = str(target.get("domain") or "recruitment")
    raw_mh = plan.get("mapping_hint")
    mapping_fields: dict[str, dict[str, Any]] = (
        {str(k): dict(v) for k, v in raw_mh.items() if isinstance(v, dict)}
        if isinstance(raw_mh, dict) and raw_mh
        else {
            "job_id": {"source": "list", "path": "id"},
            "title": {"source": "list", "path": "name"},
            "cities": {"source": "list", "path": "city"},
            "require": {"source": "detail", "path": "requirement"},
        }
    )

    # Align declared target["fields"] with mapping_fields using direct single-sample inference when needed
    t_fields = target.get("fields") or {}
    if isinstance(t_fields, dict) and t_fields and dom != "recruitment":
        pk_candidates = [str(k) for k in (target.get("key") or []) if str(k) != "source_id"]
        pk_field = pk_candidates[0] if pk_candidates else "item_id"
        id_path = str(
            (mapping_fields.get(pk_field) or {}).get("path")
            or (mapping_fields.get("item_id") or {}).get("path")
            or site_cfg.get("item_id_field")
            or plan.get("item_id_field")
            or "id"
        )
        if pk_field in t_fields and pk_field not in mapping_fields:
            mapping_fields[pk_field] = {"source": "list", "path": id_path}
        if "title" in t_fields and "title" not in mapping_fields and isinstance(plan.get("sample_item"), dict):
            from ..runner.cdp_runtime import infer_mapping_from_sample
            inf_map = infer_mapping_from_sample(plan["sample_item"], domain=dom).get("mapping_hint") or {}
            if isinstance(inf_map.get("title"), dict):
                mapping_fields["title"] = dict(inf_map["title"])
            for fk, frule in inf_map.items():
                if fk == "item_id" and pk_field != "item_id":
                    continue
                if fk not in mapping_fields and isinstance(frule, dict):
                    mapping_fields[fk] = dict(frule)

    mapping_cfg = {
        "rule_version": f"{source_id}-map-{flow_version}",
        "fields": mapping_fields,
    }
    if dom == "recruitment":
        kw_terms = list((constraints or {}).get("terms", ["SQL"]))
        kw_fields = ["require", "title"]
    else:
        kw_terms = list((constraints or {}).get("terms", []))
        t_fields = target.get("fields") or {}
        kw_fields = ["title"] if "title" in t_fields else [k for k, v in t_fields.items() if v == "string"][:2]
    keywords_cfg = {
        "rule_version": f"{source_id}-kw-{flow_version}",
        "terms": kw_terms,
        "fields": kw_fields,
    }

    tpl_probe = (plan.get("templates_used") or [bp.get("template_ref") or "jobs_cursor/v1"])[0]
    tpl_build = (
        "probe/composite/mokahr_spa/v1"
        if site_cfg.get("collection_mode") == "mokahr_cdp"
        else "build/composite/list_with_details/v1"
    )
    return {
        "fast_path": True,
        "blueprint": bp,
        "site_cfg": site_cfg,
        "dispatch_cfg": dispatch_cfg,
        "mapping_cfg": mapping_cfg,
        "keywords_cfg": keywords_cfg,
        "template_versions": {
            "probe": tpl_probe,
            "build": tpl_build,
            "schedule": "local_scheduler/v1",
            "execute": "run_batch/v1",
            "clean": "clean_record/v1",
            "inspect": "inspect_batch/v1",
        },
    }
