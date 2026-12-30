"""Shared, offline evidence checks for the CDP report and blueprint analyzer."""
from __future__ import annotations

import json
from pathlib import Path
import sys

import yaml

_ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_ROOT), str(_ROOT / "0-dispatch")]
import dispatch_routes
from dataflow.quality import same_batch, sample_passed
from dataflow.snapshots import read_json


TIERS = ("tier1_bare_http", "tier2_with_headers", "tier3_with_cookies")


def sample_in_list(data, sample):
    """Only a record in an array is list evidence. An echoed search term is not."""
    if isinstance(data, dict):
        return any(sample_in_list(value, sample) for value in data.values())
    if isinstance(data, list):
        return any(isinstance(item, dict) and sample in json.dumps(item, ensure_ascii=False)
                   for item in data)
    return False


def match_body(body, sample):
    if not body or not sample:
        return False, False
    try:
        data = json.loads(body)
    except ValueError:
        return sample in body, False
    in_list = sample_in_list(data, sample)
    return in_list or sample in json.dumps(data, ensure_ascii=False), in_list


def ordering_evidence(first_body, replay_body, sample):
    """Compare already captured requests without adding traffic or reporting individual IDs."""
    unknown = {"ordering": "unverified", "scope": "first_page_replay"}

    def matched_list(data, path=()):
        if isinstance(data, dict):
            for name, child in data.items():
                match = matched_list(child, path + (name,))
                if match:
                    return match
        if isinstance(data, list) and len(data) >= 2 and sample_in_list(data, sample):
            return path, data

    try:
        first = matched_list(json.loads(first_body))
        again = matched_list(json.loads(replay_body))
    except (TypeError, ValueError):
        return unknown
    if not first or not again or first[0] != again[0]:
        return unknown
    for field in ("id", "Id", "ID", "jobId", "jobPostId", "PostId", "jobUnionId", "positionId"):
        if not all(isinstance(row, dict) and isinstance(row.get(field), (str, int))
                   and str(row[field]).strip() for group in (first, again) for row in group[1]):
            continue
        a, b = ([str(row[field]) for row in group[1]] for group in (first, again))
        if len(set(a)) <= 1 or len(set(b)) <= 1:
            continue
        return {"ordering": "unstable" if a != b else "unverified",
                "scope": "first_page_replay", "id_field": field,
                "same_order": a == b, "same_set": set(a) == set(b),
                "shared_ids": len(set(a) & set(b))}
    return unknown


def request_key(req):
    return req.get("method"), req.get("url"), req.get("post_data")


def ranked_replays(report, *, with_evidence=False):
    """Rank initial list replays only. Use exact request identity even for shared POST URLs."""
    requests = {request_key(r): r for r in report.get("requests", [])
                if r.get("phase") == "initial" and r.get("sample_matched")
                and r.get("list_sample_matched", True) and r.get("status", 200) == 200}
    matches = []
    for test in report.get("strip_tests", []):
        req = requests.get(request_key(test))
        if not req or test.get("phase") != "initial":
            continue
        for rank, tier in enumerate(TIERS):
            result = test.get(tier) or {}
            if (result.get("status") == 200 and result.get("sample_matched")
                    and result.get("list_sample_matched", True)):
                matches.append((rank, req, result) if with_evidence else (rank, req))
                break
    return sorted(matches, key=lambda pair: pair[0])


def recommend(report):
    matches = ranked_replays(report)
    if matches:
        return (
            ("P1:api_static_headless", "首屏记录数组命中样例，裸 HTTP 重放通过。"),
            ("P1:api_static_headless_with_headers", "首屏记录数组仅在补充静态请求头后重放通过。"),
            ("P2:api_static_session", "首屏记录数组在正常会话中重放通过，需验证会话初始化。"),
        )[matches[0][0]]
    if report.get("static_document", {}).get("http_sample_matched"):
        return "P4:ssr_html_static", "直接 HTTP 取得的原始文档命中可见样例，优先解析静态页面。"
    if report.get("sample_visible_in_dom"):
        if (report.get("js_observer_hits") and report.get("encrypted_api_urls")) or any(
            r.get("phase") == "initial" and r.get("status") == 200 and r.get("list_sample_matched")
            for r in report.get("requests", [])
        ):
            mode = "headed" if report.get("headed") else "headless"
            return f"P3:api_js_inject_{mode}", "浏览器首屏可见样例且有结构化数据，未验证更轻的 HTTP 方案。"
        return "P5:page_dom_extract", "已在渲染 DOM 定位样例，尚无更轻的列表或静态页面证据。"
    return "undetermined", "缺少本轮有效列表或页面样例。请核对入口、样例和既有采集基线。"


def validate_dispatch(doc, report, sid):
    """Both the draft and the final policy must describe the verified public route."""
    if (not isinstance(doc, dict) or set(doc) != {"version", "source_id", "route"}
            or type(doc["version"]) is not int or doc["version"] != 1 or doc["source_id"] != sid):
        raise ValueError("分发配置仅允许 version、source_id、route，且来源必须与目录一致。")
    route = dispatch_routes.resolve(doc["route"])
    public = dispatch_routes.nodes() if route.node else {}
    if any(not dispatch_routes.selectable(public, name) for name in dispatch_routes.bound_nodes(doc["route"])):
        raise ValueError("代理出口只能选择已启用的可用组合。")
    if (report.get("network_probe") or {}).get("selected_route") != route.public():
        raise ValueError("出口与本源探测证据不一致。")


def validate_report(report, sid):
    """Check the observed strategy offline, before any analysis or publication."""
    if (report.get("source_id") != sid or report.get("probe_stop") or report.get("requires_human_warmup")
            or str(report.get("outcome", "")).startswith("blocked")
            or report.get("probe_outcome") != "verified" or not report.get("sample_text")
            or not report.get("strategy_reason")):
        raise ValueError("缺少本源已验证的探测报告、样例或依据。停止、未决或需要人工确认时不得发布。")
    strategy = recommend(report)[0]
    if strategy == "undetermined" or strategy != report.get("recommended_strategy"):
        raise ValueError("探测策略与首屏列表重放、静态文档或 DOM 证据不一致。")


def load_verified_report(path: Path, sid: str):
    report = read_json(path)
    validate_report(report, sid)
    draft = path.with_name("_dispatch.yaml")
    if draft.stat().st_mtime_ns < path.stat().st_mtime_ns:
        raise ValueError("出口草案早于当前探测报告。")
    validate_dispatch(yaml.safe_load(draft.read_text(encoding="utf-8")), report, sid)
    return report


def validate_handoff(report_path: Path, blueprint_path: Path, sid: str, *, with_report=False):
    """Read all three artifacts once. Older reports predate the per-probe identifier."""
    report = load_verified_report(report_path, sid)
    bp = read_json(blueprint_path)
    if (bp.get("source_id") != sid or type(bp.get("supported")) is not bool
            or bp.get("route") != report["network_probe"]["selected_route"]
            or blueprint_path.stat().st_mtime_ns < report_path.stat().st_mtime_ns):
        raise ValueError("蓝图的来源、出口或生成时间与本轮探测不符。")
    if (bp["supported"] or "probe_id" in bp) and report.get("probe_id") != bp.get("probe_id"):
        raise ValueError("蓝图与探测报告不属于同一次探测。")
    if bp["supported"]:
        entry = report.get("final_url") or report.get("target_url")
        if entry and bp.get("platform") == "mokahr":
            entry = entry.split("#", 1)[0] + "#/jobs"
        if not entry or bp.get("entry_url") != entry or bp.get("sample_title") != report["sample_text"]:
            raise ValueError("蓝图入口或样例与探测报告不一致。")
        expected = report["recommended_strategy"].split(":", 1)[1]
        if not expected.startswith(("api_static_", "api_js_inject_")):
            raise ValueError("页面提取方案不能按标准接口蓝图发布。")
        if (bp.get("strategy") != expected
                and not (expected == "api_static_session" and bp.get("strategy") == "api_static_session_csrf")):
            raise ValueError("蓝图策略与已验证的列表策略不一致。")
    return (bp, report) if with_report else bp


def binding_matches(path: Path, sid: str, report: dict) -> bool:
    """A probe verifies only the primary exit. Page bindings belong to the operator."""
    network = report["network_probe"]
    observed = network["selected_route"]
    configured = network.get("configured_route")
    if not path.exists():
        return not configured and not observed.get("page_nodes")
    current = dispatch_routes.read_policy(path, sid)
    # Old evidence could contain all the bound exits in selected_route.
    return ((configured is None or current.public() == configured)
            and observed in (current.primary().public(), current.public()))


def historical_baseline(root: Path, sid: str):
    """Return a previous passing run, never a replacement for a fresh probe."""
    try:
        meta = read_json(root / ".data" / "0-raw" / sid / "latest_meta.json")
        for path in (root / ".data" / "2-display").glob(f"*-{sid}/health.json"):
            health = read_json(path)
            if (same_batch(meta, health, sid)
                    and meta.get("strategy") and meta["strategy"] == health.get("strategy")
                    and health.get("status") in ("ok", "warn")
                    and health.get("gate_decision") in ("allow", "allow_with_warning")
                    and sample_passed(health.get("sample_check"))
                    and (health.get("metrics") or {}).get("record_count", 0) > 0):
                return {"run_id": meta["run_id"], "collected_at": meta.get("collected_at"),
                        "strategy": meta["strategy"], "record_count": health["metrics"]["record_count"],
                        "status": health["status"], "verified_this_probe": False}
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return None
