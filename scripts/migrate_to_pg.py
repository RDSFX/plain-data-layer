"""Initialize PostgreSQL schema and migrate local data/ (state.json, runs, sessions) to PGSQL."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.platform.pg_store import PostgresStore
from plain_data_layer.runner.utils import read_json


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate plain-data-layer local JSON state to PostgreSQL")
    parser.add_argument("--dsn", default=None, help="Explicit PostgreSQL DSN (overrides env & config/database.yaml)")
    parser.add_argument("--data-dir", default=None, help="Local data directory (default: ./data)")
    args = parser.parse_args()

    data_dir = Path(args.data_dir).resolve() if args.data_dir else (ROOT / "data")
    state_file = data_dir / "state.json"
    pg = PostgresStore(ROOT, dsn=args.dsn, enabled=True)

    if not pg.probe(force=True):
        st = pg.status()
        print(f"ERROR: Could not connect to PostgreSQL: {st.get('last_error') or st.get('dsn_source')}", file=sys.stderr)
        sys.exit(1)

    state = read_json(state_file) if state_file.exists() else {}
    summary = pg.sync_from_disk(state, data_dir / "runs", data_dir / "sessions")
    print(json.dumps({"ok": True, "synced": summary, "database": pg.status()}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
