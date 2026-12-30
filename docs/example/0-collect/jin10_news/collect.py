"""
0-collect/jin10_news/collect.py

Collects 金十数据 (Jin10) flash newsflashes from the public P1 JSON API
`https://flash-api.jin10.com/get_flash_list?channel=-8200&vip=1` and writes
unified data-flow raw JSONL envelopes to `.data/0-raw/jin10_news/`.

Strategy (per `.data/0-raw/jin10_news/_probe_report.json`):
- P1 static HTTP + 3 static app headers (`x-app-id` / `x-version` / `handleError`);
  no browser, no cookie, no dynamic signature. Bare HTTP replay returns HTTP 502.
- Cursor pagination: `max_time=<oldest item time of previous page>` ("YYYY-MM-DD HH:MM:SS").
  Passing an item `id` is silently ignored by the API (verified by probe).
- The list payload already contains the full flash body (`data.content`), so there is
  NO per-item detail fetch and the paywalled VIP/Plus detail endpoints are never called.

Conservative dynamic-stream guardrails (`news` domain `collection_policy`):
- strictly sequential pagination (concurrency=1) + random jitter between pages
- incremental merge with the local archive + early stop on an all-seen page
- immediate circuit-breaker on HTTP 403/429/503, HTTP 502 (header rot), non-200 API
  status, or TLS/connection timeout — never hammers the edge with rapid retries
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

BASE_DIR = Path(__file__).resolve().parents[2]
SPEC_PATH = Path(__file__).resolve().parent / "spec.yaml"
RAW_DIR = BASE_DIR / ".data" / "0-raw" / "jin10_news"

sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
sys.path.insert(0, str(BASE_DIR / "0-dispatch"))
from dispatch_runtime import DispatchStopped, collect_plan  # noqa: E402
from news_plan import NewsPlan, list_document, news_parser, numeric_id, require_rows, run_cli  # noqa: E402

BRACKET_TITLE_RE = re.compile(r"^【([^】]{2,80})】")
FIRST_SENTENCE_RE = re.compile(r"^(.{4,38}?[。！？!?；;])")


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------
def derive_title(data: dict[str, Any], content: str) -> str:
    """
    Mirror of the news-domain title rule (diagnostics only — raw payload stays untouched):
    `data.title` -> `data.vip_title` (paywalled VIP/Plus flashes have empty content but a public title)
    -> leading 【...】 of `data.content` -> first sentence (<= 40 chars) -> `data.name` (数据类快讯).
    """
    for key in ("title", "vip_title"):
        val = str(data.get(key) or "").strip()
        if val:
            return val
    m = BRACKET_TITLE_RE.match(content)
    if m:
        return m.group(1).strip()
    m2 = FIRST_SENTENCE_RE.match(content)
    if m2:
        return m2.group(1).strip()
    name = str(data.get("name") or "").strip()
    if name:
        country = str(data.get("country") or "").strip()
        return f"{country}{name}".strip()[:40]
    return content[:40].strip()


def _safe_int(value: Any, default: int = 0) -> int:
    """Tolerant int cast for upstream flags (never let a type change crash the run)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _item_date(item: dict[str, Any]) -> str:
    """`time` is already Asia/Shanghai "YYYY-MM-DD HH:MM:SS" -> return "YYYY-MM-DD"."""
    tstr = str(item.get("time") or "").strip()
    if len(tstr) >= 10 and tstr[4] == "-" and tstr[7] == "-":
        return tstr[:10]
    return ""


def _coverage(ordered_envs):
    counts = dict.fromkeys((
        "data_title_nonempty", "vip_title_nonempty", "derived_title_nonempty",
        "content_nonempty", "content_empty", "paywalled_locked", "data_flash_items",
        "tags_nonempty", "remark_nonempty", "pic_nonempty", "important_count", "vip_count",
    ), 0)
    type_hist = {}
    for env in ordered_envs:
        pl = env.get("payload") or {}
        data = pl.get("data") if isinstance(pl.get("data"), dict) else {}
        content = str(data.get("content") or "").strip()
        counts["data_title_nonempty"] += bool(str(data.get("title") or "").strip())
        counts["vip_title_nonempty"] += bool(str(data.get("vip_title") or "").strip())
        counts["derived_title_nonempty"] += bool(derive_title(data, content))
        counts["content_nonempty" if content else "content_empty"] += 1
        counts["tags_nonempty"] += bool(pl.get("tags"))
        counts["remark_nonempty"] += bool(pl.get("remark"))
        counts["pic_nonempty"] += bool(str(data.get("pic") or "").strip())
        counts["important_count"] += _safe_int(pl.get("important")) == 1
        counts["vip_count"] += _safe_int(data.get("vip_level")) > 0
        kind = str(pl.get("type"))
        type_hist[kind] = type_hist.get(kind, 0) + 1
        if data.get("lock"):
            counts["paywalled_locked"] += 1
        elif kind == "1":
            counts["data_flash_items"] += 1
    return {**counts, "type_histogram": type_hist}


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
        date_of=_item_date, stop_on_seen_page=stop_on_seen_page,
        strategy="api_static_headless_with_headers",
    )
    spec = plan.spec
    base_query = {str(k): str(v) for k, v in (spec.get("query") or {}).items()}
    cursor_cfg = spec.get("cursor") or {}
    cursor_param = str(cursor_cfg.get("param") or "max_time")
    last_http_status: int | None = None
    page_size_observed = 0
    cursor: str | None = None
    page_log: list[dict[str, Any]] = []

    for page in plan.pages((900, 1800), delay_min_ms, delay_max_ms):
        params = dict(base_query)
        if cursor:
            params[cursor_param] = cursor

        response = yield plan.list_request(params)
        last_http_status = response.status_code
        if last_http_status == 502:
            raise DispatchStopped(f"Jin10 page {page}: HTTP 502, check x-app-id/x-version/handleError", 502)
        body = list_document(response)
        if body.get("status") not in (200, "200", None):
            raise DispatchStopped(f"Jin10 page {page}: invalid API status")
        items = require_rows(body.get("data"))
        endpoint = f"{plan.url}?{urlencode(params)}"
        stats = plan.add_page(items, endpoint, cursor=cursor)
        if not items:
            plan.stop_reason = "empty_page"
            break
        page_size_observed = page_size_observed or len(items)
        page_times = [str(item.get("time") or "").strip() for item in items]
        oldest = min(filter(None, page_times), default="")
        page_log.append({
            "page": page,
            "cursor": cursor,
            "items": len(items),
            "new_items": stats.new,
            "duplicate_items": stats.duplicates,
            "oldest_time": oldest,
            "newest_time": max(page_times),
        })
        if stats.duplicates == len(items):
            plan.stop_reason = "cursor_ignored_by_api"
            break
        if plan.should_stop(stats):
            break
        if not oldest:
            plan.stop_reason = "missing_cursor_time"
            break
        if cursor and oldest >= cursor:
            plan.stop_reason = "cursor_not_advancing"
            break
        cursor = oldest

    ordered = plan.ordered(lambda item: (str(item.get("time") or ""), numeric_id(item)))
    return (yield from plan.finish(
        ordered,
        entry_url=spec.get("entry_url"),
        query_template=base_query,
        pagination={"type": "cursor_time", "param": cursor_param, "page_size_observed": page_size_observed},
        last_http_status=last_http_status,
        concurrency=1,
        incremental_merge=plan.merge,
        stop_on_seen_page=plan.early_stop,
        lookback_days=lookback_days,
        field_coverage=_coverage(ordered),
        page_log=page_log,
        detail_enrichment={
            "enabled": False,
            "reason": "list payload already carries full `data.content`; paywalled VIP/Plus detail APIs untouched",
            "detail_url_template": spec.get("detail_url_template"),
        },
        collected_count=len(ordered),
        output_paths={
            "run_jsonl": str((RAW_DIR / f"{plan.run_id}.jsonl").relative_to(BASE_DIR)),
            "latest_jsonl": str((RAW_DIR / "latest.jsonl").relative_to(BASE_DIR)),
            "latest_meta": str((RAW_DIR / "latest_meta.json").relative_to(BASE_DIR)),
        },
    ))


def main() -> None:
    try:  # keep Chinese diagnostics printable on Windows consoles (cp936/gbk safe)
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except Exception:
        pass
    parser = news_parser("Collect 金十数据 flash newsflashes via public JSON API", jitter=True)
    run_cli(parser, collect)


if __name__ == "__main__":
    main()
