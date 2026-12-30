from __future__ import annotations
import urllib.error
import urllib.request
from typing import Any


def http_get(url: str, headers: dict[str, str] | None = None, timeout_sec: float = 10.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return {
                "status": getattr(resp, "status", 200),
                "content_type": resp.headers.get("Content-Type", ""),
                "text": resp.read().decode("utf-8", errors="replace"),
            }
    except urllib.error.HTTPError as exc:
        return {
            "status": exc.code,
            "content_type": exc.headers.get("Content-Type", "") if exc.headers else "",
            "text": exc.read().decode("utf-8", errors="replace") if exc.fp else "",
        }
