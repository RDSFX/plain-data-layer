"""Parameter builder/validator for static_header_json_api (v1)."""
from __future__ import annotations
from typing import Any

def build_site_config(
    *,
    base_url: str,
    page_endpoint: str,
    items_path: str = "data",
    item_id_field: str = "id",
    total_path: str = "total",
    http_method: str = "GET",
    request_headers: dict[str, str] | None = None,
    pagination: dict[str, Any] | None = None,
    details_required: bool = False,
) -> dict[str, Any]:
    if not base_url or not page_endpoint:
        raise ValueError("base_url and page_endpoint are required")
    return {
        "base_url": base_url.rstrip("/"),
        "http_method": http_method.upper(),
        "first_page_format": "json",
        "page_endpoint": page_endpoint,
        "request_headers": dict(request_headers or {"Accept": "application/json"}),
        "items_path": items_path,
        "total_path": total_path,
        "item_id_field": item_id_field,
        "details_required": bool(details_required),
        "pagination": dict(pagination or {"mode": "page", "pages": [1, 2]}),
    }
