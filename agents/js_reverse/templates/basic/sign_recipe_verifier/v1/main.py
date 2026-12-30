"""Pure-stdlib offline verifier for common frontend MD5 / SHA256 / HMAC-SHA256 signing recipes."""
from __future__ import annotations

import base64
import hashlib
import hmac
from typing import Any


def compute_recipe(
    recipe: str,
    *,
    method: str = "GET",
    path: str = "",
    params: dict[str, Any] | None = None,
    body: str = "",
    timestamp: str = "",
    nonce: str = "",
    secret: str = "",
) -> str:
    sorted_qs = "&".join(f"{k}={v}" for k, v in sorted((params or {}).items()) if v is not None)
    if recipe == "md5_sorted_params_plus_secret":
        raw = f"{sorted_qs}{secret}"
        return hashlib.md5(raw.encode("utf-8")).hexdigest()
    if recipe == "sha256_sorted_params_plus_secret":
        raw = f"{sorted_qs}{secret}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()
    if recipe == "hmac_sha256_hex_canonical":
        body_md5 = hashlib.md5(body.encode("utf-8")).hexdigest()
        raw = f"{method.upper()}\n{path}\n{timestamp}\n{nonce}\n{body_md5}"
        return hmac.new(secret.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()
    if recipe == "hmac_sha256_b64_canonical":
        body_md5 = base64.b64encode(hashlib.md5(body.encode("utf-8")).digest()).decode("ascii")
        raw = f"{method.upper()}{path}{timestamp}{nonce}{body_md5}"
        dig = hmac.new(secret.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).digest()
        return base64.b64encode(dig).decode("ascii")
    raise ValueError(f"Unknown signing recipe: {recipe}")


RECIPES = (
    "md5_sorted_params_plus_secret",
    "sha256_sorted_params_plus_secret",
    "hmac_sha256_hex_canonical",
    "hmac_sha256_b64_canonical",
)


def verify_signature_offline(
    expected_signature: str,
    *,
    method: str = "GET",
    path: str = "",
    params: dict[str, Any] | None = None,
    body: str = "",
    timestamp: str = "",
    nonce: str = "",
    secret: str = "",
) -> dict[str, Any]:
    target = (expected_signature or "").strip()
    tried: list[dict[str, str]] = []
    for name in RECIPES:
        val = compute_recipe(
            name,
            method=method,
            path=path,
            params=params,
            body=body,
            timestamp=timestamp,
            nonce=nonce,
            secret=secret,
        )
        tried.append({"recipe": name, "computed": val})
        if target and val.lower() == target.lower():
            return {"matched": True, "recipe": name, "computed": val, "tried": tried}
    return {"matched": False, "recipe": None, "tried": tried}
