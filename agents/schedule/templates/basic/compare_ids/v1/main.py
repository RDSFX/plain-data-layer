def compare_ids(baseline_ids: list[str], candidate_ids: list[str]) -> dict:
    b_set, c_set = set(baseline_ids), set(candidate_ids)
    missing = sorted(b_set - c_set)
    extra = sorted(c_set - b_set)
    return {"eligible": not missing and not extra, "missing_detail": missing, "extra": extra}
