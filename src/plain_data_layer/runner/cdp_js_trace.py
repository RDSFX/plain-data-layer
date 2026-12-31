"""Ciphertext payload analysis and optional CDP JS decrypt call-stack tracing."""

from __future__ import annotations

import base64
import json
import logging
import re
import time
from typing import Any
from urllib.parse import urlsplit

from .cdp_downgrade import _http_request_raw, _mutate_page2_request
from .cdp_mapping import _extract_list_candidates, build_mokahr_templates, infer_job_mapping_from_sample
from .crypto_decrypt import decrypt_aes_cbc_pkcs7, fetch_html_init_data

logger = logging.getLogger(__name__)


JS_REVERSE_TRACE_JS = """
(() => {
  window.__JS_REVERSE_TRACES__ = [];
  window.__WEBCRYPTO_CALLS__ = [];
  const _origParse = JSON.parse;
  JSON.parse = function(text, reviver) {
    const res = _origParse.call(this, text, reviver);
    try {
      if (res && typeof res === 'object' && !Array.isArray(res) && window.__JS_REVERSE_TRACES__.length < 6) {
        const d = res.data || res.Data || res;
        const looksLikeJobs = (
          (d && typeof d === 'object' && Array.isArray(d.jobs) && d.jobs.length > 0) ||
          (d && typeof d === 'object' && Array.isArray(d.items) && d.items.length >= 2) ||
          (d && typeof d === 'object' && Array.isArray(d.list) && d.list.length >= 2)
        );
        if (looksLikeJobs) {
          window.__JS_REVERSE_TRACES__.push({
            stack: (new Error('pdl_decrypt_trace')).stack || '',
            plaintext_length: typeof text === 'string' ? text.length : 0,
            top_keys: Object.keys(d).slice(0, 10),
          });
        }
      }
    } catch (e) {}
    return res;
  };
  try {
    if (window.crypto && window.crypto.subtle && window.crypto.subtle.decrypt) {
      const _origSubtle = window.crypto.subtle.decrypt.bind(window.crypto.subtle);
      window.crypto.subtle.decrypt = function(alg, key, data) {
        try {
          window.__WEBCRYPTO_CALLS__.push({
            algorithm: typeof alg === 'string' ? alg : (alg && alg.name) || 'unknown',
            iv_len: alg && alg.iv ? alg.iv.byteLength : null,
            data_len: data ? data.byteLength : null,
            stack: (new Error('webcrypto_decrypt')).stack || '',
          });
        } catch (e) {}
        return _origSubtle(alg, key, data);
      };
    }
  } catch (e) {}
})();
"""

_CRYPTO_SIGNAL_PATTERNS = [
    ("CryptoJS", r"CryptoJS\b"),
    ("AES", r"\bAES\b|AES-(?:CBC|GCM|ECB|CTR)|aes-"),
    ("WebCrypto", r"crypto\.subtle\.decrypt"),
    ("SM4", r"\bsm4\b|SM4"),
    ("RSA", r"JSEncrypt|RSA_PKCS1|RSA-OAEP"),
    ("CBC", r"\bmode\.CBC\b|AES-CBC|\bCBC\b"),
    ("ECB", r"\bmode\.ECB\b|AES-ECB|\bECB\b"),
    ("Pkcs7", r"Pkcs7|PKCS7|pkcs7"),
    ("atob", r"\batob\("),
    ("decrypt_fn", r"\bdecrypt(?:Data|Response|Body|Text|AES|Payload)?\b"),
]


def analyze_ciphertext_payload(cipher_text: str, js_snippet: str = "") -> dict[str, Any]:
    """Fingerprint an encrypted string payload (encoding, byte length, AES 16B alignment) & JS crypto signals."""
    raw = (cipher_text or "").strip()
    encoding = "unknown"
    decoded_len: int | None = None
    aes_aligned = False
    salted = False
    if raw and re.fullmatch(r"[0-9a-fA-F]+", raw) and len(raw) % 2 == 0:
        encoding = "hex"
        dec = bytes.fromhex(raw)
        decoded_len = len(dec)
        aes_aligned = decoded_len > 0 and decoded_len % 16 == 0
        salted = dec.startswith(b"Salted__")
    elif raw:
        try:
            # Pad base64 if truncated preview
            padded = raw + "=" * (-len(raw) % 4)
            dec = base64.b64decode(padded, validate=False)
            if dec:
                encoding = "base64"
                decoded_len = len(dec)
                aes_aligned = decoded_len > 0 and decoded_len % 16 == 0
                salted = dec.startswith(b"Salted__")
        except Exception:
            logger.debug("cdp_js_trace best-effort skipped near: %s", 'salted = dec.startswith(b"Salted__")', exc_info=True)
    signals = [name for name, pat in _CRYPTO_SIGNAL_PATTERNS if js_snippet and re.search(pat, js_snippet)]
    return {
        "encoding": encoding,
        "raw_length": len(raw),
        "decoded_bytes": decoded_len,
        "aes_block_aligned": aes_aligned,
        "openssl_salted": salted,
        "js_crypto_signals": signals,
    }


def _extract_caller_from_stack(stack_text: str) -> dict[str, Any] | None:
    for ln in (stack_text or "").splitlines():
        m = re.search(r"(https?://[^\s\)]+):(\d+):(\d+)", ln)
        if m:
            return {
                "script_url": m.group(1),
                "line": int(m.group(2)),
                "column": int(m.group(3)),
                "raw_frame": ln.strip(),
            }
    return None


def _fetch_script_snippet(script_url: str, line: int, col: int, radius: int = 450) -> tuple[str, list[str]]:
    """Fetch caller JS bundle over HTTP and return a bounded snippet around (line, col) + global bundle signals."""
    st, _, code = _http_request_raw(script_url, method="GET", timeout_sec=15.0)
    if st != 200 or not code:
        return "", []
    lines = code.splitlines()
    snippet = ""
    if 1 <= line <= len(lines):
        target_ln = lines[line - 1]
        start = max(0, col - 1 - radius)
        end = min(len(target_ln), col - 1 + radius)
        snippet = target_ln[start:end]
    bundle_signals = [name for name, pat in _CRYPTO_SIGNAL_PATTERNS if re.search(pat, code[:800_000])]
    return snippet, bundle_signals


def trace_js_decrypt_via_cdp(
    entry_url: str,
    *,
    encrypted_api: dict[str, Any] | None = None,
    is_mokahr: bool = False,
    wait_sec: float = 12.0,
    proxy_url: str | None = None,
) -> dict[str, Any]:
    """Read-only JS reverse tracer: captures JSON.parse & WebCrypto decrypt stacks + caller JS bundle snippet."""
    from playwright.sync_api import sync_playwright

    page_url_tpl, _ = build_mokahr_templates(entry_url)
    target_url = page_url_tpl.format(page=1, page_size=30) if is_mokahr else entry_url
    traces: list[dict[str, Any]] = []
    webcrypto_calls: list[dict[str, Any]] = []
    script_urls: list[str] = []
    live_cipher = ""
    live_top_keys: list[str] = []
    dynamic_key_field: str | None = None
    dynamic_key_val = ""
    enc_key = (encrypted_api or {}).get("encrypted_key") or "data"

    # Re-fetch full live ciphertext sample & inspect ALL top-level JSON keys (Playbook Rule 4: key often sits after data!)
    if encrypted_api and encrypted_api.get("url"):
        st_c, _, body_c = _http_request_raw(
            encrypted_api["url"],
            method=str(encrypted_api.get("method") or "POST"),
            headers=encrypted_api.get("req_headers") or {"Content-Type": "application/json"},
            body_bytes=(encrypted_api["post_data"].encode("utf-8") if isinstance(encrypted_api.get("post_data"), str) else None),
            proxy_url=proxy_url,
        )
        if st_c == 200:
            try:
                jc = json.loads(body_c)
                if isinstance(jc, dict):
                    live_top_keys = list(jc.keys())
                    if isinstance(jc.get(enc_key), str):
                        live_cipher = jc[enc_key]
                    # Check sibling short string fields (16/24/32 bytes, e.g. MokaHR 'necromancer')
                    for k, v in jc.items():
                        if k != enc_key and isinstance(v, str) and len(v.encode("utf-8")) in (16, 24, 32):
                            dynamic_key_field = k
                            dynamic_key_val = v
                            break
            except Exception:
                logger.debug("cdp_js_trace best-effort skipped near: %s", 'break', exc_info=True)

    # Fast L1 offline decryption probe BEFORE spinning up browser: check HTML init-data aesIv + sibling key_field!
    offline_verified = False
    offline_site_cfg: dict[str, Any] | None = None
    offline_mapping_hint: dict[str, Any] | None = None
    offline_proof: dict[str, Any] | None = None

    if live_cipher and dynamic_key_field and dynamic_key_val and encrypted_api:
        try:
            init_data = fetch_html_init_data(entry_url, input_id="init-data", timeout_sec=15.0, proxy_url=proxy_url)
            aes_iv = str(init_data.get("aesIv") or "")
            if len(aes_iv.encode("utf-8")) == 16:
                pt1 = decrypt_aes_cbc_pkcs7(live_cipher, dynamic_key_val, aes_iv)
                j1 = json.loads(pt1)
                items1, total1, items_path, total_path = _extract_list_candidates(j1)
                if items1:
                    mp = infer_job_mapping_from_sample(items1[0])
                    id_f = mp["job_id"]["path"]
                    ids1 = {str(x.get(id_f)) for x in items1 if isinstance(x, dict) and x.get(id_f)}
                    # Verify Page 2 in pure L1 HTTP with offline decrypt!
                    url2, body2, pag_meta = _mutate_page2_request(
                        str(encrypted_api["url"]),
                        str(encrypted_api.get("method") or "POST"),
                        encrypted_api.get("post_data"),
                    )
                    ids2: set[str] = set()
                    p2_ok = False
                    if url2:
                        st2, _, raw2 = _http_request_raw(
                            url2,
                            method=str(encrypted_api.get("method") or "POST"),
                            headers=encrypted_api.get("req_headers") or {"Content-Type": "application/json"},
                            body_bytes=body2.encode("utf-8") if isinstance(body2, str) else None,
                        )
                        if st2 == 200:
                            jraw2 = json.loads(raw2)
                            k2 = str(jraw2.get(dynamic_key_field) or "")
                            c2 = jraw2.get(enc_key)
                            if k2 and isinstance(c2, str):
                                j2 = json.loads(decrypt_aes_cbc_pkcs7(c2, k2, aes_iv))
                                items2, _, _, _ = _extract_list_candidates(j2)
                                ids2 = {str(x.get(id_f)) for x in items2 if isinstance(x, dict) and x.get(id_f)}
                                p2_ok = bool(ids2) and not ids2.issubset(ids1)
                    elif total1 is not None and len(items1) >= total1:
                        p2_ok = True

                    if p2_ok and pag_meta:
                        parsed_api = urlsplit(str(encrypted_api["url"]))
                        clean_entry = entry_url.split("#", 1)[0]
                        base_req_body = pag_meta.get("base_body") or json.loads(encrypted_api.get("post_data") or "{}")
                        req_key = mp["require"]["path"]
                        has_inline_req = bool(items1[0].get(req_key))
                        need_moka_detail = (not has_inline_req) and ("ats-apply/website/jobs/v2" in parsed_api.path)
                        if need_moka_detail:
                            mp["require"] = {"source": "detail", "path": "data.jobDescription", "strip_html": True}
                        offline_verified = True
                        offline_mapping_hint = mp
                        site_id_val = base_req_body.get("siteId")
                        try:
                            site_id_int: Any = int(site_id_val)
                        except (TypeError, ValueError):
                            site_id_int = site_id_val
                        offline_site_cfg = {
                            "base_url": f"{parsed_api.scheme}://{parsed_api.netloc}",
                            "entry_url": entry_url,
                            "http_method": str(encrypted_api.get("method") or "POST").upper(),
                            "first_page_format": "json",
                            "page_endpoint": parsed_api.path + (f"?{parsed_api.query}" if parsed_api.query else ""),
                            "request_headers": {
                                **(encrypted_api.get("req_headers") or {}),
                                "Content-Type": "application/json",
                                "Accept": "application/json",
                            },
                            "request_body_template": base_req_body,
                            "page_body_key": pag_meta["param"] if pag_meta.get("kind") == "body_page" else None,
                            "page_base": int(pag_meta.get("page_base", 1)),
                            "offset_body_key": pag_meta["param"] if pag_meta.get("kind") == "body_offset" else None,
                            "offset_step": int(pag_meta.get("step", 30)),
                            "items_path": items_path or "data.jobs",
                            "total_path": total_path or "data.jobStats.total",
                            "item_id_field": id_f,
                            "details_required": need_moka_detail,
                            **(
                                {
                                    "detail_http_method": "POST",
                                    "detail_endpoint": "/api/outer/ats-apply/website/job",
                                    "detail_body_template": {
                                        "orgId": base_req_body.get("orgId"),
                                        "siteId": site_id_int,
                                        "jobId": "{id}",
                                        "locale": base_req_body.get("locale") or "zh-CN",
                                    },
                                }
                                if need_moka_detail
                                else {}
                            ),
                            "pagination": {"mode": "offset_auto", "max_pages": 200},
                            "response_decrypt": {
                                "algorithm": "aes_cbc_pkcs7",
                                "data_field": enc_key,
                                "key_field": dynamic_key_field,
                                "iv_source": "html_init_data",
                                "iv_url": clean_entry,
                                "iv_field": "aesIv",
                                "input_id": "init-data",
                            },
                            "retry_timeout": 1,
                        }
                        offline_proof = {
                            "algorithm": f"AES-{len(dynamic_key_val.encode('utf-8'))*8}-CBC-PKCS7",
                            "data_field": enc_key,
                            "key_field": dynamic_key_field,
                            "iv_source": "html_init_data (CookieJar GET -> #init-data -> aesIv)",
                            "page1_count": len(items1),
                            "page2_count": len(ids2),
                            "overlap_count": len(ids1 & ids2),
                            "declared_total": total1,
                            "sample_id": items1[0].get(id_f),
                        }
        except Exception:
            logger.debug("cdp_js_trace best-effort skipped near: %s", '}', exc_info=True)

    if offline_verified and offline_proof and offline_site_cfg:
        cipher_analysis = analyze_ciphertext_payload(live_cipher)
        return {
            "ok": True,
            "error": None,
            "browser": "none (pure L1 HTTP verified)",
            "entry_url": entry_url,
            "encrypted_api_url": (encrypted_api or {}).get("url", ""),
            "response_top_keys": live_top_keys,
            "cipher_analysis": cipher_analysis,
            "offline_proof": offline_proof,
            "offline_site_config": offline_site_cfg,
            "offline_mapping_hint": offline_mapping_hint,
            "stack_traces": [],
            "webcrypto_calls": [],
            "caller": None,
            "caller_snippet": "",
            "script_urls": [],
            "reproducible_offline": True,
            "recommendation": (
                f"离线解密验证通过！算法={offline_proof['algorithm']}，密钥来自响应字段 `{dynamic_key_field}`，"
                f"IV 来自 L1 CookieJar GET 页面 `#init-data` 的 `aesIv`；纯 HTTP 离线连续解密第 1 页（{offline_proof['page1_count']} 条）"
                f"与第 2 页（{offline_proof['page2_count']} 条，重复 {offline_proof['overlap_count']} 条，声明总数 {offline_proof['declared_total']}），"
                "可直接降级为 L1 纯 HTTP 运行，运行期零浏览器！"
            ),
        }

    browser_ver = ""
    error_msg: str | None = None
    try:
        from .cdp_runtime import launch_chrome, verify_cdp_endpoint

        with launch_chrome(proxy_url=proxy_url, headless=False) as cdp_url:
            ver = verify_cdp_endpoint(cdp_url)
            browser_ver = ver["browser"]
            with sync_playwright() as pw:
                browser = pw.chromium.connect_over_cdp(cdp_url.strip().rstrip("/"), timeout=15000)
                try:
                    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                    page = ctx.new_page()
                    try:
                        page.add_init_script(JS_REVERSE_TRACE_JS)
                        page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
                        deadline = time.monotonic() + wait_sec
                        while time.monotonic() < deadline:
                            try:
                                traces = page.evaluate("() => window.__JS_REVERSE_TRACES__ || []")
                                if traces:
                                    break
                            except Exception:
                                logger.debug("cdp_js_trace best-effort skipped near: %s", 'break', exc_info=True)
                            time.sleep(0.35)
                        try:
                            webcrypto_calls = page.evaluate("() => window.__WEBCRYPTO_CALLS__ || []")
                            script_urls = page.evaluate(
                                "() => Array.from(document.querySelectorAll('script[src]')).map(s => s.src).slice(0, 20)"
                            )
                        except Exception:
                            logger.debug("cdp_js_trace best-effort skipped near: %s", ')', exc_info=True)
                    finally:
                        try:
                            page.close()
                        except Exception:
                            logger.debug("cdp_js_trace close skipped (%s)", "page.close()")
                finally:
                    try:
                        browser.close()
                    except Exception:
                        logger.debug("cdp_js_trace close skipped (%s)", "browser.close()")
    except Exception as exc:
        error_msg = str(exc)

    caller = None
    for tr in traces:
        caller = _extract_caller_from_stack(tr.get("stack", ""))
        if caller:
            break

    caller_snippet = ""
    bundle_signals: list[str] = []
    if caller:
        caller_snippet, bundle_signals = _fetch_script_snippet(caller["script_url"], caller["line"], caller["column"])

    cipher_analysis = analyze_ciphertext_payload(live_cipher, caller_snippet)
    all_signals = sorted(set(cipher_analysis.get("js_crypto_signals", [])) | set(bundle_signals))
    cipher_analysis["bundle_crypto_signals"] = all_signals

    return {
        "ok": error_msg is None and (bool(traces) or bool(live_cipher)),
        "error": error_msg,
        "browser": browser_ver,
        "entry_url": entry_url,
        "encrypted_api_url": (encrypted_api or {}).get("url", ""),
        "cipher_analysis": cipher_analysis,
        "stack_traces": traces[:3],
        "webcrypto_calls": webcrypto_calls[:5],
        "caller": caller,
        "caller_snippet": caller_snippet[:900],
        "script_urls": script_urls[:10],
        # Never claim offline decryption without an actual verified offline decryptor round-trip!
        "reproducible_offline": False,
        "recommendation": (
            f"已定位解密调用栈 {caller['script_url']}:{caller['line']}:{caller['column']}，"
            f"密文为 {cipher_analysis['encoding']}（解码 {cipher_analysis['decoded_bytes']}B，AES 16字节对齐={cipher_analysis['aes_block_aligned']}），"
            f"脚本检测到加密特征 {all_signals or ['自定义打包混淆']}；尚未提取独立离线密钥，建议保留当前已验证浏览器 JS 注入方案或由人工进一步审计上述脚本位置。"
            if caller
            else f"已完成密文指纹分析（{cipher_analysis['encoding']}，解码 {cipher_analysis['decoded_bytes']}B，AES 16字节对齐={cipher_analysis['aes_block_aligned']}），但未捕获到外部脚本调用栈，建议保留已验证浏览器方案。"
        ),
    }
