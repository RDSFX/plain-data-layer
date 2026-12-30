"""
0-collect/shein_jobs/collect.py

Deterministic P1 static HTTP collector for SHEIN All-Jobs (`careers.shein.cn/All-Jobs`)
calling `POST https://careers.shein.cn/api/v1/open/grw/front/jobPage` (size=100).
Covers all recruitment categories (SOCIAL / CAMPUS / PRACTICE) with full JD inline.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
sys.path.insert(0, str(BASE_DIR / "0-dispatch"))
from dispatch_runtime import RequestTask, SessionPlan, collect_plan  # noqa: E402
from job_plan import JobPages, JobPlan, page_options  # noqa: E402

SPEC_PATH = Path(__file__).resolve().parent / "spec.yaml"
RAW_DIR = BASE_DIR / ".data" / "0-raw" / "shein_jobs"


@collect_plan(SPEC_PATH)
def collect(run_id: str | None = None) -> dict[str, Any]:
    plan = JobPlan(SPEC_PATH, BASE_DIR, run_id, RAW_DIR)
    api = plan.api
    headers = dict(api.get("headers") or {})
    page_size, max_pages, delay_sec = page_options(api["pagination"], size=100, limit=50, delay=0.25)
    payload_tpl = dict(api["payload_template"])

    session = SessionPlan()

    def job_id(item: dict[str, Any]) -> str:
        return str(item.get("jobId") or "").strip()

    def make_page(index: int) -> RequestTask:
        body = {**payload_tpl, "current": index, "size": page_size}
        return RequestTask("POST", api["list_endpoint"], session=session, headers=headers, json=body, timeout=20)

    def decode(body, index):
        if str(body.get("code")) != "0":
            pages.fail(f"list page {index}: code={body.get('code')}")
        data = body.get("info") or {}
        return data.get("records"), data.get("total"), None

    pages = JobPages(make_page, delay_sec=delay_sec,
                     extract_ids=lambda body: [job_id(item) for item in body["info"]["records"]])
    jobs = yield from pages.collect(decode, job_id, page_size, max_pages)
    for uid, job in jobs.items():
        plan.ranked(uid, job.item, page=job.page)
    return (yield from plan.finish(pages.page_count, pages.total))


if __name__ == "__main__":
    print(json.dumps(collect(), ensure_ascii=False, indent=2))
