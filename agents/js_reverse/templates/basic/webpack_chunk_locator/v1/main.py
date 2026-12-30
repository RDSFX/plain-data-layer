"""Static locator for Webpack/Vite bundler fingerprints and crypto/signing snippets in JS bundles."""
from __future__ import annotations

import re
from typing import Any

DEFAULT_KEYWORDS = [
    "CryptoJS",
    "AES.decrypt",
    "AES.encrypt",
    "subtle.decrypt",
    "HmacSHA256",
    "sm4",
    "JSEncrypt",
    "X-Signature",
    "decryptData",
    "decryptResponse",
]


def detect_bundler(js_source: str) -> str:
    src = js_source or ""
    if re.search(r"webpackChunk[A-Za-z0-9_$]*|__webpack_require__", src):
        return "webpack5"
    if "webpackJsonp" in src:
        return "webpack4"
    if re.search(r"import\.meta\.(?:env|url)|__vitePreload", src):
        return "vite_esm"
    return "unknown"


def locate_crypto_snippets(
    js_source: str,
    *,
    keywords: list[str] | None = None,
    radius: int = 180,
    max_hits: int = 10,
) -> dict[str, Any]:
    src = js_source or ""
    kws = keywords or DEFAULT_KEYWORDS
    bundler = detect_bundler(src)
    hits: list[dict[str, Any]] = []

    for kw in kws:
        for m in re.finditer(re.escape(kw), src, flags=re.IGNORECASE):
            if len(hits) >= max_hits:
                break
            start = max(0, m.start() - radius)
            end = min(len(src), m.end() + radius)
            # Best-effort Webpack module id lookup immediately preceding the match
            mod_search = src[max(0, m.start() - 600) : m.start()]
            mod_matches = re.findall(r'(?:^|[,{])\s*(["\']?[A-Za-z0-9_./-]{2,24}["\']?)\s*:\s*(?:function|\()', mod_search)
            hits.append(
                {
                    "keyword": kw,
                    "offset": m.start(),
                    "module_hint": mod_matches[-1].strip('"\' ') if mod_matches else None,
                    "snippet": src[start:end],
                }
            )
            break  # One representative hit per keyword to keep evidence compact

    return {
        "bundler": bundler,
        "source_length": len(src),
        "hit_count": len(hits),
        "hits": hits,
    }
