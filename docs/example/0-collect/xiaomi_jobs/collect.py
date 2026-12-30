"""
0-collect/xiaomi_jobs/collect.py

Deterministic P1 static HTTP GET collector for Xiaomi Recruitment
(`https://hr.xiaomi.com/website/api/agent/searchJobPage`, standard browser UA,
zero cookies, pageSize=100 -> ~37 requests for all ~3,623 jobs).
Writes uniform JSONL raw envelopes to `.data/0-raw/xiaomi_jobs/`.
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
RAW_DIR = BASE_DIR / ".data" / "0-raw" / "xiaomi_jobs"


@collect_plan(SPEC_PATH)
def collect(run_id: str | None = None) -> dict[str, Any]:
    plan = JobPlan(SPEC_PATH, BASE_DIR, run_id, RAW_DIR)
    source_id = plan.source_id
    api = plan.api
    endpoint: str = api["list_endpoint"]
    headers: dict[str, str] = dict(api.get("headers") or {})
    page_size, max_pages, delay_sec = page_options(api["pagination"], size=100, limit=100)
    query_tpl: dict[str, Any] = dict(api.get("query_template") or {})

    session = SessionPlan()

    def make_page(index: int) -> RequestTask:
        params = {**query_tpl, "pageSize": page_size, "pageNum": index}
        return RequestTask("GET", endpoint, session=session, params=params, headers=headers, timeout=20)

    def reference_pages():
        # Only ID and position guide review. Never merge a previous posting into the current run.
        previous = RAW_DIR / "latest.jsonl"
        if previous.is_file():
            with previous.open(encoding="utf-8") as stream:
                for line in stream:
                    prior = json.loads(line)
                    if prior["source"] == source_id:
                        yield prior["id"].split(":", 1)[1], prior["meta"].get("page_num")

    def job_id(item):
        return str(item.get("id") or item.get("jobPostId") or item.get("larkJobCode") or "").strip()

    def decode(body, index):
        if body.get("code") != 0:
            pages.fail(f"list page {index}: code={body.get('code')}")
        data = body.get("data") or {}
        total = data.get("total")
        count = data.get("pageTotal")
        if index == 1 and not pages.reviewing and total is not None and count is not None:
            if int(count) != (int(total) + page_size - 1) // page_size:
                pages.fail("Xiaomi page count disagrees with the declared total")
        if pages.reviewing and total is None:
            pages.fail("Xiaomi pagination bounds changed during review")
        if data.get("list") is None and (total is None or int(total) != 0):
            pages.fail(f"list page {index}: missing list")
        return data.get("list"), total, count

    pages = JobPages(make_page, delay_sec=delay_sec, reference=reference_pages,
                     extract_ids=lambda body: [job_id(item) for item in body["data"]["list"]])
    jobs = yield from pages.collect(decode, job_id, page_size, max_pages)
    for uid, job in jobs.items():
        plan.add(uid, job.item, strategy=plan.strategy, endpoint=endpoint,
                 page_num=job.page, review=job.review)
    return (yield from plan.finish(
        pages.page_count, pages.total, duplicate_count=pages.duplicate_count,
        missing_id_count=pages.missing_id_count,
    ))


if __name__ == "__main__":
    print(json.dumps(collect(), ensure_ascii=False, indent=2))
