"""
0-collect/citicbank_jobs/collect.py

Multi-channel pure-HTTP P1 collector for 中信银行 (https://job.citicbank.com/):
- List API: POST /recruitportal/portal/recruitQuery (recruitmentType=01 社招, 02 校招/实习)
- Detail Enrichment: static HTML /static/positionDetail_{ID}_{recruitmentType}.html cached in PG DetailCache
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
sys.path.insert(0, str(BASE_DIR / "0-dispatch"))
from dispatch_runtime import PageRequests, RequestTask, SessionPlan, collect_plan, subplan  # noqa: E402
from detail_cache import DetailCache  # noqa: E402
from job_plan import JobPlan, html_lines as _clean_html_block, job_cli  # noqa: E402

SPEC_PATH = Path(__file__).resolve().parent / "spec.yaml"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def _extract_by_id(doc: str, elem_id: str) -> str:
    m = re.search(rf'id="{re.escape(elem_id)}"[^>]*>(.*?)</(?:font|span|p|div)>', doc, re.S | re.I)
    return _clean_html_block(m.group(1)) if m else ""


@subplan
def _fetch_static_detail(session: SessionPlan, detail_url: str) -> dict[str, Any] | None:
    r = yield RequestTask('GET', detail_url, session=session, kind="detail", timeout=20)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    r.encoding = "utf-8"
    doc = r.text
    return {
        "education": _extract_by_id(doc, "XL"),
        "kind": _extract_by_id(doc, "GZLX"),
        "major": _extract_by_id(doc, "ZY"),
        "post_date": _extract_by_id(doc, "FBZWDATE"),
        "work_addr": _extract_by_id(doc, "WORKADDR"),
        "duty": _extract_by_id(doc, "JOBDUTY"),
        "require": _extract_by_id(doc, "RZYQ"),
    }


@collect_plan(SPEC_PATH)
def collect(run_id: str | None = None, detail_budget_override: int | None = None) -> dict[str, Any]:
    plan = JobPlan(SPEC_PATH, BASE_DIR, run_id)
    spec = plan.spec
    api = plan.api
    endpoint: str = api["list_endpoint"]
    detail_tpl: str = spec["detail_url_template"]
    max_pages = int(api.get("max_pages", 100))
    delay_sec = float(api.get("request_delay_sec", 0.15))

    session = SessionPlan()
    session.headers.update({
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": "https://job.citicbank.com",
        "Referer": "https://job.citicbank.com/",
    })

    jobs = {}
    channel_counts: dict[str, int] = {}
    api_total_sum: int | None = 0
    pages_fetched = 0

    for ch in api.get("channels") or []:
        ch_name = str(ch["name"])
        rtype = str(ch["recruitment_type"])
        portal_cat = str(ch.get("default_category") or "社招")
        before = len(jobs)

        # The API reports the row count as pageCount and fixes its own page size per channel.
        ch_total: int | None = None
        total_pages: int | None = None
        page_size = 0

        def row_id(row: dict[str, Any]) -> str:
            imap = row.get("itemMap") if isinstance(row, dict) else None
            raw_id = str(imap.get("ID") or "").strip() if isinstance(imap, dict) else ""
            return f"{rtype}_{raw_id}" if raw_id else ""

        def make_page(index: int) -> RequestTask:
            payload = {
                "RELEASENAME": "",
                "recruitmentType": rtype,
                "workAddr": [],
                "deptCode": [],
                "page": index,
                "userId": None,
            }
            return RequestTask("POST", endpoint, session=session, json=payload, timeout=25)

        pages = PageRequests(make_page, delay_sec=delay_sec, channel=ch_name,
            extract_ids=lambda body: [row_id(item) for item in body["tableData"]["rows"]])
        for page in pages.indices(1, max_pages):
            resp = yield from pages.fetch(page, total_pages)
            resp.raise_for_status()
            j = resp.json()
            pages_fetched += int(not pages.reviewing)
            rows = (j.get("tableData") or {}).get("rows")
            reported = j.get("pageCount")
            if not pages.reviewing and page == 1:
                if reported is None:
                    api_total_sum = None
                else:
                    ch_total = int(reported)
                    if api_total_sum is not None:
                        api_total_sum += ch_total
                    if ch_total == 0 and rows is None:
                        rows = []
                    if not isinstance(rows, list) or ch_total < len(rows) or (ch_total and not rows):
                        pages.fail(f"[{ch_name}] page={page}: inconsistent pageCount")
                    page_size = len(rows)
                    total_pages = (ch_total + page_size - 1) // page_size if page_size else 0

            if not isinstance(rows, list):
                pages.fail(f"[{ch_name}] page={page}: missing tableData.rows")
            pages.check_page(page, rows, page_size, total_pages, total=ch_total)
            rows = pages.observe(
                page, rows, row_id,
                total=reported if ch_total is not None and reported is not None else ch_total,
                last_page=total_pages,
            )
            for row in rows:
                uid = row_id(row)
                if not uid or uid in jobs:
                    continue
                imap = row["itemMap"]
                raw_id = str(imap["ID"]).strip()
                jobs[uid] = imap, dict(uid=uid, raw_id=raw_id, channel_name=ch_name,
                                       recruitment_type=rtype, portal_category=portal_cat,
                                       detail_url=detail_tpl.format(id=raw_id, rtype=rtype))

        channel_counts[ch_name] = len(jobs) - before

    det_session = SessionPlan()
    det_session.headers.update({"User-Agent": UA, "Referer": "https://job.citicbank.com/"})
    details, det_stats, det_errors = plan.enrich_channel(
        DetailCache(plan.source_id), [meta for _, meta in jobs.values()], lambda meta: meta["uid"],
        lambda meta: str(jobs[meta["uid"]][0].get("FBZWDATE") or "v1"),
        lambda meta: _fetch_static_detail(det_session, meta["detail_url"]),
        budget=detail_budget_override if detail_budget_override is not None else int(api.get("detail_budget", 800)),
        delay=float(api.get("detail_delay_sec", 0.08)),
    )
    for uid, (item, meta) in jobs.items():
        clean = {k: v for k, v in item.items() if not k.startswith("_")}
        plan.add(uid, {"list": clean, "detail": details.get(uid)}, endpoint=endpoint, **meta)

    return (yield from plan.finish(
        pages_fetched, api_total_sum, channel_counts=channel_counts,
        detail_enrichment=det_stats, errors=det_errors,
    ))


if __name__ == "__main__":
    job_cli("Collect 中信银行 multi-channel jobs", collect, allow_run_id=True)
