"""Pure-stdlib independent batch inspector: coverage, raw-vs-clean alignment, expected regression, baseline diff."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .utils import read_json, read_jsonl, write_json, write_jsonl


def _is_missing(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        return False
    if isinstance(val, str):
        return val.strip() == ""
    if isinstance(val, list):
        return len(val) == 0
    return False


def _canonical_record_view(row: dict[str, Any], fields: list[str], include_keywords: bool) -> dict[str, Any]:
    view: dict[str, Any] = {"source_id": row.get("source_id")}
    for f in fields:
        view[f] = row.get(f)
    if include_keywords and "keywords" in row:
        view["keywords"] = row.get("keywords", [])
    return view


def _is_comparable_baseline(baseline_run: dict[str, Any], target: dict[str, Any]) -> bool:
    if baseline_run.get("exit_code") != 0:
        return False
    if baseline_run.get("source_id") != target.get("source_id"):
        return False
    b_scope = baseline_run.get("scope_mode")
    t_scope = target.get("scope", {}).get("mode")
    if b_scope and t_scope and b_scope != t_scope:
        return False
    return True


def run_inspect(
    package_dir: Path,
    target: dict[str, Any],
    batch_dir: Path,
    collect_summary: dict[str, Any],
    clean_summary: dict[str, Any],
    raw_source_dir: Path | None = None,
    baseline_dir: Path | None = None,
    check_expected: bool = True,
) -> dict[str, Any]:
    """Inspect coverage, field completeness, expected regression, and baseline diff."""
    src_dir = raw_source_dir or batch_dir
    tasks = read_jsonl(src_dir / "tasks.jsonl")
    attempts = read_jsonl(src_dir / "attempts.jsonl")
    raw_records = read_jsonl(src_dir / "records.jsonl")
    clean_rows = read_jsonl(batch_dir / "clean.jsonl")

    source_id = target["source_id"]
    target_fields: dict[str, str] = target.get("fields", {})
    max_missing: dict[str, float] = target.get("max_missing", {})
    scope = target.get("scope", {})
    scope_mode = scope.get("mode", "snapshot")
    coverage_cfg = target.get("coverage", {})
    key_fields = target.get("key", ["source_id", "id"])
    non_source_key = [k for k in key_fields if k != "source_id"]
    primary_id_field = non_source_key[0] if non_source_key else "id"

    # 1. Task & attempt metrics
    logical_tasks = len(tasks)
    attempts_count = len(attempts)
    successes = sum(1 for a in attempts if a.get("status") == "ok")
    failed_tasks = [t["task_id"] for t in tasks if t.get("status") != "completed"]
    recovered_timeouts = collect_summary.get("recovered_timeouts")
    if recovered_timeouts is None:
        # Derive from attempts on replay
        by_task: dict[str, list[dict[str, Any]]] = {}
        for a in attempts:
            by_task.setdefault(a["task_id"], []).append(a)
        recovered_timeouts = sum(
            1
            for t_atts in by_task.values()
            if any(a.get("status") == "timeout" for a in t_atts)
            and any(a.get("status") == "ok" for a in t_atts)
        )
    invalid_responses = collect_summary.get("invalid_responses")
    if invalid_responses is None:
        invalid_responses = sum(1 for a in attempts if a.get("status") == "invalid_response")

    # 2. Raw list/unique record metrics
    list_rows = [r for r in raw_records if r.get("kind") == "list"]
    raw_list_rows = len(list_rows)
    raw_unique_ids_ordered: list[str] = []
    raw_unique_set: set[str] = set()
    missing_key_raw = 0
    for r in list_rows:
        bid = r.get("business_id")
        if not bid:
            missing_key_raw += 1
            continue
        if bid not in raw_unique_set:
            raw_unique_set.add(bid)
            raw_unique_ids_ordered.append(bid)
    duplicate_list_rows = max(0, raw_list_rows - missing_key_raw - len(raw_unique_ids_ordered))

    # 3. Raw vs Clean alignment
    clean_by_bid: dict[str, dict[str, Any]] = {}
    clean_ids_ordered: list[str] = []
    for row in clean_rows:
        bid = str(row.get(primary_id_field) or "")
        if bid:
            clean_by_bid[bid] = row
            clean_ids_ordered.append(bid)

    missing_from_clean = [bid for bid in raw_unique_ids_ordered if bid not in clean_by_bid]
    extra_in_clean = [bid for bid in clean_ids_ordered if bid not in raw_unique_set]

    # 4. Field completeness (denominator is ALWAYS raw unique applicable records!)
    applicable_denominator = len(raw_unique_ids_ordered)
    source_missing: list[str] = []
    clean_missing: list[str] = []
    unverified_missing: list[str] = []
    field_stats: dict[str, Any] = {}
    quality_reasons: list[str] = []

    for field_name in target_fields:
        missing_count = 0
        src_miss_count = 0
        cln_miss_count = 0
        for bid in raw_unique_ids_ordered:
            row = clean_by_bid.get(bid)
            if row is None:
                # Dropped row counts as clean missing for every field
                missing_count += 1
                cln_miss_count += 1
                clean_missing.append(f"{bid}.{field_name}")
                continue
            val = row.get(field_name)
            if _is_missing(val):
                missing_count += 1
                # Look up reason recorded by cleaner
                anom = next((a for a in row.get("anomalies", []) if a.get("field") == field_name), None)
                reason = anom.get("reason") if anom else "unknown"
                if reason == "source_empty":
                    src_miss_count += 1
                    src_path = (anom or {}).get("configured_path") or field_name
                    source_missing.append(f"{bid}.{src_path}")
                elif reason in ("path_unmatched", "transform_failed"):
                    cln_miss_count += 1
                    clean_missing.append(f"{bid}.{field_name}")
                else:
                    unverified_missing.append(f"{bid}.{field_name}")

        if applicable_denominator == 0:
            rate = None
        else:
            rate = missing_count / applicable_denominator

        threshold = float(max_missing.get(field_name, 0.0))
        exceeded = rate is not None and rate > threshold
        field_stats[field_name] = {
            "applicable_denominator": applicable_denominator,
            "missing_count": missing_count,
            "source_missing_count": src_miss_count,
            "clean_missing_count": cln_miss_count,
            "missing_rate": round(rate, 6) if rate is not None else None,
            "missing_fraction": f"{missing_count}/{applicable_denominator}" if applicable_denominator else "N/A",
            "max_missing": threshold,
            "passed": not exceeded,
        }
        if exceeded:
            quality_reasons.append(
                f"Field '{field_name}' missing {missing_count}/{applicable_denominator} exceeds max_missing={threshold}"
            )

    if missing_from_clean:
        quality_reasons.append(f"Clean output missing raw records: {missing_from_clean}")
    if extra_in_clean:
        quality_reasons.append(f"Clean output has unexpected extra records: {extra_in_clean}")
    if missing_key_raw > 0:
        quality_reasons.append(f"Raw records missing primary key: {missing_key_raw}")

    # 5. Execution & coverage checks
    exec_error = collect_summary.get("execution_error")
    completed = bool(collect_summary.get("completed", True)) and not failed_tasks and exec_error is None

    declared_total = collect_summary.get("declared_total")
    completed_pages = collect_summary.get("completed_pages")
    if completed_pages is None:
        completed_pages = sum(1 for t in tasks if t.get("task_type") == "list" and t.get("status") == "completed")

    coverage_basis = coverage_cfg.get("basis", "declared_total")
    gap = None
    global_coverage = None
    coverage_passed = True

    if scope_mode == "snapshot" and coverage_basis == "declared_total":
        if declared_total is not None and int(declared_total) > 0:
            gap = max(0, int(declared_total) - len(raw_unique_ids_ordered))
            global_coverage = round(len(raw_unique_ids_ordered) / declared_total, 6)
            if "min_ratio" in coverage_cfg and coverage_cfg["min_ratio"] is not None:
                min_ratio = float(coverage_cfg["min_ratio"])
                if global_coverage < min_ratio:
                    coverage_passed = False
                    quality_reasons.append(
                        f"Coverage ratio {global_coverage} ({len(raw_unique_ids_ordered)}/{declared_total}) below min_ratio={min_ratio}"
                    )
            else:
                max_gap = int(coverage_cfg.get("max_gap", 0))
                if gap > max_gap:
                    coverage_passed = False
                    quality_reasons.append(f"Coverage gap {gap} exceeds max_gap={max_gap}")
        elif declared_total == 0:
            gap = 0
            global_coverage = 1.0
        else:
            # Declared total missing when snapshot requires it
            if completed:
                coverage_passed = False
                quality_reasons.append("Declared total missing for snapshot coverage check")
    elif scope_mode == "snapshot" and coverage_basis == "pages_exhausted":
        global_coverage = None
        if completed and len(raw_unique_ids_ordered) == 0:
            coverage_passed = False
            quality_reasons.append("No records collected across exhausted pages")
    elif scope_mode == "window":
        req_pages = int(coverage_cfg.get("required", scope.get("pages", 1)))
        global_coverage = None  # Never fabricate global coverage when site total is unknown
        if completed_pages < req_pages:
            completed = False
            if exec_error is None:
                exec_error = {
                    "category": "pagination_error",
                    "message": f"Window requires {req_pages} pages, completed only {completed_pages}",
                }

    # 6. Independent expected regression (if sample_ref present & enabled)
    expected_check = None
    sample_ref = target.get("sample_ref")
    if check_expected and sample_ref:
        exp_path = package_dir / sample_ref
        if exp_path.exists():
            expected_rows = read_jsonl(exp_path)
            exp_by_bid = {str(r[primary_id_field]): r for r in expected_rows if primary_id_field in r}
            exp_missing = [bid for bid in exp_by_bid if bid not in clean_by_bid]
            exp_extra = [bid for bid in clean_by_bid if bid not in exp_by_bid]
            field_mismatches = []
            for bid, exp_row in exp_by_bid.items():
                if bid not in clean_by_bid:
                    continue
                got_row = clean_by_bid[bid]
                include_kw = "keywords" in exp_row
                e_view = _canonical_record_view(exp_row, list(target_fields.keys()), include_kw)
                g_view = _canonical_record_view(got_row, list(target_fields.keys()), include_kw)
                if e_view != g_view:
                    field_mismatches.append({"id": bid, "expected": e_view, "actual": g_view})
            exp_passed = not exp_missing and not exp_extra and not field_mismatches
            expected_check = {
                "sample_ref": sample_ref,
                "passed": exp_passed,
                "missing": exp_missing,
                "extra": exp_extra,
                "field_mismatches": field_mismatches,
            }
            if not exp_passed:
                quality_reasons.append(
                    f"Independent expected regression mismatch: missing={exp_missing}, extra={exp_extra}, field_mismatches={len(field_mismatches)}"
                )

    # 7. Determine final exit code (3 takes precedence over 2)
    if not completed:
        exit_code = 3
        gate_decision = "block"
        reasons = [exec_error["message"]] if exec_error else [f"Unfinished tasks: {failed_tasks}"]
    elif quality_reasons or not coverage_passed:
        exit_code = 2
        gate_decision = "block"
        reasons = quality_reasons
    else:
        exit_code = 0
        gate_decision = "allow"
        reasons = []

    # 8. Baseline comparison (only when completed and comparable baseline exists)
    baseline_id = None
    changes_summary: dict[str, Any] | None = None
    change_rows: list[dict[str, Any]] = []

    if baseline_dir is not None and (baseline_dir / "run.json").exists():
        base_run = read_json(baseline_dir / "run.json")
        if _is_comparable_baseline(base_run, target):
            baseline_id = base_run.get("batch_label") or base_run.get("run_id")
            if exit_code != 3:
                base_clean = read_jsonl(baseline_dir / "clean.jsonl")
                base_by_bid = {str(r.get(primary_id_field)): r for r in base_clean if r.get(primary_id_field)}
                cur_ids = clean_ids_ordered
                base_ids = [str(r.get(primary_id_field)) for r in base_clean if r.get(primary_id_field)]

                if scope_mode == "window":
                    entered = [bid for bid in cur_ids if bid not in base_by_bid]
                    slid_out = [bid for bid in base_ids if bid not in clean_by_bid]
                    changes_summary = {
                        "entered": entered,
                        "slid_out": slid_out,
                        "confirmed_deleted": [],
                    }
                    for bid in entered:
                        change_rows.append(
                            {
                                "type": "entered",
                                "record_id": f"{source_id}:{bid}",
                                "id": bid,
                                "new_refs": clean_by_bid[bid].get("raw_refs", []),
                            }
                        )
                    for bid in slid_out:
                        change_rows.append(
                            {
                                "type": "slid_out",
                                "record_id": f"{source_id}:{bid}",
                                "id": bid,
                                "old_refs": base_by_bid[bid].get("raw_refs", []),
                            }
                        )
                else:
                    added = [bid for bid in cur_ids if bid not in base_by_bid]
                    removed = [bid for bid in base_ids if bid not in clean_by_bid] if exit_code == 0 else []
                    changed = []
                    for bid in cur_ids:
                        if bid in base_by_bid:
                            diffs = {}
                            for f in target_fields:
                                ov = base_by_bid[bid].get(f)
                                nv = clean_by_bid[bid].get(f)
                                if ov != nv:
                                    diffs[f] = {"old": ov, "new": nv}
                            if diffs:
                                changed.append(bid)
                                change_rows.append(
                                    {
                                        "type": "changed",
                                        "record_id": f"{source_id}:{bid}",
                                        "id": bid,
                                        "fields": diffs,
                                        "old_refs": base_by_bid[bid].get("raw_refs", []),
                                        "new_refs": clean_by_bid[bid].get("raw_refs", []),
                                    }
                                )
                    for bid in added:
                        change_rows.append(
                            {
                                "type": "added",
                                "record_id": f"{source_id}:{bid}",
                                "id": bid,
                                "new_refs": clean_by_bid[bid].get("raw_refs", []),
                            }
                        )
                    for bid in removed:
                        change_rows.append(
                            {
                                "type": "removed",
                                "record_id": f"{source_id}:{bid}",
                                "id": bid,
                                "old_refs": base_by_bid[bid].get("raw_refs", []),
                            }
                        )
                    changes_summary = {
                        "added": added,
                        "changed": changed,
                        "removed": removed,
                    }

    write_jsonl(batch_dir / "changes.jsonl", change_rows)

    # Derive edges from tasks if not supplied in collect_summary (replay)
    edges = collect_summary.get("edges")
    if edges is None:
        edges = []
        for t in tasks:
            for p in t.get("parents", []):
                edges.append([p, t["task_id"]])

    quality = {
        "source_id": source_id,
        "scope_mode": scope_mode,
        "exit_code": exit_code,
        "gate_decision": gate_decision,
        "reasons": reasons,
        "execution_error": exec_error,
        "logical_tasks": logical_tasks,
        "attempts": attempts_count,
        "successes": successes,
        "failed_tasks": failed_tasks,
        "recovered_timeouts": recovered_timeouts,
        "invalid_responses": invalid_responses,
        "edges": edges,
        "raw_list_rows": raw_list_rows,
        "duplicate_list_rows": duplicate_list_rows,
        "unique_records": len(raw_unique_ids_ordered),
        "clean_records": len(clean_rows),
        "ids": clean_ids_ordered if scope_mode == "window" else raw_unique_ids_ordered,
        "declared_total": declared_total,
        "gap": gap,
        "completed_pages": completed_pages,
        "global_coverage": global_coverage,
        "required_denominator": applicable_denominator,
        "missing": missing_from_clean,
        "extra": extra_in_clean,
        "source_missing": source_missing,
        "clean_missing": clean_missing,
        "unverified_missing": unverified_missing,
        "field_stats": field_stats,
        "keyword_hits": clean_summary.get("keyword_hits", []),
        "expected_check": expected_check,
        "baseline": baseline_id,
        "changes": changes_summary,
    }
    write_json(batch_dir / "quality.json", quality)
    return quality
