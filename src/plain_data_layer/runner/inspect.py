"""Pure-stdlib independent batch inspector: coverage, raw-vs-clean alignment, expected regression, baseline diff."""

from __future__ import annotations

import hashlib
import json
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
    if baseline_run.get("exit_code") not in (0, 2):
        return False
    if baseline_run.get("source_id") != target.get("source_id"):
        return False
    b_scope = baseline_run.get("scope_mode")
    t_scope = target.get("scope", {}).get("mode")
    if b_scope and t_scope and b_scope != t_scope:
        return False
    return True


def _compute_task_and_raw_metrics(
    tasks: list[dict[str, Any]],
    attempts: list[dict[str, Any]],
    raw_records: list[dict[str, Any]],
    collect_summary: dict[str, Any],
) -> dict[str, Any]:
    logical_tasks = len(tasks)
    attempts_count = len(attempts)
    successes = sum(1 for a in attempts if a.get("status") == "ok")
    failed_tasks = [t["task_id"] for t in tasks if t.get("status") != "completed"]
    recovered_timeouts = collect_summary.get("recovered_timeouts")
    if recovered_timeouts is None:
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
    return {
        "logical_tasks": logical_tasks,
        "attempts_count": attempts_count,
        "successes": successes,
        "failed_tasks": failed_tasks,
        "recovered_timeouts": recovered_timeouts,
        "invalid_responses": invalid_responses,
        "raw_list_rows": raw_list_rows,
        "raw_unique_ids_ordered": raw_unique_ids_ordered,
        "raw_unique_set": raw_unique_set,
        "missing_key_raw": missing_key_raw,
        "duplicate_list_rows": duplicate_list_rows,
    }


def _compute_field_completeness(
    raw_unique_ids_ordered: list[str],
    clean_by_bid: dict[str, dict[str, Any]],
    target_fields: dict[str, str],
    max_missing: dict[str, float],
    missing_from_clean: list[str],
    extra_in_clean: list[str],
    missing_key_raw: int,
) -> dict[str, Any]:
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
                missing_count += 1
                cln_miss_count += 1
                clean_missing.append(f"{bid}.{field_name}")
                continue
            if _is_missing(row.get(field_name)):
                missing_count += 1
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

        rate = None if applicable_denominator == 0 else missing_count / applicable_denominator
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

    return {
        "applicable_denominator": applicable_denominator,
        "source_missing": source_missing,
        "clean_missing": clean_missing,
        "unverified_missing": unverified_missing,
        "field_stats": field_stats,
        "quality_reasons": quality_reasons,
    }


def _evaluate_coverage_and_expected(
    package_dir: Path,
    target: dict[str, Any],
    collect_summary: dict[str, Any],
    tasks: list[dict[str, Any]],
    raw_unique_ids_ordered: list[str],
    clean_by_bid: dict[str, dict[str, Any]],
    primary_id_field: str,
    target_fields: dict[str, str],
    failed_tasks: list[str],
    quality_reasons: list[str],
    *,
    check_expected: bool,
) -> dict[str, Any]:
    scope = target.get("scope", {})
    scope_mode = scope.get("mode", "snapshot")
    coverage_cfg = target.get("coverage", {})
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
        elif completed:
            coverage_passed = False
            quality_reasons.append("Declared total missing for snapshot coverage check")
    elif scope_mode == "snapshot" and coverage_basis == "pages_exhausted":
        if completed and len(raw_unique_ids_ordered) == 0:
            coverage_passed = False
            quality_reasons.append("No records collected across exhausted pages")
    elif scope_mode == "window":
        req_pages = int(coverage_cfg.get("required", scope.get("pages", 1)))
        if completed_pages < req_pages:
            completed = False
            if exec_error is None:
                exec_error = {
                    "category": "pagination_error",
                    "message": f"Window requires {req_pages} pages, completed only {completed_pages}",
                }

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

    return {
        "completed": completed,
        "exec_error": exec_error,
        "declared_total": declared_total,
        "completed_pages": completed_pages,
        "gap": gap,
        "global_coverage": global_coverage,
        "coverage_passed": coverage_passed,
        "expected_check": expected_check,
    }


def _compare_with_baseline(
    baseline_dir: Path | None,
    target: dict[str, Any],
    source_id: str,
    scope_mode: str,
    primary_id_field: str,
    target_fields: dict[str, str],
    clean_ids_ordered: list[str],
    clean_by_bid: dict[str, dict[str, Any]],
    exit_code: int,
) -> tuple[str | None, dict[str, Any] | None, list[dict[str, Any]]]:
    baseline_id = None
    changes_summary: dict[str, Any] | None = None
    change_rows: list[dict[str, Any]] = []
    if baseline_dir is None or not (baseline_dir / "run.json").exists():
        return baseline_id, changes_summary, change_rows

    base_run = read_json(baseline_dir / "run.json")
    if not _is_comparable_baseline(base_run, target):
        return baseline_id, changes_summary, change_rows

    baseline_id = base_run.get("batch_label") or base_run.get("run_id")
    if exit_code == 3:
        return baseline_id, changes_summary, change_rows

    base_clean = read_jsonl(baseline_dir / "clean.jsonl")
    base_by_bid = {str(r.get(primary_id_field)): r for r in base_clean if r.get(primary_id_field)}
    cur_ids = clean_ids_ordered
    base_ids = [str(r.get(primary_id_field)) for r in base_clean if r.get(primary_id_field)]

    if scope_mode == "window":
        entered = [bid for bid in cur_ids if bid not in base_by_bid]
        slid_out = [bid for bid in base_ids if bid not in clean_by_bid]
        changes_summary = {"entered": entered, "slid_out": slid_out, "confirmed_deleted": []}
        for bid in entered:
            change_rows.append({"type": "entered", "record_id": f"{source_id}:{bid}", "id": bid, "new_refs": clean_by_bid[bid].get("raw_refs", [])})
        for bid in slid_out:
            change_rows.append({"type": "slid_out", "record_id": f"{source_id}:{bid}", "id": bid, "old_refs": base_by_bid[bid].get("raw_refs", [])})
    else:
        added = [bid for bid in cur_ids if bid not in base_by_bid]
        removed = [bid for bid in base_ids if bid not in clean_by_bid] if exit_code == 0 else []
        changed = []
        for bid in cur_ids:
            if bid in base_by_bid:
                diffs = {f: {"old": base_by_bid[bid].get(f), "new": clean_by_bid[bid].get(f)} for f in target_fields if base_by_bid[bid].get(f) != clean_by_bid[bid].get(f)}
                if diffs:
                    changed.append(bid)
                    change_rows.append({"type": "changed", "record_id": f"{source_id}:{bid}", "id": bid, "fields": diffs, "old_refs": base_by_bid[bid].get("raw_refs", []), "new_refs": clean_by_bid[bid].get("raw_refs", [])})
        for bid in added:
            change_rows.append({"type": "added", "record_id": f"{source_id}:{bid}", "id": bid, "new_refs": clean_by_bid[bid].get("raw_refs", [])})
        for bid in removed:
            change_rows.append({"type": "removed", "record_id": f"{source_id}:{bid}", "id": bid, "old_refs": base_by_bid[bid].get("raw_refs", [])})
        changes_summary = {"added": added, "changed": changed, "removed": removed}
    return baseline_id, changes_summary, change_rows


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
    scope_mode = target.get("scope", {}).get("mode", "snapshot")
    key_fields = target.get("key", ["source_id", "id"])
    non_source_key = [k for k in key_fields if k != "source_id"]
    primary_id_field = non_source_key[0] if non_source_key else "id"

    m = _compute_task_and_raw_metrics(tasks, attempts, raw_records, collect_summary)
    raw_ids = m["raw_unique_ids_ordered"]
    clean_by_bid: dict[str, dict[str, Any]] = {}
    clean_ids_ordered: list[str] = []
    for row in clean_rows:
        bid = str(row.get(primary_id_field) or "")
        if bid:
            clean_by_bid[bid] = row
            clean_ids_ordered.append(bid)
    missing_from_clean = [bid for bid in raw_ids if bid not in clean_by_bid]
    extra_in_clean = [bid for bid in clean_ids_ordered if bid not in m["raw_unique_set"]]

    comp = _compute_field_completeness(raw_ids, clean_by_bid, target_fields, max_missing, missing_from_clean, extra_in_clean, m["missing_key_raw"])
    quality_reasons = comp["quality_reasons"]
    cov = _evaluate_coverage_and_expected(
        package_dir, target, collect_summary, tasks, raw_ids, clean_by_bid,
        primary_id_field, target_fields, m["failed_tasks"], quality_reasons, check_expected=check_expected,
    )

    if not cov["completed"]:
        exit_code, quality_status, gate_decision = 3, "fail", "block"
        reasons = [cov["exec_error"]["message"]] if cov["exec_error"] else [f"Unfinished tasks: {m['failed_tasks']}"]
    elif quality_reasons or not cov["coverage_passed"]:
        exit_code = 2
        quality_status, gate_decision = ("fail", "block") if len(raw_ids) == 0 else ("warn", "allow_with_warning")
        reasons = quality_reasons
    else:
        exit_code, quality_status, gate_decision, reasons = 0, "ok", "allow", []

    baseline_id, changes_summary, change_rows = _compare_with_baseline(
        baseline_dir, target, source_id, scope_mode, primary_id_field, target_fields, clean_ids_ordered, clean_by_bid, exit_code
    )
    write_jsonl(batch_dir / "changes.jsonl", change_rows)

    edges = collect_summary.get("edges")
    if edges is None:
        edges = [[p, t["task_id"]] for t in tasks for p in t.get("parents", [])]

    quality = {
        "source_id": source_id, "scope_mode": scope_mode, "exit_code": exit_code,
        "quality_status": quality_status, "gate_decision": gate_decision, "reasons": reasons,
        "execution_error": cov["exec_error"], "logical_tasks": m["logical_tasks"], "attempts": m["attempts_count"],
        "successes": m["successes"], "failed_tasks": m["failed_tasks"], "recovered_timeouts": m["recovered_timeouts"],
        "invalid_responses": m["invalid_responses"], "edges": edges, "raw_list_rows": m["raw_list_rows"],
        "duplicate_list_rows": m["duplicate_list_rows"], "unique_records": len(raw_ids), "clean_records": len(clean_rows),
        "ids": clean_ids_ordered if scope_mode == "window" else raw_ids, "declared_total": cov["declared_total"],
        "gap": cov["gap"], "completed_pages": cov["completed_pages"], "global_coverage": cov["global_coverage"],
        "required_denominator": comp["applicable_denominator"], "missing": missing_from_clean, "extra": extra_in_clean,
        "source_missing": comp["source_missing"], "clean_missing": comp["clean_missing"],
        "unverified_missing": comp["unverified_missing"], "field_stats": comp["field_stats"],
        "keyword_hits": clean_summary.get("keyword_hits", []), "expected_check": cov["expected_check"],
        "baseline": baseline_id, "changes": changes_summary,
    }
    write_json(batch_dir / "quality.json", quality)
    write_json(
        batch_dir / "anomalies.json",
        build_anomaly_bundle(
            source_id=source_id, run_id=batch_dir.name, primary_id_field=primary_id_field,
            quality=quality, tasks=tasks, attempts=attempts, raw_records=raw_records, clean_rows=clean_rows,
        ),
    )
    return quality


def _compute_anomaly_signature(quality: dict[str, Any]) -> str:
    failed_fields = sorted(
        f for f, st in (quality.get("field_stats") or {}).items() if not st.get("passed", True)
    )
    exec_cat = (quality.get("execution_error") or {}).get("category") or ""
    sig_payload = {
        "source_id": quality.get("source_id", ""),
        "exit_code": int(quality.get("exit_code", 0)),
        "failed_fields": failed_fields,
        "exec_category": exec_cat,
        "missing_ids": sorted(quality.get("missing") or [])[:20],
        "extra_ids": sorted(quality.get("extra") or [])[:20],
        "reasons": sorted(str(r) for r in (quality.get("reasons") or [])),
    }
    digest = hashlib.sha256(json.dumps(sig_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    return digest[:16]


def build_anomaly_bundle(
    *,
    source_id: str,
    run_id: str,
    primary_id_field: str,
    quality: dict[str, Any],
    tasks: list[dict[str, Any]],
    attempts: list[dict[str, Any]],
    raw_records: list[dict[str, Any]],
    clean_rows: list[dict[str, Any]],
    max_anomaly_samples: int = 6,
    max_normal_samples: int = 2,
) -> dict[str, Any]:
    """Build compact structured anomaly evidence bundle (anomalies.json) for repair triage."""
    exit_code = int(quality.get("exit_code", 0))
    sig = _compute_anomaly_signature(quality)

    raw_list_by_bid: dict[str, dict[str, Any]] = {}
    raw_detail_by_bid: dict[str, dict[str, Any]] = {}
    for r in raw_records:
        bid = str(r.get("business_id") or "")
        if not bid:
            continue
        if r.get("kind") == "list" and bid not in raw_list_by_bid:
            raw_list_by_bid[bid] = r
        elif r.get("kind") == "detail" and bid not in raw_detail_by_bid:
            raw_detail_by_bid[bid] = r

    clean_by_bid = {str(r.get(primary_id_field) or ""): r for r in clean_rows if r.get(primary_id_field)}

    field_anomalies: list[dict[str, Any]] = []
    for fname, st in (quality.get("field_stats") or {}).items():
        if st.get("passed", True) and int(st.get("missing_count") or 0) == 0:
            continue
        if st.get("passed", True):
            continue
        anomalous_samples: list[dict[str, Any]] = []
        normal_samples: list[dict[str, Any]] = []
        for bid, lrec in raw_list_by_bid.items():
            crow = clean_by_bid.get(bid)
            drec = raw_detail_by_bid.get(bid)
            cval = crow.get(fname) if crow else None
            anom_detail = None
            if crow is not None:
                anom_detail = next((a for a in crow.get("anomalies", []) if a.get("field") == fname), None)
            if crow is None or _is_missing(cval):
                if len(anomalous_samples) < max_anomaly_samples:
                    anomalous_samples.append(
                        {
                            "business_id": bid,
                            "clean_value": cval,
                            "row_dropped": crow is None,
                            "anomaly_detail": anom_detail,
                            "raw_refs": crow.get("raw_refs", []) if crow else [lrec.get("ref", "")],
                            "raw_list_payload": lrec.get("payload"),
                            "raw_detail_payload": drec.get("payload") if drec else None,
                        }
                    )
            elif len(normal_samples) < max_normal_samples:
                normal_samples.append(
                    {
                        "business_id": bid,
                        "clean_value": cval,
                        "raw_list_payload": lrec.get("payload"),
                        "raw_detail_payload": drec.get("payload") if drec else None,
                    }
                )
        field_anomalies.append(
            {
                "field": fname,
                "stats": st,
                "anomalous_samples": anomalous_samples,
                "normal_samples": normal_samples,
            }
        )

    attempts_by_task: dict[str, list[dict[str, Any]]] = {}
    for a in attempts:
        attempts_by_task.setdefault(str(a.get("task_id") or ""), []).append(a)

    failed_task_samples: list[dict[str, Any]] = []
    for t in tasks:
        if t.get("status") != "completed":
            tid = str(t.get("task_id") or "")
            failed_task_samples.append(
                {
                    "task_id": tid,
                    "task_type": t.get("task_type"),
                    "status": t.get("status"),
                    "page_index": t.get("page_index"),
                    "attempts": [
                        {
                            "attempt_id": a.get("attempt_id"),
                            "status": a.get("status"),
                            "http_status": a.get("http_status"),
                            "error": a.get("error"),
                            "diagnostic": a.get("diagnostic"),
                        }
                        for a in attempts_by_task.get(tid, [])
                    ],
                }
            )

    return {
        "source_id": source_id,
        "run_id": run_id,
        "exit_code": exit_code,
        "gate_decision": quality.get("gate_decision"),
        "anomaly_signature": sig,
        "needs_review": exit_code != 0,
        "reasons": list(quality.get("reasons") or []),
        "execution_error": quality.get("execution_error"),
        "source_missing": list(quality.get("source_missing") or []),
        "clean_missing": list(quality.get("clean_missing") or []),
        "unverified_missing": list(quality.get("unverified_missing") or []),
        "missing_ids": list(quality.get("missing") or []),
        "extra_ids": list(quality.get("extra") or []),
        "field_anomalies": field_anomalies,
        "failed_task_samples": failed_task_samples[:10],
    }
