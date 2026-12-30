"""
0-collect/techflow_news/collect.py

Collects 7x24h newsflashes from TechFlow 深潮 public P1 REST JSON API
(`https://api.techflowpost.com/api/client/newsflashes`) and writes unified
data-flow raw JSONL envelopes to `.data/0-raw/techflow_news/`.

Features:
- Pure static HTTP P1 JSON API (page_size up to 100, zero browser/cookies/CSRF)
- Configurable history depth via `spec.yaml` (`max_pages`, `page_size`) or CLI
  (`--max-pages`, `--lookback-days`, `--category-id`, `--no-merge`)
- Incremental merge with existing `.data/0-raw/techflow_news/latest.jsonl` so
  historical newsflashes accumulate across runs without losing older items
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parents[2]
SPEC_PATH = Path(__file__).resolve().parent / "spec.yaml"
RAW_DIR = BASE_DIR / ".data" / "0-raw" / "techflow_news"

sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
sys.path.insert(0, str(BASE_DIR / "0-dispatch"))
from dispatch_runtime import collect_plan  # noqa: E402
from news_plan import NewsPlan, news_parser, numeric_id, run_cli  # noqa: E402
from raw_io import parse_utc_to_cn as _parse_utc_to_cn  # noqa: E402


@collect_plan(SPEC_PATH)
def collect(
    run_id: str | None = None,
    max_pages: int | None = None,
    page_size: int | None = None,
    lookback_days: int | None = None,
    category_id: int | None = None,
    incremental_merge: bool | None = None,
) -> dict[str, Any]:
    plan = NewsPlan(
        SPEC_PATH, RAW_DIR, run_id, max_pages, lookback_days, incremental_merge,
        date_of=lambda item: _parse_utc_to_cn(item.get("created_at"))[0],
    )
    size = int(plan.spec.get("page_size", 100) if page_size is None else page_size)
    total = yield from plan.json_pages(
        size,
        query=lambda page: {"page": page, "page_size": size},
        filters={"category_id": category_id} if category_id is not None else {},
        total_field="total",
    )
    ordered = plan.ordered(lambda item: (str(item.get("created_at") or ""), numeric_id(item)))
    return (yield from plan.finish(
        ordered, page_size=size, category_id_filter=category_id,
        api_reported_count=None, api_total_archive=total,
    ))


def main() -> None:
    parser = news_parser("Collect TechFlow 7x24h newsflashes via public JSON API",
                         page_size="Override page_size (max 100)")
    parser.add_argument("--category-id", type=int, default=None, help="Optional tab filter (1006=加密动态, 1005=AI前沿, 1004=股市观察)")
    run_cli(parser, collect)


if __name__ == "__main__":
    main()
