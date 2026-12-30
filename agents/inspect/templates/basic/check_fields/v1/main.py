def check_field_rate(missing_count: int, raw_denominator: int, max_missing: float) -> dict:
    if raw_denominator == 0:
        return {"rate": None, "passed": True, "status": "not_applicable"}
    rate = missing_count / raw_denominator
    return {"rate": round(rate, 6), "passed": rate <= max_missing, "status": "ok" if rate <= max_missing else "exceeded"}
