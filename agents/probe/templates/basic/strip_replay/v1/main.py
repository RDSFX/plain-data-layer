from __future__ import annotations
import json
import urllib.error
import urllib.request
from typing import Any


def sample_in_list(data: Any, sample: str) -> bool:
    if isinstance(data, dict):
        return any(sample_in_list(v, sample) for v in data.values())
    if isinstance(data, list):
        return any(isinstance(it, dict) and sample in json.dumps(it, ensure_ascii=False) for it in data)
    return False


def _send(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float = 15.0) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return getattr(resp, "status", 200), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace") if exc.fp else ""


def strip_replay(
    *,
    method: str,
    url: str,
    sample_text: str,
    captured_headers: dict[str, str] | None = None,
    cookies: str = "",
    post_data: str | None = None,
) -> dict[str, Any]:
    body = post_data.encode("utf-8") if post_data is not None else None
    base_hdrs = {"Content-Type": "application/json"} if body is not None else {}
    non_cookie_hdrs = {k: v for k, v in (captured_headers or {}).items() if k.lower() != "cookie"}
    with_cookie_hdrs = dict(non_cookie_hdrs)
    if cookies:
        with_cookie_hdrs["Cookie"] = cookies

    tiers = [
        ("L0_bare_http", base_hdrs),
        ("L0_with_headers", {**base_hdrs, **non_cookie_hdrs}),
        ("L1_with_cookies", {**base_hdrs, **with_cookie_hdrs}),
    ]
    results = []
    chosen = None
    for name, hdrs in tiers:
        status, text = _send(method, url, hdrs, body)
        matched = False
        if status == 200 and sample_text:
            try:
                matched = sample_in_list(json.loads(text), sample_text)
            except ValueError:
                matched = sample_text in text
        results.append({"tier": name, "status": status, "list_sample_matched": matched})
        if matched and chosen is None:
            chosen = name
            break
    return {"recommended_tier": chosen or "L2_or_higher", "tiers": results}
