"""Preview or transactionally import local state, runs and sessions into PostgreSQL."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.platform.pg_store import PostgresStore


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", help="Prefer the configured DSN to avoid exposing credentials in shell history")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", help="Read-only preview (default)")
    modes.add_argument("--apply", action="store_true", help="Commit an import after reviewing the preview")
    parser.add_argument("--confirm-replace", action="store_true", help="Permit updates and deletions on --apply")
    args = parser.parse_args()
    if args.confirm_replace and not args.apply:
        parser.error("--confirm-replace requires --apply")
    data = args.data_dir.resolve()
    try:
        state = json.loads((data / "state.json").read_text(encoding="utf-8"))
        pg = PostgresStore(ROOT, dsn=args.dsn, enabled=True)
        summary = pg.sync_from_disk(
            state, data / "runs", data / "sessions", dry_run=not args.apply, confirm_replace=args.confirm_replace
        )
    except Exception as exc:
        print(
            f"Migration failed: {exc if isinstance(exc, (ValueError, OSError)) else type(exc).__name__}",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
