"""
0-collect/tencent_jobs/collect.py

Deterministic P1 static HTTP GET collector for Tencent Recruitment using the
shared PostgreSQL incremental `DetailCache` component:
1. Fetches all ~1,945 jobs via `GET .../api/post/Query` (pageSize=200, ~10 reqs).
2. Enriches details incrementally via `DetailCache("tencent_jobs")` keyed by
   `(PostId, LastUpdateTime)` using `GET .../api/post/ByPostId` to populate
   `Requirement` and `DepartmentIntroduction`.
3. Writes uniform JSONL raw envelopes to `.data/0-raw/tencent_jobs/`.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
sys.path.insert(0, str(BASE_DIR / "0-dispatch"))
from dispatch_runtime import RequestTask, SessionPlan, collect_plan  # noqa: E402
from detail_cache import DetailCache  # noqa: E402
from job_plan import job_cli, JobPages, JobPlan, page_options  # noqa: E402

SPEC_PATH = Path(__file__).resolve().parent / "spec.yaml"
RAW_DIR = BASE_DIR / ".data" / "0-raw" / "tencent_jobs"


@collect_plan(SPEC_PATH)
def collect(run_id: str | None = None, detail_budget_override: int | None = None) -> dict[str, Any]:
    plan = JobPlan(SPEC_PATH, BASE_DIR, run_id, RAW_DIR)
    api = plan.api
    headers: dict[str, str] = dict(api.get("headers") or {})
    page_size, max_pages, list_delay = page_options(api["pagination"], size=200, limit=50)
    query_tpl: dict[str, Any] = dict(api.get("query_template") or {})

    session = SessionPlan()

    def job_id(item: dict[str, Any]) -> str:
        return str(item.get("PostId") or item.get("RecruitPostId") or "")

    def make_page(index: int) -> RequestTask:
        params = {**query_tpl, "pageIndex": index, "pageSize": page_size}
        return RequestTask("GET", api["list_endpoint"], session=session, params=params, headers=headers, timeout=20)

    def decode(body, index):
        if body.get("Code") != 200:
            pages.fail(f"list page {index}: Code={body.get('Code')}")
        data = body.get("Data") or {}
        return data.get("Posts"), data.get("Count"), None

    pages = JobPages(make_page, delay_sec=list_delay,
                     extract_ids=lambda body: [job_id(item) for item in body["Data"]["Posts"]])
    jobs = yield from pages.collect(decode, job_id, page_size, max_pages)

    def fetch_detail(item: dict[str, Any]) -> dict[str, Any] | None:
        params = {"postId": str(item["PostId"]), "language": "zh-cn"}
        dj = plan.detail_json("GET", session, headers, params=params)
        if dj.get("Code") == 200 and isinstance(dj.get("Data"), dict):
            return dj["Data"]
        raise RuntimeError(f"Code={dj.get('Code')}")

    stats, errors = plan.enrich(
        DetailCache(plan.source_id), jobs, job_id,
        lambda it: str(it.get("LastUpdateTime") or ""), fetch_detail, detail_budget_override,
        identity_keys=("PostId", "RecruitPostId"),
    )
    return (yield from plan.finish(
        pages.page_count, pages.total, detail_enrichment=stats, errors=errors,
    ))


def main() -> None:
    job_cli("Collect Tencent jobs with PG incremental detail cache", collect)


if __name__ == "__main__":
    main()
