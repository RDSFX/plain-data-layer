from __future__ import annotations
from typing import Any
from plain_data_layer.runner.utils import read_dotted_path


def read_cursor(data: dict[str, Any], has_next_path: str = "has_next", next_path: str = "next") -> dict[str, Any]:
    found_hn, hn_val = read_dotted_path(data, has_next_path)
    _, cursor = read_dotted_path(data, next_path)
    has_next = bool(hn_val) if found_hn else (cursor is not None and str(cursor).strip() != "")
    missing_cursor = bool(has_next and (cursor is None or str(cursor).strip() == ""))
    return {
        "has_next": has_next,
        "cursor": str(cursor) if (cursor is not None and str(cursor).strip() != "") else None,
        "missing_cursor": missing_cursor,
    }
