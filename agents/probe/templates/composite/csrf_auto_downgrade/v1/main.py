"""Composite template: generate ordered L1 CSRF handshake candidates from CDP hints."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit


def build_csrf_candidates(
    entry_url: str,
    csrf_hints: dict[str, Any] | None = None,
    list_req_headers: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Produce ordered L1 CSRF handshake strategies for automated HTTP downgrade verification."""
    hints = csrf_hints or {}
    hdrs = {k.lower(): k for k in (list_req_headers or {}).keys()}
    candidates: list[dict[str, Any]] = []

    # 1. Observed token-issuing XHR endpoints (e.g., Feishu /api/v1/csrf/token, Bilibili /api/auth/v1/csrf/token)
    for ev in hints.get("endpoints") or []:
        if not isinstance(ev, dict) or not ev.get("endpoint"):
            continue
        hdr_name = ev.get("header_name") or hdrs.get("x-csrf-token") or hdrs.get("x-csrf") or "x-csrf-token"
        candidates.append(
            {
                "endpoint": ev["endpoint"],
                "method": str(ev.get("method") or "GET").upper(),
                "headers": ev.get("headers") or {},
                "token_path": ev.get("token_path") or "data",
                "header_name": hdr_name,
            }
        )

    # 2. Entry-page cookie -> query_param or header (e.g., Alibaba XSRF-TOKEN -> _csrf)
    seen_cookies = set(hints.get("cookies") or [])
    cookie_order = [
        ("XSRF-TOKEN", "_csrf", None),
        ("XSRF-TOKEN", None, "X-XSRF-TOKEN"),
        ("csrfToken", None, "x-csrf-token"),
        ("csrftoken", None, "X-CSRFToken"),
        ("atsx-csrf-token", None, "x-csrf-token"),
    ]
    # Prioritize cookies actually observed in CDP session
    cookie_order.sort(key=lambda item: (0 if item[0] in seen_cookies else 1))
    u = urlsplit(entry_url)
    origin = f"{u.scheme}://{u.netloc}" if u.scheme and u.netloc else ""
    for cname, qparam, hname in cookie_order:
        cfg: dict[str, Any] = {
            "endpoint": entry_url,
            "method": "GET",
            "cookie_name": cname,
            "headers": {"Referer": entry_url, "Origin": origin} if origin else {},
        }
        if qparam:
            cfg["query_param"] = qparam
        if hname:
            cfg["header_name"] = hname
        candidates.append(cfg)
    return candidates
