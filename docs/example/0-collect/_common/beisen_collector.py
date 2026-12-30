"""
0-collect/_common/beisen_collector.py

Reusable deterministic P1 static HTTP collector for Beisen (北森 / Zhiye) portals
(e.g. Heytea, Mindray, and any custom-domain `*/api/Jobad/GetJobAdPageList` site).
Driven purely by each source's `spec.yaml`.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
sys.path.insert(0, str(BASE_DIR / "0-dispatch"))
from dispatch_runtime import RequestTask, collect_plan  # noqa: E402
from job_plan import JobPages, JobPlan, page_options  # noqa: E402


@collect_plan()
def collect_beisen(spec_path: Path, run_id: str | None = None) -> dict[str, Any]:
    plan = JobPlan(spec_path, BASE_DIR, run_id)
    api = plan.api
    endpoint: str = api["list_endpoint"]
    headers: dict[str, str] = dict(api.get("headers") or {"Accept": "application/json", "Content-Type": "application/json"})
    pag = api["pagination"]
    page_size, max_pages, delay_sec = page_options(pag, size=50, limit=100, delay=0.2)
    start_index: int = int(pag.get("start_index", 0))
    page_index_field: str = pag.get("page_index_field", "PageIndex")
    page_size_field: str = pag.get("page_size_field", "PageSize")
    payload_template: dict[str, Any] = dict(api["payload_template"])

    def make_page(index):
        body = dict(payload_template)
        body[page_index_field] = index
        body[page_size_field] = page_size
        return RequestTask("POST", endpoint, headers=headers, json=body, timeout=20)

    def job_id(item):
        return str(item.get("Id") or item.get("JobAdId") or "")

    def decode(data, index):
        if data.get("Code") != 200:
            pages.fail(f"page {index}: API Code={data.get('Code')}")
        if not isinstance(data.get("Data"), list):
            pages.fail(f"Page {index}: missing Data")
        total = data.get("Count") if data.get("Count") is not None else data.get("Total")
        return data["Data"], total, None

    pages = JobPages(make_page, delay_sec=delay_sec,
                     extract_ids=lambda body: [job_id(row) for row in body["Data"]])
    jobs = yield from pages.collect(decode, job_id, page_size, max_pages, start=start_index)
    for uid, job in jobs.items():
        plan.add(uid, job.item, strategy=plan.strategy, endpoint=endpoint, page_index=job.page)
    return (yield from plan.finish(pages.page_count, pages.total))
