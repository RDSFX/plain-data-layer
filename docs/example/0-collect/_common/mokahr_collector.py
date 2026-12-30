"""
0-collect/_common/mokahr_collector.py

Reusable deterministic P3 (local Chrome CDP read-only `JSON.parse` observer)
+ optional PostgreSQL incremental `DetailCache` collector for MokaHR sites
(e.g. DJI, SHEIN, Shopee).

Driven purely by each source's `spec.yaml`:
- Optional plaintext `departments_endpoint` (`departments/flat`) -> `departments.json`
- Optional plaintext `departments_structure_endpoint` (`departments/structure`) -> `departments_structure.json`
- Stage A: Single local Chrome CDP session walking `#/jobs?page=1..N&pageSize=30`
- Stage B (when `api.detail_enrichment` is configured & enabled):
  reuses the same mounted SPA (`window.location.hash = '#/job/' + id`) with
  shared PostgreSQL `DetailCache(source_id)` keyed by `(id, updatedAt)`.
"""

from __future__ import annotations

import math
import sys
import time
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR / "0-collect" / "_probe"))
sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
sys.path.insert(0, str(BASE_DIR / "0-dispatch"))
from dispatch_runtime import BrowserTask, PageRequests, RequestTask, collect_plan, subplan  # noqa: E402
from detail_cache import DetailCache  # noqa: E402
from raw_io import DispatchStopped  # noqa: E402
from job_plan import job_cli, JobPlan, page_options  # noqa: E402


@subplan
def _post_json_data(endpoint: str | None, payload: dict[str, Any]) -> list[dict[str, Any]]:
    if not endpoint:
        return []
    try:
        resp = yield RequestTask(
            'POST',
            endpoint,
            kind="metadata",
            headers={'Accept': 'application/json', 'Content-Type': 'application/json'},
            json=payload,
            timeout=15,
        )
        resp.raise_for_status()
        j = resp.json()
        data = j.get("data")
        return data if isinstance(data, list) else []
    except Exception:
        return []


@subplan
def _wait_for_new_list_batch(prev_len: int, timeout: float = 15.0) -> dict[str, Any] | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        cur_len = yield BrowserTask.make("evaluate", "() => (window.__MOKA_LIST_BATCHES__ || []).length")
        if cur_len > prev_len:
            return (yield BrowserTask.make("evaluate", "(idx) => window.__MOKA_LIST_BATCHES__[idx]", cur_len - 1))
        time.sleep(0.2)
    return None


@subplan
def _wait_for_detail(job_id: str, timeout: float = 10.0) -> dict[str, Any] | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        val = yield BrowserTask.make("evaluate", "(jid) => (window.__MOKA_DETAILS__ || {})[jid] || null", job_id)
        if val:
            return val
        time.sleep(0.2)
    return None


@collect_plan()
def collect_mokahr(
    spec_path: Path,
    run_id: str | None = None,
    detail_budget_override: int | None = None,
) -> dict[str, Any]:
    plan = JobPlan(spec_path, BASE_DIR, run_id)
    spec = plan.spec
    api_cfg = plan.api
    pag = api_cfg["pagination"]
    page_size, max_pages, list_delay = page_options(pag, size=30, limit=80, delay=0.35)
    batch_timeout = float(pag.get("wait_batch_timeout_sec", 15.0))
    page_url_tpl: str = spec["page_url_template"]

    det_cfg = api_cfg.get("detail_enrichment")
    uses_detail_envelope = isinstance(det_cfg, dict)
    if uses_detail_envelope:
        detail_options = plan.detail_options(detail_budget_override, delay=0.25)
        det_timeout = float(det_cfg.get("wait_detail_timeout_sec", 10.0))

    configs = spec.get("portals")
    if not isinstance(configs, list) or not configs:
        configs = [dict(name="default", default_category=spec.get("default_category"), page_url_template=page_url_tpl)]
    portals = [
        dict(name=str(p.get("name") or p.get("default_category") or f"portal_{i}"),
             default_category=str(p.get("default_category") or "社招"),
             page_url_template=str(p["page_url_template"]),
             detail_url_template=str(p.get("detail_url_template") or spec.get("detail_url_template", "")),
             departments_payload=dict(p.get("departments_payload") or api_cfg.get("departments_payload") or {}))
        for i, p in enumerate(configs, 1)
    ]

    # 1. Fetch optional plaintext department flat dict and/or hierarchy tree across portals
    attachments = {}
    dept_map: dict[str, str] = {}
    if api_cfg.get("departments_endpoint"):
        for pt in portals:
            flat_items = _post_json_data(api_cfg["departments_endpoint"], pt["departments_payload"])
            for d in flat_items:
                if "id" in d and "label" in d:
                    dept_map[str(d["id"])] = str(d["label"])
        attachments["departments.json"] = dept_map

    dept_tree: list[dict[str, Any]] = []
    if api_cfg.get("departments_structure_endpoint"):
        dept_tree = _post_json_data(api_cfg["departments_structure_endpoint"], portals[0]["departments_payload"])
        attachments["departments_structure.json"] = dept_tree

    # 2. Launch ONE local Chrome CDP session with read-only JSON.parse observer
    jobs = {}
    api_total_count: int | None = None
    portal_counts: dict[str, int] = {}
    portal_reported_counts: dict[str, int] = {}
    pages_fetched = 0
    errors: list[str] = []
    detail_by_id = None
    det_stats: dict[str, Any] | None = None
    local_chrome = yield BrowserTask.make("open")
    yield BrowserTask.make("add_init_script",
        """
        (() => {
            window.__MOKA_LIST_BATCHES__ = [];
            window.__MOKA_DETAILS__ = {};
            const _origParse = JSON.parse;
            JSON.parse = function(text, reviver) {
                const res = _origParse.call(this, text, reviver);
                try {
                    if (res && res.code === 0 && res.data && typeof res.data === 'object') {
                        if (res.data.jobStats && Array.isArray(res.data.jobs)) {
                            window.__MOKA_LIST_BATCHES__.push({
                                total: res.data.jobStats.total,
                                jobs: res.data.jobs
                            });
                        } else if (res.data.id && typeof res.data.jobDescription === 'string') {
                            window.__MOKA_DETAILS__[res.data.id] = res.data;
                        }
                    }
                } catch (e) {}
                return res;
            };
        })();
        """
    )

    # Stage A: Walk all list pages across each portal
    for pt_idx, pt in enumerate(portals):
        pt_name = pt["name"]
        # Record observed SPA batches only. Browser actions do not represent individual HTTP requests.
        pages = PageRequests(None, channel=pt_name)
        pt_tpl = pt["page_url_template"]
        pt_total: int | None = None
        before = len(jobs)
        total_pages = 1

        if pt_idx > 0:
            try:
                yield BrowserTask.make("evaluate", "() => { window.__MOKA_LIST_BATCHES__ = []; }")
            except Exception:
                pass

        for page_num in pages.indices(1, max_pages):
            prev_len = (
                (yield BrowserTask.make("evaluate", "() => (window.__MOKA_LIST_BATCHES__ || []).length"))
                if page_num > 1
                else 0
            )
            target = pt_tpl.format(page=page_num, page_size=page_size)
            try:
                if page_num == 1:
                    yield BrowserTask.make("goto", target, wait_until="domcontentloaded", timeout=30000)
                else:
                    yield BrowserTask.make("evaluate",
                        "(h) => { window.location.hash = h; }",
                        f"#/jobs?page={page_num}&pageSize={page_size}",
                    )
            except Exception as exc:
                raise DispatchStopped(f"[{pt_name}] list page {page_num}: {type(exc).__name__}") from None

            batch = _wait_for_new_list_batch(prev_len, timeout=batch_timeout)
            if not batch:
                raise DispatchStopped(f"[{pt_name}] list page {page_num}: timeout waiting for jobs/v2 batch")

            pages_fetched += 1
            if pt_total is None and batch.get("total") is not None:
                pt_total = int(batch["total"])
                portal_reported_counts[pt_name] = pt_total
                total_pages = max(1, math.ceil(pt_total / page_size))
                if len(portals) == 1:
                    api_total_count = pt_total

            rows = batch.get("jobs")
            if not isinstance(rows, list) or (not rows and pt_total and page_num <= total_pages):
                raise DispatchStopped(f"[{pt_name}] missing list page {page_num}")
            pages.observe(
                page_num, rows, lambda item: item.get("id") or "",
                total=batch.get("total"),
                last_page=total_pages if pt_total is not None else None,
            )
            if not rows:
                break

            for item in rows:
                iid = str(item.get("id") or "")
                if not iid or iid in jobs:
                    continue
                jobs[iid] = item, {
                    "portal_name": pt_name,
                    "portal_category": pt["default_category"],
                    "detail_url_template": pt["detail_url_template"],
                }

            # Without an observed total this SPA only confirms its first page.
            if page_num >= total_pages:
                break
            if list_delay > 0:
                time.sleep(list_delay)

        portal_counts[pt_name] = len(jobs) - before

    # Stage B: Optional PostgreSQL DetailCache enrichment via in-SPA hash routing
    if uses_detail_envelope:
        @subplan
        def fetch_detail_in_spa(item: dict[str, Any]) -> dict[str, Any] | None:
            jid = str(item.get("id") or "")
            yield BrowserTask.make("evaluate",
                "(id) => { delete window.__MOKA_DETAILS__[id]; window.location.hash = '#/job/' + id; }",
                jid,
            )
            det = _wait_for_detail(jid, timeout=det_timeout)
            if not det:
                raise RuntimeError(f"timeout waiting for decrypted detail {jid}")
            return det

        cache = DetailCache(plan.source_id)
        detail_by_id, det_stats, errors = cache.enrich_items(
            list_items=[item for item, _ in jobs.values()],
            get_id=lambda it: str(it.get("id") or ""),
            get_version=lambda it: str(it.get("updatedAt") or it.get("publishedAt") or ""),
            fetch_detail=fetch_detail_in_spa,
            collected_at=plan.collected_at,
            identity_keys=("id",),
            **detail_options,
        )

    browser = "local_chrome" if local_chrome else "playwright_chromium"
    plan.add_ranked_jobs(jobs, detail_by_id, browser_source=browser)

    extra = {}
    if dept_map:
        extra["departments_dict_size"] = len(dept_map)
    if portal_counts:
        extra["portal_counts"] = portal_counts
    if portal_reported_counts:
        # A posting can appear in more than one portal.
        extra["portal_reported_counts"] = portal_reported_counts
    if dept_tree:
        extra["departments_tree_size"] = len(dept_tree)
    if det_stats is not None:
        extra["detail_enrichment"] = det_stats
    return (yield from plan.finish(
        pages_fetched, api_total_count, browser_source=browser, attachments=attachments,
        errors=errors[:20], **extra,
    ))


def cli_main(spec_path: Path, description: str = "Collect MokaHR jobs") -> None:
    job_cli(description, collect_mokahr, spec_path)
