def next_cursor_task(cur_page: int, has_next: bool, cursor: str | None, visited: set[str]):
    if not has_next:
        return {"next_task": None, "error": None}
    if not cursor:
        return {"next_task": None, "error": "missing_cursor"}
    if cursor in visited:
        return {"next_task": None, "error": "duplicate_cursor"}
    visited.add(cursor)
    return {"next_task": {"task_id": f"L{cur_page + 1}", "input": {"cursor": cursor}}, "error": None}
