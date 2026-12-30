"""
0-collect/meituan_jobs/collect.py

Deterministic P1 static HTTP collector for Meituan Social Recruitment using
the shared PostgreSQL incremental `DetailCache` component:
1. Fetches all jobs via `POST /api/official/job/getJobList` (pageSize=100).
2. Enriches details incrementally via shared `DetailCache("meituan_jobs")` keyed by
   `(jobUnionId, refreshTime)` with coverage-first priority (`uncached -> stale`)
   and consecutive hard-block/timeout circuit breaking.
3. Writes uniform JSONL raw envelopes to `.data/0-raw/meituan_jobs/`.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
sys.path.insert(0, str(BASE_DIR / "0-dispatch"))
from dispatch_runtime import RequestTask, SessionPlan, collect_plan  # noqa: E402
from detail_cache import DEFAULT_BREAKER_THRESHOLD, DEFAULT_PRIORITY, DetailCache  # noqa: E402
from job_plan import job_cli, JobPages, JobPlan, page_options  # noqa: E402

SPEC_PATH = Path(__file__).resolve().parent / "spec.yaml"
RAW_DIR = BASE_DIR / ".data" / "0-raw" / "meituan_jobs"


@collect_plan(SPEC_PATH)
def collect(run_id: str | None = None, detail_budget_override: int | None = None) -> dict[str, Any]:
    plan = JobPlan(SPEC_PATH, BASE_DIR, run_id, RAW_DIR)
    api = plan.api
    headers: dict[str, str] = dict(api.get("headers") or {})
    page_size, max_pages, list_delay = page_options(api["pagination"], size=100, limit=80)

    session = SessionPlan()

    def job_id(item: dict[str, Any]) -> str:
        return str(item.get("jobUnionId") or "")

    def make_page(index: int) -> RequestTask:
        body = dict(api["list_payload_template"])
        body["page"] = {"pageNo": index, "pageSize": page_size}
        return RequestTask("POST", api["list_endpoint"], session=session, headers=headers, json=body, timeout=20)

    def decode(body, index):
        if body.get("status") != 1:
            pages.fail(f"list page {index}: status={body.get('status')}")
        data = body.get("data") or {}
        page = data.get("page") or {}
        return data.get("list"), page.get("totalCount"), page.get("totalPage")

    pages = JobPages(make_page, delay_sec=list_delay,
                     extract_ids=lambda body: [job_id(item) for item in body["data"]["list"]])
    jobs = yield from pages.collect(decode, job_id, page_size, max_pages)

    def fetch_detail(item: dict[str, Any]) -> dict[str, Any] | None:
        jid = job_id(item)
        body = {"jobUnionId": jid, "jobShareType": "1"}
        dj = plan.detail_json("POST", session, headers, json=body)
        if dj.get("status") == 1 and isinstance(dj.get("data"), dict):
            return dj["data"]
        raise RuntimeError(f"status={dj.get('status')} msg={dj.get('message')}")

    det_cfg = api.get("detail_enrichment") or {}
    breaker = det_cfg.get("circuit_breaker") or {}
    stats, errors = plan.enrich(
        DetailCache(plan.source_id), jobs, job_id,
        lambda it: str(it.get("refreshTime") or ""), fetch_detail, detail_budget_override,
        identity_keys=("jobUnionId",),
        priority=tuple(det_cfg.get("priority") or DEFAULT_PRIORITY),
        breaker_threshold=int(breaker.get("consecutive_error_threshold", DEFAULT_BREAKER_THRESHOLD)),
    )
    return (yield from plan.finish(
        pages.page_count, pages.total, detail_enrichment=stats, errors=errors,
        duplicate_count=pages.duplicate_count, missing_id_count=pages.missing_id_count,
    ))


def main() -> None:
    job_cli("Collect Meituan social jobs with PG incremental detail cache", collect)


if __name__ == "__main__":
    main()
