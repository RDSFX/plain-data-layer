"""Offline AES-CBC-PKCS7 response decryptor template (supports HTML init-data IV + sibling dynamic key)."""
from __future__ import annotations

import json
from typing import Any

from plain_data_layer.runner.crypto_decrypt import decrypt_aes_cbc_pkcs7, decrypt_response_body, fetch_html_init_data


def decrypt_envelope_json(
    raw_json_text: str,
    *,
    iv_str: str,
    data_field: str = "data",
    key_field: str = "necromancer",
) -> dict[str, Any]:
    pt = decrypt_response_body(
        raw_json_text,
        {
            "algorithm": "aes_cbc_pkcs7",
            "data_field": data_field,
            "key_field": key_field,
            "iv": iv_str,
        },
        cached_iv=iv_str,
    )
    return json.loads(pt)


__all__ = ["decrypt_aes_cbc_pkcs7", "decrypt_envelope_json", "fetch_html_init_data"]
