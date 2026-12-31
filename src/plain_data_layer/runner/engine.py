"""Unified execution entrypoints: run(package, config, output) & replay(package, input_dir, output)."""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Any

from .clean import run_clean
from .collect import run_collection
from .inspect import run_inspect
from .manifest import check_component, require_valid_package
from .utils import new_run_id, read_json, sha256_file, utc_now_iso, write_json


def _load_package_configs(package_dir: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    manifest = require_valid_package(package_dir)
    target = read_json(package_dir / "target.json")
    site_cfg = read_json(package_dir / "config" / "site.json")
    dispatch_cfg = read_json(package_dir / "config" / "dispatch.json")
    return manifest, target, site_cfg, dispatch_cfg


def run(
    package: str | Path,
    config: str | Path | dict[str, Any] | None,
    output: str | Path,
    *,
    run_id: str | None = None,
    mode: str = "run",
    baseline_dir: str | Path | None = None,
    platform_batch_id: str | None = None,
    batch_label: str | None = None,
    clean_overrides: dict[str, Any] | None = None,
    check_expected: bool | None = None,
) -> dict[str, Any]:
    """Single shared execution entry for BOTH platform scheduler and standalone CLI.

    Guarantees:
    - Zero LLM/model calls and zero controller callbacks.
    - Every invocation creates a unique batch directory under `output` (never overwrites).
    """
    package_dir = Path(package).absolute()
    manifest, target, site_cfg, dispatch_cfg = _load_package_configs(package_dir)

    if config is None:
        run_cfg: dict[str, Any] = {}
    elif isinstance(config, dict):
        run_cfg = dict(config)
    else:
        run_cfg = read_json(config)

    if baseline_dir is None and run_cfg.get("baseline_dir"):
        baseline_dir = Path(run_cfg["baseline_dir"])
    baseline_path = Path(baseline_dir).resolve() if baseline_dir else None

    if check_expected is None:
        check_expected = bool(run_cfg.get("check_expected", True))

    if clean_overrides is None and run_cfg.get("clean_overrides"):
        clean_overrides = run_cfg["clean_overrides"]

    output_root = Path(output).resolve()
    if output_root.is_relative_to(package_dir.resolve()):
        raise ValueError("Runner output must be outside package")
    output_root.mkdir(parents=True, exist_ok=True)
    run_id = run_id or new_run_id("run")
    check_component(run_id)
    batch_dir = output_root / run_id
    batch_dir.mkdir(parents=True, exist_ok=False)

    started_at = utc_now_iso()
    t0 = time.monotonic()

    collect_summary = run_collection(
        package_dir=package_dir,
        target=target,
        site_cfg=site_cfg,
        dispatch_cfg=dispatch_cfg,
        run_cfg=run_cfg,
        batch_dir=batch_dir,
    )
    clean_summary = run_clean(
        package_dir=package_dir,
        target=target,
        batch_dir=batch_dir,
        clean_overrides=clean_overrides,
    )
    quality = run_inspect(
        package_dir=package_dir,
        target=target,
        batch_dir=batch_dir,
        collect_summary=collect_summary,
        clean_summary=clean_summary,
        baseline_dir=baseline_path,
        check_expected=check_expected,
    )

    finished_at = utc_now_iso()
    duration_ms = int((time.monotonic() - t0) * 1000)
    exit_code = int(quality["exit_code"])
    status = "ok" if exit_code == 0 else ("quality_failed" if exit_code == 2 else "execution_failed")

    pag_decision = collect_summary.get("pagination_decision")
    if isinstance(pag_decision, dict):
        pag_decision = {
            **pag_decision,
            "run_id": run_id,
            "collection_status": "success" if collect_summary.get("completed") else "failed",
            "collection_ms": duration_ms,
            "record_count": quality.get("unique_records"),
            "details": sum(1 for t in (clean_summary.get("detail_count"),) if isinstance(t, int))
            if clean_summary.get("detail_count") is None
            else int(clean_summary.get("detail_count") or 0),
        }

    run_record = {
        "run_id": run_id,
        "batch_label": batch_label or run_cfg.get("batch_label") or run_id,
        "mode": mode,
        "source_id": target["source_id"],
        "flow_version": manifest.get("flow_version", "v1"),
        "target_version": target.get("target_version", 1),
        "runner_version": manifest.get("runner_version", "0.5.0"),
        "package_checksum": sha256_file(package_dir / "manifest.json"),
        "scope_mode": target.get("scope", {}).get("mode", "snapshot"),
        "platform_batch_id": platform_batch_id,
        "source_run_id": None,
        "actual_dispatch": collect_summary["actual_dispatch"],
        "pagination_decision": pag_decision,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_ms": duration_ms,
        "baseline": quality.get("baseline"),
        "status": status,
        "exit_code": exit_code,
        "gate_decision": quality["gate_decision"],
        "site_requests": collect_summary["site_requests"],
        "model_calls": 0,
        "batch_dir": str(batch_dir),
        "reports": {
            "quality": "quality.json",
            "changes": "changes.jsonl",
        },
        "artifacts": {
            "tasks": "tasks.jsonl",
            "attempts": "attempts.jsonl",
            "records": "records.jsonl",
            "clean": "clean.jsonl",
            "raw_dir": "raw",
        },
    }
    write_json(batch_dir / "run.json", run_record)
    return run_record


def replay(
    package: str | Path,
    input_dir: str | Path,
    output: str | Path,
    *,
    config: str | Path | dict[str, Any] | None = None,
    baseline_dir: str | Path | None = None,
    clean_overrides: dict[str, Any] | None = None,
    check_expected: bool | None = None,
) -> dict[str, Any]:
    """Offline replay from an existing raw batch directory: zero site requests, zero model calls."""
    package_dir = Path(package).absolute()
    raw_src = Path(input_dir).resolve()
    manifest, target, _site_cfg, _dispatch_cfg = _load_package_configs(package_dir)

    if config is None:
        run_cfg: dict[str, Any] = {}
    elif isinstance(config, dict):
        run_cfg = dict(config)
    else:
        run_cfg = read_json(config)

    if baseline_dir is None and run_cfg.get("baseline_dir"):
        baseline_dir = Path(run_cfg["baseline_dir"])
    baseline_path = Path(baseline_dir).resolve() if baseline_dir else None

    if check_expected is None:
        check_expected = bool(run_cfg.get("check_expected", True))
    if clean_overrides is None and run_cfg.get("clean_overrides"):
        clean_overrides = run_cfg["clean_overrides"]

    output_root = Path(output).resolve()
    if output_root.is_relative_to(package_dir.resolve()):
        raise ValueError("Runner output must be outside package")
    output_root.mkdir(parents=True, exist_ok=True)
    run_id = new_run_id("replay")
    batch_dir = output_root / run_id
    batch_dir.mkdir(parents=True, exist_ok=False)

    # Copy raw evidence references into replay batch so replay batch is self-contained & old batch untouched
    for fname in ("tasks.jsonl", "attempts.jsonl", "records.jsonl"):
        src_file = raw_src / fname
        if src_file.exists():
            shutil.copy2(src_file, batch_dir / fname)
    if (raw_src / "raw").exists():
        shutil.copytree(raw_src / "raw", batch_dir / "raw")

    source_run_meta = read_json(raw_src / "run.json") if (raw_src / "run.json").exists() else {}
    source_quality = read_json(raw_src / "quality.json") if (raw_src / "quality.json").exists() else {}
    source_run_id = source_run_meta.get("run_id") or raw_src.name

    started_at = utc_now_iso()
    t0 = time.monotonic()

    collect_summary = {
        "completed": source_quality.get("exit_code", 0) != 3,
        "execution_error": source_quality.get("execution_error"),
        "declared_total": source_quality.get("declared_total"),
        "completed_pages": source_quality.get("completed_pages"),
        "site_requests": 0,
        "recovered_timeouts": source_quality.get("recovered_timeouts"),
        "invalid_responses": source_quality.get("invalid_responses"),
        "edges": source_quality.get("edges"),
        "actual_dispatch": {"mode": "offline_replay", "source_run_id": source_run_id},
    }

    clean_summary = run_clean(
        package_dir=package_dir,
        target=target,
        batch_dir=batch_dir,
        raw_source_dir=batch_dir,
        clean_overrides=clean_overrides,
    )
    quality = run_inspect(
        package_dir=package_dir,
        target=target,
        batch_dir=batch_dir,
        collect_summary=collect_summary,
        clean_summary=clean_summary,
        raw_source_dir=batch_dir,
        baseline_dir=baseline_path,
        check_expected=check_expected,
    )

    finished_at = utc_now_iso()
    duration_ms = int((time.monotonic() - t0) * 1000)
    exit_code = int(quality["exit_code"])
    status = "ok" if exit_code == 0 else ("quality_failed" if exit_code == 2 else "execution_failed")

    run_record = {
        "run_id": run_id,
        "batch_label": run_id,
        "mode": "replay",
        "source_id": target["source_id"],
        "flow_version": manifest.get("flow_version", "v1"),
        "target_version": target.get("target_version", 1),
        "runner_version": manifest.get("runner_version", "0.5.0"),
        "package_checksum": sha256_file(package_dir / "manifest.json"),
        "scope_mode": target.get("scope", {}).get("mode", "snapshot"),
        "platform_batch_id": None,
        "source_run_id": source_run_id,
        "actual_dispatch": collect_summary["actual_dispatch"],
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_ms": duration_ms,
        "baseline": quality.get("baseline"),
        "status": status,
        "exit_code": exit_code,
        "gate_decision": quality["gate_decision"],
        "site_requests": 0,
        "model_calls": 0,
        "batch_dir": str(batch_dir),
        "reports": {
            "quality": "quality.json",
            "changes": "changes.jsonl",
        },
        "artifacts": {
            "tasks": "tasks.jsonl",
            "attempts": "attempts.jsonl",
            "records": "records.jsonl",
            "clean": "clean.jsonl",
            "raw_dir": "raw",
        },
    }
    write_json(batch_dir / "run.json", run_record)
    return run_record
