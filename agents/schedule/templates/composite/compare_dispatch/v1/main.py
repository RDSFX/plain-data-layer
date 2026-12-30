def select_dispatch(trials: list[dict]) -> dict:
    """Select best dispatch from trial results (baseline is details_parallelism==1)."""
    baseline = next((t for t in trials if t.get("details_parallelism") == 1), None)
    if not baseline or baseline.get("exit_code", 0) != 0:
        return {"selected": None, "reason": "Serial baseline failed or missing", "evaluations": []}

    base_ids = set(baseline["complete_ids"])
    evaluations = []
    eligible_candidates = []
    for t in trials:
        cand_ids = set(t.get("complete_ids", []))
        missing = sorted(base_ids - cand_ids)
        extra = sorted(cand_ids - base_ids)
        ok = (t.get("exit_code", 0) == 0) and not missing and not extra and not t.get("missing_detail")
        ev = {
            "details_parallelism": t["details_parallelism"],
            "seconds": t.get("seconds", t.get("duration_ms", 0) / 1000.0),
            "eligible": ok,
            "missing_detail": sorted(set(missing) | set(t.get("missing_detail", []))),
            "extra": extra,
        }
        evaluations.append(ev)
        if ok:
            eligible_candidates.append(ev)

    if not eligible_candidates:
        return {"selected": None, "reason": "No eligible candidate", "evaluations": evaluations}

    # Among strictly complete candidates, choose lowest latency (prefer parallelism > 1 if faster)
    eligible_candidates.sort(key=lambda x: (x["seconds"], x["details_parallelism"]))
    best = eligible_candidates[0]
    return {
        "selected": {
            "list_mode": "serial",
            "details_parallelism": best["details_parallelism"],
            "local_fallback": 1,
            "detail_timeout_retries": 1,
        },
        "evaluations": evaluations,
    }
