"""
0-collect/shopee_jobs/collect.py

Thin entry point delegating to shared MokaHR P3+PG collector (`0-collect/_common/mokahr_collector.py`).
"""

from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
from mokahr_collector import cli_main, collect_mokahr  # noqa: E402

SPEC_PATH = Path(__file__).resolve().parent / "spec.yaml"


def collect(run_id: str | None = None, detail_budget_override: int | None = None) -> dict:
    return collect_mokahr(SPEC_PATH, run_id=run_id, detail_budget_override=detail_budget_override)


if __name__ == "__main__":
    cli_main(SPEC_PATH, description="Collect Shopee MokaHR jobs via shared P3+PG collector")
