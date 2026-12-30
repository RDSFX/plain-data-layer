"""Source entry point. The shared collector submits requests to the dispatcher."""
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
from beisen_collector import collect_beisen  # noqa: E402

SPEC_PATH = Path(__file__).resolve().with_name("spec.yaml")


def collect(run_id: str | None = None) -> dict:
    return collect_beisen(SPEC_PATH, run_id=run_id)


if __name__ == "__main__":
    print(json.dumps(collect(), ensure_ascii=False, indent=2))
