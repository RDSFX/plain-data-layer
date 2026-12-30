"""Self-contained AES-CBC-PKCS7 response decryptor & L1 HTML init-data IV extractor for standalone runner."""

from __future__ import annotations

import base64
from html import unescape
import http.cookiejar
import json
import re
import subprocess
import urllib.request
from typing import Any

# Pure-Python AES-128/192/256 CBC fallback (used only if cryptography, pycryptodome, and openssl are unavailable)
_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)
_INV_SBOX = tuple(_SBOX.index(i) for i in range(256))
_RCON = (0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if (a & 0x80) else (a << 1)


def _mul(a: int, b: int) -> int:
    res = 0
    for _ in range(8):
        if b & 1:
            res ^= a
        a = _xtime(a)
        b >>= 1
    return res


def _expand_key(key: bytes) -> list[list[int]]:
    nk = len(key) // 4
    nr = {4: 10, 6: 12, 8: 14}[nk]
    w: list[list[int]] = [list(key[i : i + 4]) for i in range(0, len(key), 4)]
    for i in range(nk, 4 * (nr + 1)):
        tmp = list(w[i - 1])
        if i % nk == 0:
            tmp = [_SBOX[tmp[1]] ^ _RCON[i // nk], _SBOX[tmp[2]], _SBOX[tmp[3]], _SBOX[tmp[0]]]
        elif nk > 6 and i % nk == 4:
            tmp = [_SBOX[x] for x in tmp]
        w.append([w[i - nk][j] ^ tmp[j] for j in range(4)])
    return [[b for word in w[r * 4 : (r + 1) * 4] for b in word] for r in range(nr + 1)]


def _aes_decrypt_block(block: bytes, rkeys: list[list[int]]) -> bytes:
    s = [block[i] ^ rkeys[-1][i] for i in range(16)]
    for r in range(len(rkeys) - 2, 0, -1):
        # InvShiftRows + InvSubBytes
        s = [
            _INV_SBOX[s[0]], _INV_SBOX[s[13]], _INV_SBOX[s[10]], _INV_SBOX[s[7]],
            _INV_SBOX[s[4]], _INV_SBOX[s[1]], _INV_SBOX[s[14]], _INV_SBOX[s[11]],
            _INV_SBOX[s[8]], _INV_SBOX[s[5]], _INV_SBOX[s[2]], _INV_SBOX[s[15]],
            _INV_SBOX[s[12]], _INV_SBOX[s[9]], _INV_SBOX[s[6]], _INV_SBOX[s[3]],
        ]
        # AddRoundKey
        rk = rkeys[r]
        s = [s[i] ^ rk[i] for i in range(16)]
        # InvMixColumns
        out = [0] * 16
        for c in range(0, 16, 4):
            a0, a1, a2, a3 = s[c], s[c + 1], s[c + 2], s[c + 3]
            out[c] = _mul(a0, 14) ^ _mul(a1, 11) ^ _mul(a2, 13) ^ _mul(a3, 9)
            out[c + 1] = _mul(a0, 9) ^ _mul(a1, 14) ^ _mul(a2, 11) ^ _mul(a3, 13)
            out[c + 2] = _mul(a0, 13) ^ _mul(a1, 9) ^ _mul(a2, 14) ^ _mul(a3, 11)
            out[c + 3] = _mul(a0, 11) ^ _mul(a1, 13) ^ _mul(a2, 9) ^ _mul(a3, 14)
        s = out
    s = [
        _INV_SBOX[s[0]], _INV_SBOX[s[13]], _INV_SBOX[s[10]], _INV_SBOX[s[7]],
        _INV_SBOX[s[4]], _INV_SBOX[s[1]], _INV_SBOX[s[14]], _INV_SBOX[s[11]],
        _INV_SBOX[s[8]], _INV_SBOX[s[5]], _INV_SBOX[s[2]], _INV_SBOX[s[15]],
        _INV_SBOX[s[12]], _INV_SBOX[s[9]], _INV_SBOX[s[6]], _INV_SBOX[s[3]],
    ]
    rk0 = rkeys[0]
    return bytes(s[i] ^ rk0[i] for i in range(16))


def _pure_python_aes_cbc_decrypt(ct: bytes, key: bytes, iv: bytes) -> bytes:
    if len(ct) == 0 or len(ct) % 16 != 0:
        raise ValueError("Ciphertext length must be a non-zero multiple of 16 bytes")
    rkeys = _expand_key(key)
    prev = iv
    out = bytearray()
    for i in range(0, len(ct), 16):
        blk = ct[i : i + 16]
        dec = _aes_decrypt_block(blk, rkeys)
        out.extend(dec[j] ^ prev[j] for j in range(16))
        prev = blk
    pad = out[-1]
    if pad < 1 or pad > 16 or out[-pad:] != bytes([pad]) * pad:
        raise ValueError("Invalid PKCS7 padding")
    return bytes(out[:-pad])


def decrypt_aes_cbc_pkcs7(ct_b64: str, key_str: str, iv_str: str) -> str:
    """Decrypt Base64 AES-128/192/256-CBC-PKCS7 ciphertext into UTF-8 plaintext."""
    ct = base64.b64decode(ct_b64)
    key = key_str.encode("utf-8")
    iv = iv_str.encode("utf-8")
    if len(key) not in (16, 24, 32):
        raise ValueError(f"Unsupported AES key length: {len(key)} bytes")
    if len(iv) != 16:
        raise ValueError(f"AES-CBC IV must be 16 bytes, got {len(iv)}")

    try:
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        padded = dec.update(ct) + dec.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        return (unpadder.update(padded) + unpadder.finalize()).decode("utf-8")
    except ImportError:
        pass

    try:
        from Crypto.Cipher import AES  # type: ignore[import-not-found]
        from Crypto.Util.Padding import unpad  # type: ignore[import-not-found]

        return unpad(AES.new(key, AES.MODE_CBC, iv).decrypt(ct), 16).decode("utf-8")
    except ImportError:
        pass

    try:
        proc = subprocess.run(
            ["openssl", "enc", "-d", f"-aes-{len(key) * 8}-cbc", "-K", key.hex(), "-iv", iv.hex()],
            input=ct,
            capture_output=True,
            timeout=15,
            check=True,
        )
        return proc.stdout.decode("utf-8")
    except Exception:
        return _pure_python_aes_cbc_decrypt(ct, key, iv).decode("utf-8")


def fetch_html_init_data(
    url: str,
    *,
    input_id: str = "init-data",
    timeout_sec: float = 15.0,
    proxy_url: str | None = None,
) -> dict[str, Any]:
    """L1 HTTP GET with CookieJar to extract JSON from hidden HTML <input id='init-data' value='...'>."""
    handlers: list[Any] = [urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())]
    if proxy_url and "127.0.0.1" not in url and "localhost" not in url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(
        url.split("#", 1)[0],
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
        method="GET",
    )
    with opener.open(req, timeout=timeout_sec) as resp:
        html = resp.read().decode("utf-8", errors="replace")

    pat = rf'<input\b[^>]*\bid=["\']{re.escape(input_id)}["\'][^>]*\bvalue=["\']([^"\']+)["\']'
    m = re.search(pat, html, flags=re.IGNORECASE)
    if not m:
        pat2 = rf'<input\b[^>]*\bvalue=["\']([^"\']+)["\'][^>]*\bid=["\']{re.escape(input_id)}["\']'
        m = re.search(pat2, html, flags=re.IGNORECASE)
    if not m:
        raise ValueError(f"Hidden input #{input_id} not found in {url}")
    return json.loads(unescape(m.group(1)))


def decrypt_response_body(
    raw_text: str,
    decrypt_cfg: dict[str, Any],
    *,
    cached_iv: str | None = None,
) -> str:
    """Decrypt an encrypted JSON envelope (e.g. MokaHR {data, necromancer}) using configured AES-CBC spec."""
    algo = str(decrypt_cfg.get("algorithm") or "aes_cbc_pkcs7").lower()
    if algo != "aes_cbc_pkcs7":
        raise ValueError(f"Unsupported response_decrypt algorithm: {algo}")

    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        return raw_text

    data_field = str(decrypt_cfg.get("data_field") or "data")
    key_field = decrypt_cfg.get("key_field")
    key_str = str(parsed.get(key_field) or "") if key_field else str(decrypt_cfg.get("static_key") or "")
    ct_b64 = parsed.get(data_field)

    if not key_str or not isinstance(ct_b64, str):
        return raw_text

    iv_str = cached_iv or str(decrypt_cfg.get("iv") or "")
    if not iv_str:
        raise ValueError("Missing AES-CBC IV for response_decrypt")

    return decrypt_aes_cbc_pkcs7(ct_b64, key_str, iv_str)
