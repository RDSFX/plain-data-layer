def diff_window(prev_ids: list[str], cur_ids: list[str]) -> dict:
    p_set, c_set = set(prev_ids), set(cur_ids)
    return {
        "entered": [i for i in cur_ids if i not in p_set],
        "slid_out": [i for i in prev_ids if i not in c_set],
        "confirmed_deleted": [],
    }
