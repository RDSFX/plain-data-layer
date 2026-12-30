def compare_keys(raw_ids: list[str], clean_ids: list[str]) -> dict:
    r_set, c_set = set(raw_ids), set(clean_ids)
    return {
        "missing": [i for i in raw_ids if i not in c_set],
        "extra": [i for i in clean_ids if i not in r_set],
        "required_denominator": len(r_set),
    }
