"""Extract candidate static crypto keys, IVs, and RSA PEM public keys from JS source snippets."""
from __future__ import annotations

import re
from typing import Any


def _classify_key_bytes(nbytes: int) -> str:
    if nbytes == 16:
        return "128-bit (AES-128 / SM4 / IV)"
    if nbytes == 24:
        return "192-bit (AES-192)"
    if nbytes == 32:
        return "256-bit (AES-256)"
    return f"{nbytes * 8}-bit"


def extract_key_iv_candidates(js_snippet: str) -> dict[str, Any]:
    src = js_snippet or ""
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, encoding: str, val: str, nbytes: int) -> None:
        k = (kind, val)
        if k in seen:
            return
        seen.add(k)
        candidates.append(
            {
                "kind": kind,
                "encoding": encoding,
                "value": val,
                "byte_length": nbytes,
                "bit_class": _classify_key_bytes(nbytes),
            }
        )

    for m in re.finditer(r'enc\.Utf8\.parse\(\s*["\']([^"\']{8,64})["\']\s*\)', src):
        v = m.group(1)
        add("utf8_parse", "utf8", v, len(v.encode("utf-8")))

    for m in re.finditer(r'enc\.Hex\.parse\(\s*["\']([0-9a-fA-F]{16,64})["\']\s*\)', src):
        v = m.group(1)
        if len(v) % 2 == 0:
            add("hex_parse", "hex", v, len(v) // 2)

    for m in re.finditer(r'\b(key|iv|secret|salt|aesKey|sm4Key)\b\s*[:=]\s*["\']([^"\']{8,64})["\']', src, flags=re.IGNORECASE):
        role = m.group(1).lower()
        v = m.group(2)
        if re.fullmatch(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{64}", v):
            add(role, "hex", v, len(v) // 2)
        else:
            add(role, "utf8", v, len(v.encode("utf-8")))

    pem_keys = re.findall(r"-----BEGIN PUBLIC KEY-----[\s\S]{40,1200}?-----END PUBLIC KEY-----", src)

    return {
        "candidate_count": len(candidates),
        "candidates": candidates,
        "rsa_public_keys": pem_keys[:3],
        "has_16b_aligned_secret": any(c["byte_length"] in (16, 24, 32) for c in candidates),
    }
