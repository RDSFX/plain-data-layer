"""Analyze an encrypted string payload and JS snippet for cipher fingerprints."""
from __future__ import annotations

import base64
import re
from typing import Any

CRYPTO_PATTERNS = [
    ("CryptoJS", r"CryptoJS\b"),
    ("AES", r"\bAES\b|AES-(?:CBC|GCM|ECB|CTR)"),
    ("WebCrypto", r"crypto\.subtle\.decrypt"),
    ("SM4", r"\bsm4\b|SM4"),
    ("RSA", r"JSEncrypt|RSA_PKCS1|RSA-OAEP"),
    ("CBC", r"\bmode\.CBC\b|AES-CBC"),
    ("ECB", r"\bmode\.ECB\b|AES-ECB"),
    ("Pkcs7", r"Pkcs7|PKCS7"),
    ("atob", r"\batob\("),
]


def fingerprint_ciphertext(cipher_text: str, js_snippet: str = "") -> dict[str, Any]:
    raw = (cipher_text or "").strip()
    encoding = "unknown"
    decoded_len = None
    aes_block_aligned = False
    openssl_salted = False
    if raw and re.fullmatch(r"[0-9a-fA-F]+", raw) and len(raw) % 2 == 0:
        encoding = "hex"
        decoded = bytes.fromhex(raw)
        decoded_len = len(decoded)
        aes_block_aligned = decoded_len > 0 and decoded_len % 16 == 0
        openssl_salted = decoded.startswith(b"Salted__")
    elif raw:
        try:
            decoded = base64.b64decode(raw, validate=True)
            encoding = "base64"
            decoded_len = len(decoded)
            aes_block_aligned = decoded_len > 0 and decoded_len % 16 == 0
            openssl_salted = decoded.startswith(b"Salted__")
        except Exception:
            pass
    signals = [name for name, pat in CRYPTO_PATTERNS if js_snippet and re.search(pat, js_snippet)]
    return {
        "encoding": encoding,
        "raw_length": len(raw),
        "decoded_bytes": decoded_len,
        "aes_block_aligned": aes_block_aligned,
        "openssl_salted": openssl_salted,
        "js_crypto_signals": signals,
    }
