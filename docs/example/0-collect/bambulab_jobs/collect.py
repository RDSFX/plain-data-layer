"""
0-collect/bambulab_jobs/collect.py

Deterministic P2 CSRF-session static HTTP collector for Bambu Lab (拓竹科技 · 飞书招聘)
covering both social (`experienced`) and campus/intern (`campus`) portals via
shared `0-collect/_common/feishu_collector.py`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
from feishu_collector import collect_feishu  # noqa: E402

SPEC_PATH = Path(__file__).resolve().parent / "spec.yaml"


def collect(run_id: str | None = None) -> dict:
    return collect_feishu(SPEC_PATH, run_id=run_id)


if __name__ == "__main__":
    print(json.dumps(collect(), ensure_ascii=False, indent=2))
