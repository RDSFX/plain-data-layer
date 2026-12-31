"""Parameter builder/validator for offset_skip_take_api (v1)."""
from __future__ import annotations
from typing import Any

def build_site_config(
    *,
    base_url: str,
    page_endpoint: str,
    offset_param: str = "skip",
    limit_param: str = "take",
    offset_step: int = 20,
    start_offset: int = 0,
    pages: list[int] | None = None,
    items_path: str = "data",
    total_path: str = "total",
    item_id_field: str = "id",
    detail_endpoint: str | None = None,
) -> dict[str, Any]:
    if not base_url or not page_endpoint:
        raise ValueError("base_url and page_endpoint are required")
    cfg: dict[str, Any] = {
        "base_url": base_url.rstrip("/"),
        "http_method": "GET",
        "first_page_format": "json",
        "page_endpoint": page_endpoint,
        "items_path": items_path,
        "total_path": total_path,
        "item_id_field": item_id_field,
        "details_required": bool(detail_endpoint),
        "pagination": {
            "mode": "offset_query",
            "offset_param": offset_param,
            "limit_param": limit_param,
            "offset_step": int(offset_step),
            "start_offset": int(start_offset),
            "pages": list(pages or [1, 2]),
        },
    }
    if detail_endpoint:
        cfg["detail_endpoint"] = detail_endpoint
    return cfg
