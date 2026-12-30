"""End-to-end static + hook audit pipeline for encrypted API response payloads."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any


def _load_basic(name: str):
    cands = [Path(__file__).resolve().parents[3] / "basic" / name / "v1" / "main.py"]
    for p in Path(__file__).resolve().parents:
        cands.append(p / "templates" / "basic" / name / "v1" / "main.py")
        cands.append(p / "agents" / "js_reverse" / "templates" / "basic" / name / "v1" / "main.py")
    tpl_root = next((c for c in cands if c.is_file()), cands[0])
    spec = importlib.util.spec_from_file_location(f"js_rev_{name}", tpl_root)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def audit_encrypted_response(cipher_text: str, js_bundle_source: str) -> dict[str, Any]:
    fp_mod = _load_basic("cipher_fingerprint")
    wp_mod = _load_basic("webpack_chunk_locator")
    ki_mod = _load_basic("key_iv_extractor")
    hk_mod = _load_basic("crypto_hook_injector")

    wp = wp_mod.locate_crypto_snippets(js_bundle_source)
    combined_snips = "\n".join(h["snippet"] for h in wp["hits"])
    fp = fp_mod.fingerprint_ciphertext(cipher_text, combined_snips)
    keys = ki_mod.extract_key_iv_candidates(combined_snips or js_bundle_source[:200000])

    # Static clues indicate candidate feasibility ONLY; offline execution still requires round-trip proof
    static_clues_found = bool(fp["aes_block_aligned"] and keys["has_16b_aligned_secret"])
    return {
        "bundler": wp["bundler"],
        "cipher_fingerprint": fp,
        "bundle_hits": wp["hits"],
        "key_iv_candidates": keys,
        "static_clues_found": static_clues_found,
        "runtime_hook_js": hk_mod.build_crypto_hook_js(),
        "next_action": (
            "已发现 16 字节对齐密文与疑似静态密钥/IV，可在隔离沙箱中做离线解密对照验证。"
            if static_clues_found
            else "未发现完整静态密钥/IV（可能动态派生或强混淆），建议保留浏览器 JS 注入方案或注入 runtime_hook_js 进一步抓取运行时密钥。"
        ),
    }
