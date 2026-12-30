from __future__ import annotations
import http.cookiejar
import json
import urllib.request
from typing import Any
from plain_data_layer.runner.utils import read_dotted_path


def create_csrf_session(
    csrf_url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    token_path: str = "data.token",
    timeout_sec: float = 15.0,
) -> dict[str, Any]:
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    hdrs = {"Accept": "application/json", "Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(
        csrf_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=hdrs,
        method="POST",
    )
    with opener.open(req, timeout=timeout_sec) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    found, token = read_dotted_path(data, token_path)
    if not found or not token:
        raise ValueError(f"CSRF token not found at '{token_path}'")
    return {"opener": opener, "token": str(token), "cookie_count": len(jar)}
