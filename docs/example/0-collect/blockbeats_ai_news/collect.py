"""
0-collect/blockbeats_ai_news/collect.py

Collects AI newsflashes from BlockBeats public paginated SSR HTML pages
(`https://www.theblockbeats.info/newsflash?type=1&page=N`, matching the page's
"查看更多" link) and writes unified data-flow raw JSONL envelopes to
`.data/0-raw/blockbeats_ai_news/`.

Rate-limit & Safety Features:
- Strictly sequential HTTP requests (no concurrent bursts)
- Configurable random jitter delay between pages (default 2.5s - 4.5s)
- Incremental early-stop (`stop_on_seen_page: true`): stops immediately once a
  fetched page contains only already-archived item IDs (routine runs hit 1-2 pages)
- Immediate circuit-breaker on HTTP 403/429/503, block page, or TLS/connect timeout
  (never hammers the server with rapid retries, preserves existing local archive)
"""

from __future__ import annotations

import html
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urlparse, urlunparse

BASE_DIR = Path(__file__).resolve().parents[2]
SPEC_PATH = Path(__file__).resolve().parent / "spec.yaml"
RAW_DIR = BASE_DIR / ".data" / "0-raw" / "blockbeats_ai_news"

sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
sys.path.insert(0, str(BASE_DIR / "0-dispatch"))
from dispatch_runtime import AccessBlocked, DispatchStopped, collect_plan  # noqa: E402
from news_plan import NewsPlan, news_parser, numeric_id, run_cli  # noqa: E402
from raw_io import TZ_CN, load_existing_envelopes  # noqa: E402


def _strip_html(fragment: str) -> str:
    text = re.sub(r"(?i)<br\s*/?>", "\n", fragment)
    text = re.sub(r"(?i)</p\s*>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


def _extract_original_url(content_html: str) -> str:
    m = re.search(
        r'href=["\']?(/inclusionid/\?target=[^"\'\s>]+)["\']?[^>]*>\s*\[原文链接\]',
        content_html,
    )
    if not m:
        return ""
    raw_href = html.unescape(m.group(1))
    qs = parse_qs(urlparse(raw_href).query)
    if qs.get("target"):
        return unquote(qs["target"][0])
    return raw_href


def _build_page_url(entry_url: str, page_param: str, page: int) -> str:
    if page <= 1:
        return entry_url
    parsed = urlparse(entry_url)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    qs[page_param] = [str(page)]
    new_query = urlencode(qs, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


def parse_newsflash_ssr(
    page_html: str,
    base_url: str,
    page_index: int = 1,
    fallback_date: str = "",
) -> tuple[list[dict[str, Any]], bool]:
    """Parse date-grouped newsflash items and `has_more` flag from BlockBeats SSR HTML."""
    date_matches = [
        (m.start(), m.group(1).strip())
        for m in re.finditer(r'class="flash-list-today"[^>]*>(\d{4}-\d{2}-\d{2})</div>', page_html)
    ]
    item_starts = [m.start() for m in re.finditer(r'<div class="news-flash-item-top"', page_html)]
    has_more = bool(re.search(r'class="list-more-link"', page_html))

    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, start in enumerate(item_starts):
        end = item_starts[idx + 1] if idx + 1 < len(item_starts) else len(page_html)
        chunk = page_html[start:end]

        active_date = ""
        for pos, d_str in date_matches:
            if pos < start:
                active_date = d_str
            else:
                break

        m_link = re.search(
            r'<a\s+href="(/flash/(\d+))"[^>]*class="news-flash-title"[^>]*>([\s\S]*?)</a>',
            chunk,
        )
        if not m_link:
            continue

        rel_url, item_id, anchor_inner = m_link.group(1), m_link.group(2), m_link.group(3)
        if item_id in seen_ids:
            continue
        seen_ids.add(item_id)

        m_time = re.search(r"\b(\d{2}:\d{2})\b", re.sub(r"<[^>]+>", " ", anchor_inner))
        time_hm = m_time.group(1) if m_time else ""
        # BlockBeats renders midnight 00:xx as "24:xx" under the new day's date header
        if time_hm.startswith("24:"):
            time_hm = "00:" + time_hm[3:]

        m_title = re.search(r'class="news-flash-title-text[^"]*"[^>]*>([\s\S]*?)</div>', anchor_inner)
        title = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m_title.group(1)))).strip() if m_title else ""

        m_content = re.search(r'<div class="news-flash-item-content[^"]*"[^>]*>([\s\S]*?)</div>', chunk)
        content_html = m_content.group(1) if m_content else ""
        original_url = _extract_original_url(content_html)
        content_no_src = re.sub(
            r'<a\b[^>]*>\s*\[原文链接\]\s*</a>',
            "",
            content_html,
        )
        summary = _strip_html(content_no_src)

        tags_block = re.search(
            r'<div class="news-flash-item-tags"[^>]*>([\s\S]*?)</div>\s*<div class="news-flash-item-share"',
            chunk,
        )
        tags: list[str] = []
        tag_urls: list[str] = []
        if tags_block:
            for tm in re.finditer(
                r'<a\s+href="([^"]+)"[^>]*class="item-label"[^>]*>([\s\S]*?)</a>',
                tags_block.group(1),
            ):
                t_label = html.unescape(re.sub(r"\s+", " ", tm.group(2))).strip().lstrip("#").strip()
                if t_label and t_label not in tags:
                    tags.append(t_label)
                    tag_urls.append(f"{base_url}{tm.group(1)}" if tm.group(1).startswith("/") else tm.group(1))

        publish_date = active_date or fallback_date or datetime.now(TZ_CN).strftime("%Y-%m-%d")
        published_at = f"{publish_date}T{time_hm}:00+08:00" if time_hm else publish_date

        items.append(
            {
                "item_id": item_id,
                "title": title,
                "summary": summary,
                "summary_html": content_html.strip(),
                "publish_date": publish_date,
                "time_hm": time_hm,
                "published_at": published_at,
                "detail_url": f"{base_url}{rel_url}",
                "original_url": original_url,
                "tags": tags,
                "tag_urls": tag_urls,
                "_page_index": page_index,
            }
        )

    return items, has_more


def _load_existing_envelopes(latest_path: Path) -> dict[str, dict[str, Any]]:
    return load_existing_envelopes(
        latest_path,
        id_getter=lambda env: str((env.get("payload") or {}).get("item_id") or ""),
    )


@collect_plan(SPEC_PATH)
def collect(
    run_id: str | None = None,
    max_pages: int | None = None,
    lookback_days: int | None = None,
    incremental_merge: bool | None = None,
    stop_on_seen_page: bool | None = None,
    delay_min_ms: int | None = None,
    delay_max_ms: int | None = None,
) -> dict[str, Any]:
    plan = NewsPlan(
        SPEC_PATH, RAW_DIR, run_id, max_pages, lookback_days, incremental_merge,
        date_of=lambda item: str(item.get("publish_date") or ""), stop_on_seen_page=stop_on_seen_page,
        strategy="ssr_html_static", url_key="entry_url", load_archive=_load_existing_envelopes,
    )
    base_url = plan.spec.get("base_url", "https://www.theblockbeats.info")
    page_param = plan.spec.get("page_param", "page")
    defaults = (plan.spec.get("request_delay_ms", 2500), 4500)
    for page in plan.pages(defaults, delay_min_ms, delay_max_ms):
        url = _build_page_url(plan.url, page_param, page)
        response = yield plan.list_request(url=url)
        response.encoding = "utf-8"
        if "请求被禁止访问" in response.text:
            raise AccessBlocked(f"BlockBeats page {page}: access denied", response.status_code)
        if response.status_code != 200:
            raise DispatchStopped(f"BlockBeats page {page}: HTTP {response.status_code}", response.status_code)
        items, has_more = parse_newsflash_ssr(response.text, base_url, page)
        if not items:
            raise DispatchStopped(f"BlockBeats page {page}: no recognizable newsflash list")
        rows = [{k: v for k, v in item.items() if not k.startswith("_")} for item in items]
        stats = plan.add_page(rows, url, id_field="item_id")
        if not has_more:
            plan.stop_reason = "end_of_feed"
            break
        if plan.should_stop(stats):
            break

    ordered = plan.ordered(lambda item: (str(item.get("published_at") or ""), numeric_id(item, "item_id")))
    return (yield from plan.finish(ordered, api_reported_count=None))


def main() -> None:
    parser = news_parser("Collect BlockBeats AI newsflashes via polite paginated SSR HTML", jitter=True)
    run_cli(parser, collect)


if __name__ == "__main__":
    main()
