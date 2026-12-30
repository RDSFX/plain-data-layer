"""
0-collect/bilibili_jobs/collect.py

Auto-generated thin entry point delegating to shared Generic HTTP P1 (+PG DetailCache) collector.
"""

from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
from generic_http_collector import cli_main, collect_generic_http  # noqa: E402

SPEC_PATH = Path(__file__).resolve().parent / "spec.yaml"


def collect(run_id: str | None = None, detail_budget_override: int | None = None) -> dict:
    return collect_generic_http(SPEC_PATH, run_id=run_id, detail_budget_override=detail_budget_override)


if __name__ == "__main__":
    cli_main(SPEC_PATH, description="Collect bilibili jobs via generic HTTP collector")
