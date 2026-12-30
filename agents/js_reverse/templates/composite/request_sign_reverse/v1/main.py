"""Composite workflow: identify dynamic signature headers, locate JS signer, and verify offline recipe."""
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


def analyze_signed_request(
    *,
    method: str,
    path: str,
    headers: dict[str, Any],
    params: dict[str, Any] | None = None,
    body: str = "",
    js_bundle_source: str = "",
    candidate_secret: str = "",
) -> dict[str, Any]:
    xhr_mod = _load_basic("xhr_fetch_hook")
    wp_mod = _load_basic("webpack_chunk_locator")
    sv_mod = _load_basic("sign_recipe_verifier")

    sig_headers = xhr_mod.extract_signature_headers(headers)
    wp = wp_mod.locate_crypto_snippets(js_bundle_source, keywords=["HmacSHA256", "MD5", "X-Signature", "sign", "nonce"])

    sig_val = next((v for k, v in sig_headers.items() if "sign" in k.lower() or "sig" in k.lower()), "")
    ts_val = next((v for k, v in sig_headers.items() if "time" in k.lower() or k.lower() == "ts"), "")
    nonce_val = next((v for k, v in sig_headers.items() if "nonce" in k.lower()), "")

    verify_res = {"matched": False, "recipe": None}
    if sig_val and candidate_secret:
        verify_res = sv_mod.verify_signature_offline(
            sig_val,
            method=method,
            path=path,
            params=params,
            body=body,
            timestamp=ts_val,
            nonce=nonce_val,
            secret=candidate_secret,
        )

    return {
        "signature_headers": sig_headers,
        "bundler": wp["bundler"],
        "js_hits": wp["hits"],
        "offline_verified": bool(verify_res.get("matched")),
        "matched_recipe": verify_res.get("recipe"),
        "hook_js": xhr_mod.build_xhr_fetch_hook_js(path),
    }
