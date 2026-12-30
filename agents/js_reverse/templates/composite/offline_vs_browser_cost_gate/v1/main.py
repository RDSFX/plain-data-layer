"""Deterministic cost & reliability decision gate: L0 offline decrypt vs L2 headless vs L3 headed."""
from __future__ import annotations

from typing import Any


def decide_decryption_strategy(
    *,
    offline_roundtrip_verified: bool,
    l2_headless_ok: bool,
    l3_headed_ok: bool,
    js_inject_decrypt_ok: bool,
    estimated_reverse_cost: str = "medium",
) -> dict[str, Any]:
    if offline_roundtrip_verified:
        return {
            "selected_level": "L0_offline_decrypt",
            "required_capabilities": ["http"],
            "reason": "离线解密已通过实测密文对照验证，可直接降级为 L0 纯 HTTP + 离线解密，无需浏览器。",
        }
    if l2_headless_ok and js_inject_decrypt_ok:
        return {
            "selected_level": "L2_headless_chrome_js_inject",
            "required_capabilities": ["http", "headless_browser"],
            "reason": f"离线解密未验证通过（逆向成本={estimated_reverse_cost}），无头 Google Chrome + JS 注入实测稳定，选定 L2 无头方案。",
        }
    if l3_headed_ok and js_inject_decrypt_ok:
        return {
            "selected_level": "L3_headed_chrome_js_inject",
            "required_capabilities": ["http", "headed_cdp"],
            "reason": f"离线解密未验证且无头模式受阻（逆向成本={estimated_reverse_cost}），保留已验证的 L3 有头 Google Chrome + JS 注入方案。",
        }
    return {
        "selected_level": "blocked_needs_manual_or_local_cdp",
        "required_capabilities": ["http", "headed_cdp", "local_incognito_cdp"],
        "reason": "离线解密、无头与云端有头均未验证通过，需接入用户本地无痕 Chrome 或人工审计。",
    }
