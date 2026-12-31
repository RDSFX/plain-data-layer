"""Mapping rule builder for fallback_title_derive (v1)."""
from __future__ import annotations
from typing import Any

def build_title_rule(
    primary_path: str = "data.title",
    fallback_paths: list[str] | None = None,
    derive_title_from: str = "data.content",
    max_len: int = 40,
) -> dict[str, Any]:
    return {
        "source": "list",
        "path": primary_path,
        "fallback_paths": list(fallback_paths if fallback_paths is not None else ["data.vip_title", "data.name", "title"]),
        "derive_title_from": derive_title_from,
        "max_len": int(max_len),
    }
