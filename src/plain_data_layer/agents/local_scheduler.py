"""Deterministic local scheduler engine (zero LLM calls).

Replaces heavy LLM reasoning for `schedule` role with transparent, reproducible rules:
- Completeness first: when trial_runs are provided, reject any candidate missing IDs/details.
- Force serial for cursor chains, browser/CDP flows, CSRF/session-bound lists, news windows,
  or when fewer than 2 enabled concurrent nodes exist.
- Enable bounded parallelism only for verified independent pagination with multi-node capacity.
"""

from __future__ import annotations

from typing import Any

from ..runner.pagination_scheduler import AGENT_ID, TASK_ID, Decision, PaginationScheduler


def _build_pagination_decision_receipt(
    *,
    source_id: str,
    list_mode: str,
    list_par: int,
    details_par: int,
    reason_text: str,
    pag_mode: str,
    has_csrf: bool,
    scope_mode: str,
    node_count: int,
    is_indep: bool,
    min_parallel_pages: int = 8,
    collection_mode: str = "",
) -> dict[str, Any]:
    """Emit a canonical PaginationScheduler receipt matching runner/pagination_scheduler.py."""
    nodes = tuple(f"n{i}" for i in range(max(node_count, 0)))
    # Map decision reason into PaginationScheduler's canonical reason codes
    if collection_mode == "mokahr_cdp" or pag_mode in ("cursor", "item_cursor") or has_csrf or scope_mode == "window" or not is_indep:
        code = "serial_only"
        mode = "serial"
        win = 1
    elif list_par > 1 and node_count >= 2:
        code = "parallel"
        mode = "parallel"
        win = list_par
    elif node_count < 2:
        code = "single_node"
        mode = "serial"
        win = 1
    else:
        code = "serial_only"
        mode = "serial"
        win = 1

    # Instantiate PaginationScheduler purely to keep single-source-of-truth metadata/contract
    _sched = PaginationScheduler(
        source_id=source_id,
        runs_dir=None,
        nodes=nodes,
        scheduling={"min_parallel_pages": min_parallel_pages},
        independent=is_indep,
    )
    dec = Decision(reason=code, window_size=win)
    dec_pub = dec.public()
    dec_pub.update(
        {
            "channel": "default",
            "estimated_pages": None,
            "evidence": {"pagination_mode": pag_mode, "has_csrf": has_csrf, "enabled_nodes": node_count},
        }
    )
    return {
        "agent_id": AGENT_ID,
        "task_id": TASK_ID,
        "source_id": source_id,
        "status": "ok",
        "min_parallel_pages": min_parallel_pages,
        "summary": f"本轮选定 {list_mode}（list={list_par}, details={details_par}）：{reason_text}",
        "decisions": [dec_pub],
    }


def _evaluate_trials(trial_runs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Select fastest complete candidate from dispatch trial records."""
    if not trial_runs:
        return None
    baseline = next((r for r in trial_runs if int(r.get("details_parallelism") or 1) == 1), trial_runs[0])
    base_ids = set(baseline.get("unique_ids") or baseline.get("complete_ids") or [])
    base_details = set(baseline.get("detail_ids") or base_ids)

    evaluations: list[dict[str, Any]] = []
    eligible: list[dict[str, Any]] = []
    for run in trial_runs:
        got_ids = set(run.get("unique_ids") or run.get("complete_ids") or [])
        got_details = set(run.get("detail_ids") or got_ids)
        missing_ids = sorted(base_ids - got_ids)
        missing_details = sorted(set(base_details - got_details) | set(run.get("missing_detail") or []))
        duration_ms = int(run["duration_ms"]) if run.get("duration_ms") is not None else int(float(run.get("seconds") or 0) * 1000)
        complete = (
            not missing_ids
            and not missing_details
            and int(run.get("failed_count") or 0) == 0
            and int(run.get("exit_code") or 0) == 0
            and bool(run.get("completed", True))
        )
        ev = {
            "details_parallelism": int(run.get("details_parallelism") or 1),
            "list_parallelism": int(run.get("list_parallelism") or 1),
            "duration_ms": duration_ms,
            "missing_ids": missing_ids,
            "missing_details": missing_details,
            "eligible": complete,
        }
        evaluations.append(ev)
        if complete:
            eligible.append(ev)

    if not eligible:
        return {"selected": None, "evaluations": evaluations, "reason": "所有候选试跑均存在缺失或未完成项，拒绝推荐。"}
    eligible.sort(key=lambda x: (x["duration_ms"], x["details_parallelism"]))
    best = eligible[0]
    return {
        "selected": best,
        "evaluations": evaluations,
        "reason": f"完整性优先淘汰缺项候选后，选定耗时最短方案（list={best['list_parallelism']}, details={best['details_parallelism']}, {best['duration_ms']}ms）。",
    }


def decide_dispatch_strategy(
    site_cfg: dict[str, Any],
    *,
    target: dict[str, Any] | None = None,
    nodes: list[dict[str, Any]] | None = None,
    constraints: dict[str, Any] | None = None,
    trial_runs: list[dict[str, Any]] | None = None,
    independent_pages: bool | None = None,
) -> dict[str, Any]:
    """Deterministically decide serial vs parallel dispatch strategy with zero LLM calls."""
    cons = dict(constraints or {})
    pag = site_cfg.get("pagination") or {}
    pag_mode = str(pag.get("mode") or "cursor")
    collection_mode = str(site_cfg.get("collection_mode") or "")
    scope_mode = str(((target or {}).get("scope") or {}).get("mode") or "snapshot")
    details_required = bool(site_cfg.get("details_required"))
    has_csrf = bool(site_cfg.get("csrf_handshake"))
    enabled_nodes = [n for n in (nodes or []) if n.get("enabled", True)]
    node_count = len(enabled_nodes)

    source_id = str((target or {}).get("source_id") or "")
    min_parallel_pages = int(site_cfg.get("min_parallel_pages") or cons.get("min_parallel_pages") or 8)

    if trial_runs:
        trial_res = _evaluate_trials(trial_runs)
        if trial_res and trial_res.get("selected"):
            sel = trial_res["selected"]
            list_mode_t = "parallel" if sel["list_parallelism"] > 1 else "serial"
            return {
                "list_mode": list_mode_t,
                "list_parallelism": sel["list_parallelism"],
                "details_parallelism": sel["details_parallelism"],
                "local_fallback": 1,
                "detail_timeout_retries": int(cons.get("retry_timeout", 1)),
                "execution_mode": "local",
                "reason": trial_res["reason"],
                "evaluations": trial_res["evaluations"],
                "estimate": {"mode": "trial_measured", "duration_ms": sel["duration_ms"], "nodes": node_count},
                "pagination_decision": _build_pagination_decision_receipt(
                    source_id=source_id,
                    list_mode=list_mode_t,
                    list_par=sel["list_parallelism"],
                    details_par=sel["details_parallelism"],
                    reason_text=trial_res["reason"],
                    pag_mode=pag_mode,
                    has_csrf=has_csrf,
                    scope_mode=scope_mode,
                    node_count=node_count,
                    is_indep=sel["list_parallelism"] > 1,
                    min_parallel_pages=min_parallel_pages,
                    collection_mode=collection_mode,
                ),
            }

    if collection_mode == "mokahr_cdp":
        reason_m = "单浏览器 CDP 会话内串行哈希翻页，避免重复拉起浏览器与触发风控。"
        return {
            "list_mode": "mokahr_cdp_serial",
            "list_parallelism": 1,
            "details_parallelism": 1,
            "local_fallback": 1,
            "detail_timeout_retries": int(cons.get("retry_timeout", 1)),
            "execution_mode": "local",
            "reason": reason_m,
            "estimate": {"mode": "serial_browser", "nodes": max(node_count, 1)},
            "pagination_decision": _build_pagination_decision_receipt(
                source_id=source_id,
                list_mode="mokahr_cdp_serial",
                list_par=1,
                details_par=1,
                reason_text=reason_m,
                pag_mode=pag_mode,
                has_csrf=has_csrf,
                scope_mode=scope_mode,
                node_count=node_count,
                is_indep=False,
                min_parallel_pages=min_parallel_pages,
                collection_mode=collection_mode,
            ),
        }

    # Determine whether list pagination is provably independent
    is_indep = (
        bool(independent_pages)
        if independent_pages is not None
        else (pag_mode in ("page", "offset_auto") and not has_csrf and scope_mode != "window")
    )

    if pag_mode == "cursor":
        list_mode = "serial"
        list_par = 1
        reason = "游标链分页存在严格前后依赖，保持串行执行。"
    elif has_csrf:
        list_mode = "serial"
        list_par = 1
        reason = "列表接口依赖 CSRF/会话握手，保持串行以防令牌竞态或限流。"
    elif scope_mode == "window":
        list_mode = "serial"
        list_par = 1
        reason = "滑动窗口/高频动态流遵守保守串行护栏，避免重复或压测。"
    elif not is_indep:
        list_mode = "serial"
        list_par = 1
        reason = f"分页模式 '{pag_mode}' 未证实具备独立定位条件，保持串行。"
    elif node_count < 2:
        list_mode = "serial"
        list_par = 1
        reason = "当前启用节点不足 2 个，独立分页按单节点串行执行并保留本地降级。"
    else:
        list_mode = "parallel"
        list_par = min(4, node_count)
        reason = f"已证实独立分页且具备 {node_count} 个启用节点，启用受限并发 {list_par} 并保留本地串行降级。"

    details_par = (min(6, max(2, node_count * 2)) if node_count >= 2 else 2) if details_required else 1
    return {
        "list_mode": list_mode,
        "list_parallelism": list_par,
        "details_parallelism": details_par,
        "local_fallback": 1,
        "detail_timeout_retries": int(cons.get("retry_timeout", 1)),
        "execution_mode": "local",
        "reason": reason,
        "estimate": {
            "mode": "rule_based",
            "independent_pages": is_indep,
            "pagination_mode": pag_mode,
            "has_csrf": has_csrf,
            "enabled_nodes": node_count,
        },
        "pagination_decision": _build_pagination_decision_receipt(
            source_id=source_id,
            list_mode=list_mode,
            list_par=list_par,
            details_par=details_par,
            reason_text=reason,
            pag_mode=pag_mode,
            has_csrf=has_csrf,
            scope_mode=scope_mode,
            node_count=node_count,
            is_indep=is_indep,
            min_parallel_pages=min_parallel_pages,
            collection_mode=collection_mode,
        ),
    }
