"""Parameter builder/validator for item_cursor_stream (v1)."""
from __future__ import annotations
from typing import Any

def build_site_config(
    *,
    base_url: str,
    page_endpoint: str,
    cursor_param: str = "max_time",
    cursor_source_field: str = "time",
    cursor_selector: str = "min",
    direction: str = "older",
    items_path: str = "data",
    item_id_field: str = "id",
    request_headers: dict[str, str] | None = None,
    max_pages: int = 5,
    delay_min_ms: int = 900,
    delay_max_ms: int = 1800,
) -> dict[str, Any]:
    if not base_url or not page_endpoint or not cursor_param or not cursor_source_field:
        raise ValueError("base_url, page_endpoint, cursor_param, cursor_source_field are required")
    return {
        "base_url": base_url.rstrip("/"),
        "http_method": "GET",
        "first_page_format": "json",
        "page_endpoint": page_endpoint,
        "request_headers": dict(request_headers or {"Accept": "application/json"}),
        "items_path": items_path,
        "item_id_field": item_id_field,
        "details_required": False,
        "request_delay_min_ms": int(delay_min_ms),
        "request_delay_max_ms": int(delay_max_ms),
        "pagination": {
            "mode": "item_cursor",
            "cursor_param": cursor_param,
            "cursor_source_field": cursor_source_field,
            "cursor_selector": cursor_selector,
            "direction": direction,
            "max_pages": int(max_pages),
        },
    }
