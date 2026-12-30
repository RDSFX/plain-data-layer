"""
0-collect/hsbc_jobs/collect.py

Multi-channel pure-HTTP collector for 汇丰 (HSBC):
1. 社招 (portal.careers.hsbc.com): Eightfold AI P1 JSON API (`/api/apply/v2/jobs`) + PG DetailCache enrichment
2. 校招 + 实习 (www.hsbc.com/careers/students-and-graduates/find-a-programme): SSR HTML parser + Emerging Talent detail page PG DetailCache
"""

from __future__ import annotations

import hashlib
import html as html_lib
import re
import sys
import time
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
sys.path.insert(0, str(BASE_DIR / "0-dispatch"))
from dispatch_runtime import PageRequests, RequestTask, SessionPlan, collect_plan, subplan  # noqa: E402
from detail_cache import DetailCache  # noqa: E402
from job_plan import JobPlan, html_lines, job_cli, page_options  # noqa: E402

SPEC_PATH = Path(__file__).resolve().parent / "spec.yaml"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def _strip_tags(s: str) -> str:
    return html_lines(s, separate_tags=True)


def _parse_campus_items(page_html: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for li_html in re.findall(r'<li class="program-item"[^>]*>.*?</li>', page_html, re.S):
        m_oid = re.search(r'data-cs-override-id="([^"]+)"', li_html)
        m_loc = re.search(r'class="program-location"[^>]*>(.*?)</div>', li_html, re.S)
        m_area = re.search(r'class="program-text__area"[^>]*>(.*?)</div>', li_html, re.S)
        m_link = re.search(r'<a[^>]+href="([^"]+)"[^>]*class="program-text__destination-link"[^>]*>(.*?)</a>', li_html, re.S)
        if not m_link:
            m_link = re.search(r'<a[^>]+class="program-text__destination-link"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', li_html, re.S)
        m_desc = re.search(r'class="program-text__short-description"[^>]*>(.*?)</div>', li_html, re.S)

        detail_url = html_lib.unescape(m_link.group(1)).strip() if m_link else ""
        title_raw = _strip_tags(m_link.group(2)) if m_link else ""
        title = re.sub(r"\(opens in new window\)", "", title_raw, flags=re.I).strip()
        if not title:
            continue

        # Extract numeric job id from emergingtalent URL or override_id
        m_jid = re.search(r"/(\d{6,})/?(?:\?|$)", detail_url)
        raw_id = m_jid.group(1) if m_jid else (m_oid.group(1) if m_oid else hashlib.md5(title.encode("utf-8")).hexdigest()[:12])

        kv: dict[str, str] = {}
        for dt_v, dd_v in re.findall(
            r'<dt[^>]*class="program-text__label"[^>]*>(.*?)</dt>\s*<dd[^>]*class="program-text__value"[^>]*>(.*?)</dd>',
            li_html,
            re.S,
        ):
            k = _strip_tags(dt_v).lower()
            v = _strip_tags(dd_v)
            if k:
                kv[k] = v

        items.append({
            "id": raw_id,
            "override_id": m_oid.group(1) if m_oid else "",
            "title": title,
            "location": _strip_tags(m_loc.group(1)) if m_loc else "",
            "area": _strip_tags(m_area.group(1)) if m_area else "",
            "short_description": _strip_tags(m_desc.group(1)) if m_desc else "",
            "programme_type": kv.get("programme type", ""),
            "opening_date": kv.get("opening date", ""),
            "closing_date": kv.get("closing date", ""),
            "start_date": kv.get("start date", ""),
            "detail_url": detail_url,
        })
    return items


@subplan
def _fetch_emergingtalent_detail(session: SessionPlan, url: str) -> dict[str, Any] | None:
    if not url:
        return None
    r = yield RequestTask('GET', url, session=session, kind="detail", timeout=20)
    r.raise_for_status()
    text = r.text
    m_jd = re.search(r'data-careersite-propertyid="description"[^>]*>(.*?)</span>\s*</div>', text, re.S)
    desc_html = m_jd.group(1) if m_jd else ""
    if not desc_html:
        m_jd2 = re.search(r'class="jobdescription"[^>]*>(.*?)</span>\s*</div>', text, re.S)
        desc_html = m_jd2.group(1) if m_jd2 else ""
    return {
        "job_description_html": desc_html,
        "job_description_text": _strip_tags(desc_html),
    }


@collect_plan(SPEC_PATH)
def collect(run_id: str | None = None, detail_budget_override: int | None = None) -> dict[str, Any]:
    plan = JobPlan(SPEC_PATH, BASE_DIR, run_id)
    spec = plan.spec
    api = plan.api

    session = SessionPlan()
    session.headers.update({
        "User-Agent": UA,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })

    errors: list[str] = []
    pages_fetched = 0
    channel_counts: dict[str, int] = {}

    # ==================== Channel 1: HSBC Social (Eightfold P1 JSON) ====================
    social = {}
    social_total: int | None = None
    start = 0
    page_size, max_pages, delay_sec = page_options(api, size=10, limit=300)

    # Only precompute offsets when the first response confirms the requested stride.
    total_pages: int | None = None

    def social_id(pos: dict[str, Any]) -> str:
        return str(pos.get("id") or "").strip() if isinstance(pos, dict) else ""

    def make_page(index: int) -> RequestTask:
        offset = (index - 1) * page_size if total_pages is not None else start
        return RequestTask(
            "GET",
            api["social_list_endpoint"],
            session=session,
            params={"domain": api.get("domain", "hsbc.com"), "start": offset, "num": page_size, "sort_by": "timestamp"},
            headers={"Accept": "application/json", "Referer": spec["entry_url"]},
            timeout=25,
        )

    pages = PageRequests(make_page, delay_sec=delay_sec, channel="social",
        extract_ids=lambda body: [social_id(item) for item in body["positions"]])
    for page_idx in pages.indices(1, max_pages):
        r = yield from pages.fetch(page_idx, total_pages)
        r.raise_for_status()
        j = r.json()
        pages_fetched += int(not pages.reviewing)
        positions = j.get("positions")
        reported = j.get("count")
        if not pages.reviewing and page_idx == 1 and reported is not None:
            social_total = int(reported)
            if positions is None and social_total == 0:
                positions = []
            if isinstance(positions, list) and (len(positions) == page_size or social_total == 0):
                total_pages = (social_total + page_size - 1) // page_size
        if not isinstance(positions, list):
            pages.fail(f"[social] page={page_idx}: missing positions")

        pages.check_page(page_idx, positions, page_size, total_pages, total=social_total)
        positions = pages.observe(
            page_idx, positions, social_id,
            total=reported if social_total is not None and reported is not None else social_total,
            last_page=total_pages,
        )
        if not positions:
            if pages.reviewing:
                continue
            if social_total is not None and start < social_total:
                pages.fail(f"[social] start={start}: empty page before count")
            break

        for pos in positions:
            if pid := social_id(pos):
                social.setdefault(pid, pos)

        if pages.reviewing:
            continue
        if total_pages is None and social_total is not None and not pages.events[-1]["new_ids"]:
            pages.fail(f"[social] start={start}: no new IDs with an unconfirmed page size")
        start += len(positions)
        if total_pages is None and social_total is not None and start >= social_total:
            break

    cache = DetailCache(plan.source_id)

    def add_channel(items, prefix, name, category, flavor, endpoint, version, fetch, *, budget, delay):
        rows = list(items.values())
        channel_counts[name] = len(rows)

        def uid(row):
            return f"{prefix}_{row['id']}"

        details, stats, faults = plan.enrich_channel(cache, rows, uid, version, fetch, budget=budget, delay=delay)
        errors.extend(faults)
        for row in rows:
            key = uid(row)
            plan.add(key, {"list": row, "detail": details.get(key)}, uid=key, raw_id=str(row["id"]),
                     channel_name=name, portal_category=category, schema_flavor=flavor, endpoint=endpoint)
        return stats

    @subplan
    def fetch_social_detail(pos: dict[str, Any]) -> dict[str, Any] | None:
        pid = str(pos.get("id") or "")
        url = api["social_detail_endpoint"].format(id=pid)
        r = yield RequestTask(
            'GET',
            url,
            session=session,
            kind="detail",
            params={'domain': api.get('domain', 'hsbc.com')},
            headers={'Accept': 'application/json', 'Referer': spec['entry_url']},
            timeout=20,
        )
        r.raise_for_status()
        dj = r.json()
        return {
            "job_description": dj.get("job_description") or "",
            "apply_redirect_url": dj.get("apply_redirect_url") or "",
            "department": dj.get("department"),
            "business_unit": dj.get("business_unit"),
            "custom_JD": dj.get("custom_JD"),
        }

    social_stats = add_channel(
        social, "social", "social", "社招", "eightfold", api["social_list_endpoint"],
        lambda p: str(p.get("t_update") or p.get("t_create") or ""), fetch_social_detail,
        budget=detail_budget_override if detail_budget_override is not None else int(api.get("social_detail_budget", 250)),
        delay=float(api.get("social_detail_delay_sec", 0.15)),
    )

    # Campus has its own detail limit, independent of the social override.
    campus = {}
    campus_tpl = str(api.get("campus_url_template"))
    for cp in range(1, int(api.get("campus_max_pages", 10)) + 1):
        try:
            rc = yield RequestTask('GET', campus_tpl.format(page=cp), session=session, timeout=25)
            rc.raise_for_status()
            pages_fetched += 1
            parsed = _parse_campus_items(rc.text)
        except Exception as exc:
            pages.fail(f"[campus] page={cp}: {type(exc).__name__}")
        before = len(campus)
        for item in parsed:
            campus.setdefault(str(item["id"]), item)
        if len(campus) == before or len(parsed) < 20:
            break
        time.sleep(0.3)

    campus_stats = add_channel(
        campus, "campus", "campus_intern", "校招", "hsbc_campus", spec["campus_entry_url"],
        lambda it: str(it.get("opening_date") or it.get("closing_date") or "v1"),
        lambda it: _fetch_emergingtalent_detail(session, it.get("detail_url", "")),
        budget=int(api.get("campus_detail_budget", 100)), delay=float(api.get("campus_detail_delay_sec", 0.2)),
    )
    reported = social_total + len(campus) if social_total is not None else None
    return (yield from plan.finish(
        pages_fetched, reported, channel_counts=channel_counts, errors=errors,
        detail_enrichment={"social": social_stats, "campus": campus_stats},
    ))


if __name__ == "__main__":
    job_cli("Collect 汇丰 (HSBC) multi-channel jobs", collect, allow_run_id=True)
