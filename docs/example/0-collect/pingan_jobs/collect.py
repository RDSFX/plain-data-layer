"""
0-collect/pingan_jobs/collect.py

Deterministic P1 static HTTP collector for Ping An Social Recruitment using
the shared PostgreSQL incremental `DetailCache` component:
1. Fetches all ~13,070 social jobs via `POST .../getPositionList` (pageSize=500).
2. Enriches details incrementally via `DetailCache("pingan_jobs")` keyed by
   `(positionId, updatedDate)`.
3. Writes uniform JSONL raw envelopes to `.data/0-raw/pingan_jobs/`.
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
RAW_DIR = BASE_DIR / ".data" / "0-raw" / "pingan_jobs"


@collect_plan(SPEC_PATH)
def collect(run_id: str | None = None, detail_budget_override: int | None = None) -> dict[str, Any]:
    plan = JobPlan(SPEC_PATH, BASE_DIR, run_id, RAW_DIR)
    spec = plan.spec
    api = plan.api
    headers: dict[str, str] = dict(api.get("headers") or {})
    page_size, max_pages, list_delay = page_options(api["pagination"], size=500, limit=100)

    session = SessionPlan()

    def job_id(item: dict[str, Any]) -> str:
        return str(item.get("positionId") or item.get("atsPositionId") or "")

    def make_page(index: int) -> RequestTask:
        body = {**api["list_payload_template"], "pageNum": index, "pageSize": page_size}
        return RequestTask("POST", api["list_endpoint"], session=session, headers=headers, json=body, timeout=25)

    def decode(body, index):
        if str(body.get("responseCode")) != "10001":
            pages.fail(f"list page {index}: responseCode={body.get('responseCode')}")
        data = body.get("data") or {}
        return data.get("list"), data.get("totalCount"), data.get("totalPage")

    pages = JobPages(make_page, delay_sec=list_delay, channel="social",
                     extract_ids=lambda body: [job_id(item) for item in body["data"]["list"]])
    jobs = yield from pages.collect(decode, job_id, page_size, max_pages)

    def fetch_detail(item: dict[str, Any]) -> dict[str, Any] | None:
        body = {"positionId": str(item["positionId"]), "wecruitPlatform": False}
        dj = plan.detail_json("POST", session, headers, json=body)
        if str(dj.get("responseCode")) == "10001" and isinstance(dj.get("data"), dict):
            return dj["data"]
        raise RuntimeError(f"code={dj.get('responseCode')} msg={dj.get('responseMsg')}")

    stats, errors = plan.enrich(
        DetailCache(plan.source_id), jobs, job_id,
        lambda it: str(it.get("updatedDate") or it.get("uDate") or ""), fetch_detail, detail_budget_override,
        identity_keys=("positionId", "atsPositionId"),
        metadata={"channel": "social", "portal_category": "社招"},
    )
    pages_fetched = pages.page_count
    seen_ids = set(jobs)

    # Stage C: Ping An Campus & Intern portals (campus.pingan.com — full duty/qualification inline)
    campus_cfg = spec.get("campus_api") or {}
    campus_counts: dict[str, int] = {}
    if campus_cfg.get("list_endpoint"):
        c_endpoint = campus_cfg["list_endpoint"]
        c_ps, c_max_pages, c_delay = page_options(campus_cfg, size=100, limit=50, delay=0.2)
        c_wecruit = str(campus_cfg.get("wecruit_id") or "")
        for ch in campus_cfg.get("channels") or []:
            ptype = str(ch["position_type"])
            pcat = str(ch.get("category") or "校招")
            dtpl = str(ch.get("detail_url_template") or "")

            def campus_id(item: dict[str, Any]) -> str:
                cid = str(item.get("idPosition") or item.get("positionCode") or "").strip()
                return f"campus_{ptype}_{cid}" if cid else ""

            def make_campus_page(index: int) -> RequestTask:
                c_body = {
                    "PageNum": index,
                    "pageNum": index,
                    "businessUnitId": "",
                    "pageSize": c_ps,
                    "positionCategoryId": "",
                    "wecruitId": c_wecruit,
                    "positionType": ptype,
                    "wecruitPlatform": True,
                    "workCity": "",
                    "interviewCity": "",
                }
                return RequestTask("POST", c_endpoint, session=session, headers=headers, json=c_body, timeout=25)

            campus_pages = JobPages(
                make_campus_page, delay_sec=c_delay, channel=f"campus_{ptype}",
                extract_ids=lambda body: [campus_id(item) for item in body["data"]["list"]],
            )
            campus_jobs = yield from campus_pages.collect(decode, campus_id, c_ps, c_max_pages)
            pages_fetched += campus_pages.page_count
            before = len(plan.envelopes)
            for uid, job in campus_jobs.items():
                if uid in seen_ids:
                    continue
                seen_ids.add(uid)
                plan.ranked(uid, job.item, detail=job.item, endpoint=c_endpoint, channel="campus",
                            portal_category=pcat, detail_url_template=dtpl)
            campus_counts[pcat] = len(plan.envelopes) - before

    return (yield from plan.finish(
        pages_fetched, None if campus_counts else pages.total, social_reported_count=pages.total,
        campus_counts=campus_counts, detail_enrichment=stats, errors=errors,
    ))


def main() -> None:
    job_cli("Collect Ping An social jobs with PG incremental detail cache", collect)


if __name__ == "__main__":
    main()
