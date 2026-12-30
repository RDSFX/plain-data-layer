"""
0-collect/coinmeta_news/collect.py

Collects newsflashes from CoinMeta 币界网 public P1 REST JSON API
(`https://api.shlwsj.asia/bjw-front/pc/newsflash/v1/open/pageV2`) and writes
unified data-flow raw JSONL envelopes to `.data/0-raw/coinmeta_news/`.

Conservative Dynamic-Stream Features:
- Strictly sequential pagination (concurrency=1) with 1.2s - 2.2s random jitter
- Incremental merge with local `latest.jsonl` + early-stop on already-seen pages
- Immediate circuit-breaker on HTTP 403/429/503, non-200 API code, or network timeout
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parents[2]
SPEC_PATH = Path(__file__).resolve().parent / "spec.yaml"
RAW_DIR = BASE_DIR / ".data" / "0-raw" / "coinmeta_news"

sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
sys.path.insert(0, str(BASE_DIR / "0-dispatch"))
from dispatch_runtime import DispatchStopped, collect_plan  # noqa: E402
from news_plan import NewsPlan, list_document, news_parser, numeric_id, require_rows, run_cli  # noqa: E402
from dataflow.values import epoch_to_cn as _ms_to_cn  # noqa: E402


def _timestamp(item):
    return item.get("publishTime") or item.get("createTime")


@collect_plan(SPEC_PATH)
def collect(
    run_id: str | None = None,
    max_pages: int | None = None,
    page_size: int | None = None,
    lookback_days: int | None = None,
    incremental_merge: bool | None = None,
    stop_on_seen_page: bool | None = None,
    delay_min_ms: int | None = None,
    delay_max_ms: int | None = None,
) -> dict[str, Any]:
    plan = NewsPlan(
        SPEC_PATH, RAW_DIR, run_id, max_pages, lookback_days, incremental_merge,
        date_of=lambda item: _ms_to_cn(_timestamp(item))[0],
        stop_on_seen_page=stop_on_seen_page,
    )
    size = int(plan.spec.get("page_size", 50) if page_size is None else page_size)
    total = None
    first_id = None
    for page in plan.pages((1200, 2200), delay_min_ms, delay_max_ms):
        params = {"pageNum": page, "pageSize": size}
        if first_id is not None:
            params["firstId"] = first_id
        response = yield plan.list_request(params)
        body = list_document(response)
        data = body.get("data")
        if body.get("code") != 200 or not isinstance(data, dict):
            raise DispatchStopped(f"CoinMeta page {page}: invalid API response")
        rows = require_rows(data.get("rows"))
        if total is None and data.get("total") is not None:
            total = int(data["total"])

        endpoint = f"{plan.url}?pageNum={page}&pageSize={size}"
        if first_id:
            endpoint += f"&firstId={first_id}"
        stats = plan.add_page(rows, endpoint)
        if not rows:
            plan.stop_reason = "empty_page"
            break
        if page == 1 and rows[0].get("id") is not None:
            first_id = int(rows[0]["id"])
        if plan.should_stop(stats, end=len(rows) < size):
            break

    ordered = plan.ordered(lambda item: (int(_timestamp(item) or 0), numeric_id(item)))
    return (yield from plan.finish(
        ordered, page_size=size, api_reported_count=None, api_total_archive=total,
    ))


def main() -> None:
    parser = news_parser("Collect CoinMeta newsflashes via conservative P1 REST JSON API",
                         page_size="Override pageSize (default 50)", jitter=True)
    run_cli(parser, collect)


if __name__ == "__main__":
    main()
