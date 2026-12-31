"""Shared request context and helper utilities for platform REST route handlers."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable

RouteHandler = Callable[["RequestContext"], None]


@dataclass
class RequestContext:
    handler: Any
    service: Any
    orchestrator: Any
    default_mock_base_url: str | None
    path: str
    qs: dict[str, list[str]]
    body: dict[str, Any] = field(default_factory=dict)
    params: dict[str, str] = field(default_factory=dict)

    def send_json(self, code: int, payload: Any) -> None:
        self.handler._send_json(code, payload)

    def send_bytes(self, code: int, data: bytes, content_type: str, download_name: str | None = None) -> None:
        self.handler._send_bytes(code, data, content_type, download_name=download_name)


def _qs_first(qs: dict[str, list[str]], key: str, default: str | None = None) -> str | None:
    vals = qs.get(key)
    if not vals:
        return default
    return vals[0]


def _is_demo_url(url: str | None) -> bool:
    return bool(url) and "example.org" in url.lower()


def _demo_base_override(
    default_mock_base_url: str | None,
    *,
    explicit: Any = None,
    url: str | None = None,
    source_id: str | None = None,
) -> str | None:
    if explicit:
        return str(explicit)
    if not default_mock_base_url:
        return None
    if _is_demo_url(url) or source_id in ("demo_jobs", "demo_news"):
        return default_mock_base_url
    return None


def _start_bg(target: Callable[[], None], name: str) -> None:
    threading.Thread(target=target, daemon=True, name=name).start()
