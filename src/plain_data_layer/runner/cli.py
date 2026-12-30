"""Standalone CLI entrypoint for flow packages (`flow run` and `flow replay`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .engine import replay, run


def main(argv: list[str] | None = None, default_package: str | Path | None = None) -> int:
    parser = argparse.ArgumentParser(prog="flow", description="Standalone data-flow package runner")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Execute a collection batch")
    p_run.add_argument("--package", default=str(default_package) if default_package else ".", help="Path to flow package directory")
    p_run.add_argument("--config", required=True, help="Path to runtime JSON config")
    p_run.add_argument("--output", required=True, help="Output directory for batches")
    p_run.add_argument("--baseline", default=None, help="Optional baseline batch directory")
    p_run.add_argument("--platform-batch-id", default=None, help="Optional platform batch ID")
    p_run.add_argument("--batch-label", default=None, help="Optional human batch label")

    p_rep = sub.add_parser("replay", help="Offline replay from an existing raw batch directory")
    p_rep.add_argument("--package", default=str(default_package) if default_package else ".", help="Path to flow package directory")
    p_rep.add_argument("--input", required=True, help="Input raw batch directory")
    p_rep.add_argument("--output", required=True, help="Output directory for replay batch")
    p_rep.add_argument("--config", default=None, help="Optional runtime JSON config")
    p_rep.add_argument("--baseline", default=None, help="Optional baseline batch directory")

    args = parser.parse_args(argv)
    if args.command == "run":
        result = run(
            package=args.package,
            config=args.config,
            output=args.output,
            baseline_dir=args.baseline,
            platform_batch_id=args.platform_batch_id,
            batch_label=args.batch_label,
        )
    else:
        result = replay(
            package=args.package,
            input_dir=args.input,
            output=args.output,
            config=args.config,
            baseline_dir=args.baseline,
        )

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result["exit_code"])


if __name__ == "__main__":
    pkg_guess = Path(__file__).resolve().parents[2]
    sys.exit(main(default_package=pkg_guess))
