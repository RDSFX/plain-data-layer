"""Parameter builder/validator for ssr_html_list (v1)."""
from __future__ import annotations
from typing import Any

def build_site_config(
    *,
    base_url: str,
    page_endpoint: str,
    first_page_format: str = "embedded_json",
    selector: str = "script#__NEXT_DATA__",
    page_param: str = "page",
    items_path: str = "items",
    item_id_field: str = "id",
    pages: list[int] | None = None,
) -> dict[str, Any]:
    if first_page_format not in ("embedded_json", "html_table"):
        raise ValueError("first_page_format must be embedded_json or html_table")
    return {
        "base_url": base_url.rstrip("/"),
        "http_method": "GET",
        "first_page_format": first_page_format,
        "selector": selector,
        "page_endpoint": page_endpoint,
        "page_param": page_param,
        "items_path": items_path,
        "item_id_field": item_id_field,
        "details_required": False,
        "request_delay_min_ms": 1500,
        "request_delay_max_ms": 3000,
        "pagination": {"mode": "page", "pages": list(pages or [1, 2])},
    }
