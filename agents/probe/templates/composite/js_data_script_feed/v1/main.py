"""Parameter builder/validator for js_data_script_feed (v1)."""
from __future__ import annotations
from typing import Any

def build_site_config(
    *,
    base_url: str,
    page_endpoint: str,
    items_path: str = "items",
    item_id_field: str = "id",
    request_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    if not base_url or not page_endpoint:
        raise ValueError("base_url and page_endpoint are required")
    return {
        "base_url": base_url.rstrip("/"),
        "http_method": "GET",
        "first_page_format": "json",
        "page_endpoint": page_endpoint,
        "request_headers": dict(request_headers or {"Accept": "*/*"}),
        "items_path": items_path,
        "item_id_field": item_id_field,
        "details_required": False,
        "pagination": {"mode": "page", "pages": [1]},
    }
