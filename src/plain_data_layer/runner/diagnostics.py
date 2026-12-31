"""Pure-stdlib bounded signal classifier for untrusted HTTP error/anti-bot responses (A2)."""

from __future__ import annotations

import json
import re
from typing import Any

_STATUS_CATEGORY = {
    401: "authentication_required",
    403: "access_denied",
    404: "not_found",
    405: "method_not_allowed",
    408: "timeout",
    429: "rate_limited",
    502: "service_unavailable",
    503: "service_unavailable",
    504: "timeout",
}

# Ordered from most specific to generic (only emit canonical category literals)
_SIGNAL_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("human_verification", ("verify you are human", "human verification", "captcha", "人机验证", "安全验证", "验证码")),
    ("risk_control", ("risk control", "security check", "abnormal traffic", "触发风控", "风控拦截", "异常访问", "安全拦截", "waf")),
    ("rate_limited", ("too many requests", "rate limit", "too frequent", "请求过于频繁", "访问过于频繁", "请求限流", "请求超限")),
    ("invalid_signature", ("invalid signature", "signature mismatch", "签名无效", "签名错误", "验签失败")),
    ("authentication_required", ("authentication required", "login required", "session expired", "请先登录", "请登录", "登录已过期", "未登录")),
    ("ip_restricted", ("ip blocked", "ip denied", "ip restricted", "ip被封禁", "ip受限")),
    ("access_denied", ("access denied", "permission denied", "forbidden", "访问被拒绝", "访问被拦截", "无访问权限")),
    ("service_unavailable", ("service unavailable", "bad gateway", "系统繁忙", "服务不可用")),
]


# Strict interstitial/block titles checked for large full HTTP 200 webpages so navbar links like "请登录" do not false-trigger.
_INTERSTITIAL_TITLE_SIGNALS: list[tuple[str, tuple[str, ...]]] = [
    ("human_verification", ("just a moment", "verify you are human", "attention required", "captcha", "人机验证", "安全验证")),
    ("access_denied", ("access denied", "403 forbidden", "访问被拒绝")),
    ("authentication_required", ("sign in", "log in", "login", "请登录", "请先登录", "用户登录")),
]


def classify_http_response(http_status: int | None, body: str = "", content_type: str = "") -> dict[str, Any]:
    """Classify an HTTP response into structured error category and matched literal signal."""
    raw_stripped = (body or "").strip()
    raw_len = len(raw_stripped)
    snippet = (body or "")[:16384]
    low = snippet.lower()
    ct_low = (content_type or "").split(";", 1)[0].strip().lower()
    is_json_like = snippet.lstrip().startswith(("{", "[")) or "json" in ct_low
    is_full_webpage = (
        http_status == 200
        and not is_json_like
        and raw_len >= 1500
        and ("html" in ct_low or "<html" in low or "<!doctype" in low or ct_low in ("", "text/plain"))
    )

    matched_category: str | None = None
    matched_literal: str | None = None
    if is_full_webpage:
        title_m = re.search(r"<title[^>]*>(.*?)</title>", snippet, flags=re.I | re.S)
        if title_m:
            title_low = re.sub(r"\s+", " ", title_m.group(1)).strip().lower()
            for category, phrases in _INTERSTITIAL_TITLE_SIGNALS:
                for phrase in phrases:
                    if phrase in title_low:
                        matched_category = category
                        matched_literal = phrase
                        break
                if matched_category:
                    break
    else:
        for category, phrases in _SIGNAL_PATTERNS:
            for phrase in phrases:
                if phrase in low:
                    matched_category = category
                    matched_literal = phrase
                    break
            if matched_category:
                break

    # Extract optional JSON error code/message safely (bounded length)
    biz_code = None
    if snippet.lstrip().startswith("{"):
        try:
            obj = json.loads(snippet)
            if isinstance(obj, dict):
                for k in ("code", "errcode", "errno", "status", "Code"):
                    if k in obj and isinstance(obj[k], (int, str)):
                        biz_code = obj[k]
                        break
        except ValueError:
            pass

    if http_status == 200 and matched_category is None:
        return {"category": "ok", "signal": None, "stop_retry": False, "biz_code": biz_code}

    cat = matched_category or _STATUS_CATEGORY.get(http_status or 0, "request_error")
    # Never retry human verification / authentication / hard access block blindly
    stop_retry = cat in ("human_verification", "authentication_required", "risk_control", "ip_restricted", "invalid_signature")
    return {
        "category": cat,
        "signal": matched_literal,
        "stop_retry": stop_retry,
        "biz_code": biz_code,
        "http_status": http_status,
        "content_type": (content_type or "").split(";", 1)[0].strip().lower(),
    }
