"""Standalone real Google Chrome (NO Chromium) CDP runtime with full L0 -> L2 headless -> L3 headed downgrade probing."""

from __future__ import annotations

import base64
import contextlib
import copy
import json
import math
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .crypto_decrypt import decrypt_aes_cbc_pkcs7, fetch_html_init_data
from .diagnostics import classify_http_response


def find_google_chrome(explicit_path: str | None = None) -> str | None:
    """Locate official Google Chrome ONLY (explicitly excludes Chromium)."""
    if explicit_path and Path(explicit_path).is_file():
        return explicit_path

    if os.name == "nt":
        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env_key)
            if base:
                cand = Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
                if cand.is_file():
                    return str(cand)
        return shutil.which("chrome")

    for name in ("google-chrome-stable", "google-chrome"):
        w = shutil.which(name)
        if w:
            return w

    mac_path = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if mac_path.is_file():
        return str(mac_path)
    return None


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def verify_cdp_endpoint(cdp_url: str, timeout: float = 5.0) -> dict[str, Any]:
    """Check /json/version on a CDP HTTP endpoint and reject Chromium."""
    url = cdp_url.strip().rstrip("/") + "/json/version"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    browser = str(data.get("Browser") or "")
    if "chromium" in browser.lower() and "chrome" not in browser.lower():
        raise ValueError(f"检测到 Chromium ({browser})，请使用真实 Google Chrome。")
    return {
        "ok": True,
        "browser": browser,
        "user_agent": data.get("User-Agent", ""),
        "ws_url": data.get("webSocketDebuggerUrl", ""),
        "cdp_url": cdp_url.strip().rstrip("/"),
    }


@contextlib.contextmanager
def launch_chrome(proxy_url: str | None = None, *, headless: bool = False) -> Iterator[str]:
    """Launch real Google Chrome (either L2 --headless=new or L3 headed on DISPLAY=:99) with fresh incognito profile."""
    chrome = find_google_chrome()
    if not chrome:
        raise RuntimeError("云主机未检测到真实 Google Chrome（google-chrome-stable）。")

    port = find_free_port()
    tmp_dir = tempfile.mkdtemp(prefix="pdl_chrome_")
    args = [
        chrome,
        f"--remote-debugging-port={port}",
        "--incognito",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "--window-size=1440,900",
        f"--user-data-dir={tmp_dir}",
    ]
    if headless:
        args.insert(1, "--headless=new")
    if os.name != "nt":
        args.extend(["--no-sandbox", "--disable-dev-shm-usage"])
    if proxy_url:
        args.append(f"--proxy-server={proxy_url}")
    args.append("about:blank")

    env = dict(os.environ)
    if not headless and os.name != "nt" and not env.get("DISPLAY"):
        env["DISPLAY"] = ":99"

    proc = subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cdp_url = f"http://127.0.0.1:{port}"
    try:
        ready = False
        for _ in range(45):
            try:
                verify_cdp_endpoint(cdp_url, timeout=1.0)
                ready = True
                break
            except Exception:
                time.sleep(0.25)
        if not ready:
            mode_lbl = "无头" if headless else f"有头（DISPLAY={env.get('DISPLAY', '')}）"
            raise RuntimeError(f"云端{mode_lbl} Google Chrome 启动超时。")
        yield cdp_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmp_dir, ignore_errors=True)


@contextlib.contextmanager
def launch_headed_chrome(proxy_url: str | None = None) -> Iterator[str]:
    with launch_chrome(proxy_url=proxy_url, headless=False) as cdp_url:
        yield cdp_url


MOKA_OBSERVER_JS = """
(() => {
  window.__MOKA_LIST_BATCHES__ = [];
  window.__MOKA_DETAILS__ = {};
  window.__JSON_PARSE_HITS__ = [];
  const _origParse = JSON.parse;
  JSON.parse = function(text, reviver) {
    const res = _origParse.call(this, text, reviver);
    try {
      if (res && res.code === 0 && res.data && typeof res.data === 'object') {
        if (res.data.jobStats && Array.isArray(res.data.jobs)) {
          window.__MOKA_LIST_BATCHES__.push({ total: res.data.jobStats.total, jobs: res.data.jobs });
        } else if (res.data.id && typeof res.data.jobDescription === 'string') {
          window.__MOKA_DETAILS__[res.data.id] = res.data;
        }
      }
      if (res && typeof res === 'object' && !Array.isArray(res) && window.__JSON_PARSE_HITS__.length < 12) {
        const d = res.data || res.Data || res;
        if (d && typeof d === 'object') {
          for (const k of ['jobs', 'items', 'list', 'Posts', 'records', 'rows']) {
            if (Array.isArray(d[k]) && d[k].length >= 2 && typeof d[k][0] === 'object') {
              window.__JSON_PARSE_HITS__.push({ key: k, count: d[k].length, sample: d[k][0] });
              break;
            }
          }
        }
      }
    } catch (e) {}
    return res;
  };
})();
"""


def build_mokahr_templates(entry_url: str) -> tuple[str, str]:
    base = entry_url.split("#", 1)[0].rstrip("/")
    return (
        f"{base}#/jobs?page={{page}}&pageSize={{page_size}}",
        f"{base}#/job/{{id}}",
    )


def _extract_list_candidates(payload: Any) -> tuple[list[dict[str, Any]], int | None, str | None, str | None]:
    """Find best record list, declared total, and dotted paths inside a JSON payload."""
    if not isinstance(payload, dict):
        return [], None, None, None
    best_items: list[dict[str, Any]] = []
    best_items_path: str | None = None
    declared_total: int | None = None
    total_path: str | None = None

    def walk(obj: Any, prefix: str = "", depth: int = 0) -> None:
        nonlocal best_items, best_items_path, declared_total, total_path
        if depth > 4:
            return
        if isinstance(obj, dict):
            for tk in ("total", "Total", "count", "Count", "totalCount", "jobTotal"):
                v = obj.get(tk)
                if isinstance(v, int) and v >= 0 and declared_total is None:
                    declared_total = v
                    total_path = f"{prefix}.{tk}" if prefix else tk
            for k, v in obj.items():
                nxt = f"{prefix}.{k}" if prefix else k
                walk(v, nxt, depth + 1)
        elif isinstance(obj, list) and len(obj) >= 2 and all(isinstance(x, dict) for x in obj[:3]):
            if len(obj) > len(best_items):
                best_items = obj
                best_items_path = prefix

    walk(payload)
    return best_items, declared_total, best_items_path, total_path


def _is_encrypted_json_envelope(payload: Any) -> tuple[bool, str]:
    """Detect encrypted/opaque payloads like {'data': '<long base64/ciphertext>'}."""
    if not isinstance(payload, dict):
        return False, ""
    for k in ("data", "Data", "result", "payload", "body", "cipher", "encrypted"):
        v = payload.get(k)
        if isinstance(v, str) and len(v) >= 120 and " " not in v[:80]:
            return True, k
    return False, ""


_METADATA_API_HINTS = (
    "category", "city", "cities", "enum", "department", "privacy", "country",
    "callingcode", "filter", "areas", "module", "banner", "config", "dict",
    "group-by", "recent", "hot", "recommend", "notice", "announcement", "login",
    "csrf", "token", "captcha", "track", "log", "metric", "lang", "i18n",
)
_JOB_LIST_API_HINTS = (
    "jobs/v2", "jobpage", "getjobadpagelist", "position/list", "positions",
    "job/list", "getjoblist", "searchjobpage", "post/query", "joblist",
    "search/job", "job/search", "position-list", "recruit/job",
)


def _is_metadata_api_url(url: str) -> bool:
    low = (url or "").lower().split("?", 1)[0]
    if any(h in low for h in _JOB_LIST_API_HINTS):
        return False
    return any(h in low for h in _METADATA_API_HINTS)


def _score_candidate_api(api: dict[str, Any]) -> tuple[int, int, int]:
    low = str(api.get("url") or "").lower().split("?", 1)[0]
    is_job = 1 if any(h in low for h in _JOB_LIST_API_HINTS) else 0
    is_meta = 1 if _is_metadata_api_url(low) else 0
    has_items = 1 if (api.get("item_count") or 0) >= 2 else 0
    # Prefer real job endpoints over metadata; among job endpoints prefer plaintext with items or large encrypted payload
    size_score = int(api.get("item_count") or 0) * 100 + int(api.get("body_length") or 0) // 500
    return (is_job * 3 - is_meta * 3 + has_items, 0 if api.get("is_encrypted") else 1, size_score)


def infer_job_mapping_from_sample(sample: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Infer clean field mapping directly from a probed real item sample across common ATS schemas."""
    if not isinstance(sample, dict):
        return {
            "job_id": {"source": "list", "path": "id"},
            "title": {"source": "list", "path": "title"},
            "cities": {"source": "list", "path": "locations"},
            "require": {"source": "list", "path": "jobDescription", "strip_html": True},
        }
    keys = set(sample.keys())

    def pick(cands: list[str], default: str) -> str:
        for c in cands:
            if c in keys:
                return c
        low_map = {k.lower(): k for k in keys}
        for c in cands:
            if c.lower() in low_map:
                return low_map[c.lower()]
        return default

    id_key = pick(["id", "jobId", "PostId", "JobAdId", "jobUnionId", "code", "Id", "positionId"], "id")
    title_key = pick(["title", "RecruitPostName", "JobAdName", "jobTitle", "positionName", "name", "postName"], "title")
    loc_key = pick(
        ["locations", "city_list", "cityList", "LocNames", "LocationName", "cityName", "workLocation", "city", "cities", "location"],
        "locations",
    )
    req_key = pick(
        [
            "jobDescription", "requirement", "Requirement", "jobRequire", "jobRequirement",
            "Responsibility", "Require", "Duty", "jobDuty", "description", "jobDesc", "summary", "content",
        ],
        "jobDescription",
    )
    req_rule: dict[str, Any] = {"source": "list", "path": req_key}
    raw_req = sample.get(req_key)
    if isinstance(raw_req, str) and ("<" in raw_req and ">" in raw_req):
        req_rule["strip_html"] = True
    elif req_key in ("jobDescription", "jobRequire", "jobDesc", "Require", "Duty"):
        req_rule["strip_html"] = True

    return {
        "job_id": {"source": "list", "path": id_key},
        "title": {"source": "list", "path": title_key},
        "cities": {"source": "list", "path": loc_key},
        "require": req_rule,
    }


def _http_request_raw(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body_bytes: bytes | None = None,
    timeout_sec: float = 15.0,
) -> tuple[int, str, str]:
    hdrs = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        **(headers or {}),
    }
    req = urllib.request.Request(url, data=body_bytes, headers=hdrs, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return (
                getattr(resp, "status", 200),
                resp.headers.get("Content-Type", ""),
                resp.read().decode("utf-8", errors="replace"),
            )
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
        return exc.code, ctype, body
    except Exception as exc:
        return 0, "", f"NETWORK_ERROR: {exc}"


def _mutate_page2_request(
    url: str,
    method: str,
    post_data: str | None,
) -> tuple[str | None, str | None, dict[str, Any] | None]:
    """Try building a page-2 request by incrementing known page/offset keys in query or JSON body."""
    m = method.upper()
    _PAGE_KEYS = (
        "page", "pageindex", "pageno", "pagenum", "currentpage", "page_index",
        "page_no", "page_num", "current", "currpage", "curpage", "pagenumber",
    )
    if m == "GET":
        u = urlsplit(url)
        pairs = parse_qsl(u.query, keep_blank_values=True)
        for idx, (k, v) in enumerate(pairs):
            kl = k.lower()
            if kl in _PAGE_KEYS and v.isdigit():
                new_pairs = list(pairs)
                new_pairs[idx] = (k, str(int(v) + 1))
                return urlunsplit((u.scheme, u.netloc, u.path, urlencode(new_pairs), "")), None, {"kind": "query_page", "param": k, "page_base": int(v)}
            if kl in ("offset", "start") and v.isdigit():
                step = 20
                for ok, ov in pairs:
                    if ok.lower() in ("limit", "pagesize", "size", "count") and ov.isdigit():
                        step = int(ov)
                        break
                new_pairs = list(pairs)
                new_pairs[idx] = (k, str(int(v) + step))
                return urlunsplit((u.scheme, u.netloc, u.path, urlencode(new_pairs), "")), None, {"kind": "query_offset", "param": k, "step": step}
        return None, None, None

    if m == "POST" and post_data:
        try:
            obj = json.loads(post_data)
        except Exception:
            return None, None, None
        if not isinstance(obj, dict):
            return None, None, None
        for k in list(obj.keys()):
            kl = k.lower()
            v = obj[k]
            if kl in _PAGE_KEYS and isinstance(v, int):
                obj2 = copy.deepcopy(obj)
                obj2[k] = v + 1
                return url, json.dumps(obj2, ensure_ascii=False), {"kind": "body_page", "param": k, "page_base": v, "base_body": obj}
            if kl in ("offset", "start") and isinstance(v, int):
                step = 20
                for ok in ("limit", "pageSize", "page_size", "size", "count", "PageSize"):
                    if isinstance(obj.get(ok), int) and obj[ok] > 0:
                        step = obj[ok]
                        break
                obj2 = copy.deepcopy(obj)
                obj2[k] = v + step
                return url, json.dumps(obj2, ensure_ascii=False), {"kind": "body_offset", "param": k, "step": step, "base_body": obj}
    return None, None, None


def verify_http_api_downgrade(api_info: dict[str, Any]) -> dict[str, Any]:
    """Test whether a captured XHR/Fetch API (GET or POST JSON) can be replayed directly in isolated L0 HTTP."""
    url = str(api_info.get("url") or "")
    method = str(api_info.get("method") or "GET").upper()
    post_data = api_info.get("post_data")
    safe_headers: dict[str, str] = {}
    for hk, hv in (api_info.get("req_headers") or {}).items():
        if hk.lower() in ("content-type", "accept", "referer", "origin", "use-http-status"):
            safe_headers[hk] = hv
    if method == "POST" and "content-type" not in {k.lower() for k in safe_headers}:
        safe_headers["Content-Type"] = "application/json"

    body_bytes = post_data.encode("utf-8") if (method == "POST" and isinstance(post_data, str)) else None
    st1, ctype1, text1 = _http_request_raw(url, method=method, headers=safe_headers, body_bytes=body_bytes)
    diag1 = classify_http_response(st1, text1, ctype1)

    base_rec: dict[str, Any] = {
        "level": "L0_http_replay",
        "method": method,
        "url": url,
        "http_status": st1,
        "body_length": len(text1),
    }

    if st1 != 200:
        return {
            **base_rec,
            "ok": False,
            "result": "http_failed",
            "diagnostic": diag1,
            "reason": f"纯 HTTP {method} 复放返回 HTTP {st1}（诊断={diag1['category']}），无法降级到 L0。",
        }

    try:
        j1 = json.loads(text1)
    except Exception:
        return {
            **base_rec,
            "ok": False,
            "result": "non_json",
            "reason": f"纯 HTTP {method} 复放返回非 JSON 响应（Content-Type={ctype1}），无法降级到 L0。",
        }

    is_enc, enc_key = _is_encrypted_json_envelope(j1)
    items1, total1, items_path, total_path = _extract_list_candidates(j1)
    if not items1 and is_enc:
        return {
            **base_rec,
            "ok": False,
            "result": "encrypted_response",
            "encrypted_key": enc_key,
            "response_preview": text1[:180],
            "reason": f"纯 HTTP {method} 返回 HTTP 200 但响应字段 `{enc_key}` 为前端加密密文（长度 {len(text1)}B），脱离浏览器无法明文解析。",
        }
    if not items1:
        return {
            **base_rec,
            "ok": False,
            "result": "no_list_items",
            "response_preview": text1[:180],
            "reason": f"纯 HTTP {method} 返回 JSON 中未提取到有效职位列表数组。",
        }

    mapping_hint = infer_job_mapping_from_sample(items1[0])
    id_field = mapping_hint["job_id"]["path"]
    ids1 = [str(it.get(id_field)) for it in items1 if isinstance(it, dict) and it.get(id_field) is not None]

    # Try page-2 L0 replay to prove real non-duplicate pagination
    url2, body2, pag_meta = _mutate_page2_request(url, method, post_data)
    page2_verified = False
    ids2: list[str] = []
    if url2:
        st2, _, text2 = _http_request_raw(
            url2,
            method=method,
            headers=safe_headers,
            body_bytes=body2.encode("utf-8") if isinstance(body2, str) else None,
        )
        if st2 == 200:
            try:
                j2 = json.loads(text2)
                items2, _, _, _ = _extract_list_candidates(j2)
                ids2 = [str(it.get(id_field)) for it in items2 if isinstance(it, dict) and it.get(id_field) is not None]
                page2_verified = bool(ids2) and not set(ids2).issubset(set(ids1))
            except Exception:
                pass
    elif total1 is not None and len(items1) >= total1:
        page2_verified = True

    parsed_u = urlsplit(url)
    site_cfg: dict[str, Any] | None = None
    if page2_verified and pag_meta:
        base_url = f"{parsed_u.scheme}://{parsed_u.netloc}"
        if method == "GET" and pag_meta["kind"] == "query_page":
            # Strip page param from template endpoint so runner injects it cleanly
            kept = [(k, v) for k, v in parse_qsl(parsed_u.query, keep_blank_values=True) if k != pag_meta["param"]]
            ep = parsed_u.path + (f"?{urlencode(kept)}" if kept else "")
            site_cfg = {
                "base_url": base_url,
                "http_method": "GET",
                "first_page_format": "json",
                "page_endpoint": ep,
                "page_param": pag_meta["param"],
                "page_base": int(pag_meta.get("page_base", 1)),
                "items_path": items_path or "items",
                "total_path": total_path or "total",
                "item_id_field": id_field,
                "details_required": False,
                "pagination": {"mode": "page", "pages": [1, 2]},
                "retry_timeout": 1,
            }
        elif method == "POST" and pag_meta["kind"] in ("body_page", "body_offset"):
            site_cfg = {
                "base_url": base_url,
                "http_method": "POST",
                "first_page_format": "json",
                "page_endpoint": parsed_u.path + (f"?{parsed_u.query}" if parsed_u.query else ""),
                "request_headers": safe_headers,
                "request_body_template": pag_meta["base_body"],
                "page_body_key": pag_meta["param"] if pag_meta["kind"] == "body_page" else None,
                "page_base": int(pag_meta.get("page_base", 1)),
                "offset_body_key": pag_meta["param"] if pag_meta["kind"] == "body_offset" else None,
                "offset_step": pag_meta.get("step", 20),
                "items_path": items_path or "items",
                "total_path": total_path or "total",
                "item_id_field": id_field,
                "details_required": False,
                "pagination": {"mode": "page", "pages": [1, 2]},
                "retry_timeout": 1,
            }

    return {
        **base_rec,
        "ok": bool(items1) and page2_verified and site_cfg is not None,
        "result": "plaintext_reproduced" if (items1 and page2_verified) else "plaintext_single_page_only",
        "page1_count": len(items1),
        "page2_count": len(ids2),
        "page2_verified": page2_verified,
        "declared_total": total1,
        "items_path": items_path,
        "total_path": total_path,
        "sample_item": items1[0],
        "mapping_hint": mapping_hint,
        "site_config": site_cfg,
        "reason": (
            f"纯 HTTP {method} 成功复现明文列表与第 2 页不重复翻页（第 1 页 {len(items1)} 条，第 2 页 {len(ids2)} 条，声明总数 {total1}），可降级至 L0 运行，无需浏览器。"
            if (items1 and page2_verified and site_cfg)
            else f"纯 HTTP {method} 取回明文 {len(items1)} 条，但未能自动验证第 2 页翻页参数。"
        ),
    }


def _wait_moka_batch(page: Any, prev_len: int, timeout_sec: float = 15.0) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            cur_len = page.evaluate("() => (window.__MOKA_LIST_BATCHES__ || []).length")
            if cur_len > prev_len:
                return page.evaluate("(i) => window.__MOKA_LIST_BATCHES__[i]", cur_len - 1)
        except Exception:
            pass
        time.sleep(0.25)
    return None


def probe_site_via_cdp(
    cdp_url: str,
    entry_url: str,
    *,
    is_mokahr: bool = False,
    wait_sec: float = 12.0,
    source_label: str = "cloud_headed_chrome",
) -> dict[str, Any]:
    """Attach Playwright to real Google Chrome CDP, capture BOTH plaintext & encrypted XHRs, test JS-inject decrypt & page 2."""
    ver_info = verify_cdp_endpoint(cdp_url)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        return {
            "ok": False,
            "source_label": source_label,
            "browser": ver_info["browser"],
            "error": f"Playwright library not installed: {exc}",
            "needs_local_browser": True,
        }

    captured_apis: list[dict[str, Any]] = []
    encrypted_apis: list[dict[str, Any]] = []
    page_status: int | None = None
    page_title = ""
    body_text_len = 0
    body_text = ""
    nav_error: str | None = None
    page1_jobs: list[dict[str, Any]] = []
    page2_jobs: list[dict[str, Any]] = []
    json_parse_hits: list[dict[str, Any]] = []
    declared_total: int | None = None
    page2_verified = False
    has_inline_description = False
    detail_probe_ok = False
    page_url_tpl, detail_url_tpl = build_mokahr_templates(entry_url)

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(cdp_url.strip().rstrip("/"), timeout=15000)
        try:
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            page = ctx.new_page()
            try:
                # Always inject read-only JSON.parse observer so even encrypted SPAs can be verified for JS-inject decryption!
                page.add_init_script(MOKA_OBSERVER_JS)

                def on_response(resp: Any) -> None:
                    try:
                        req = resp.request
                        if req.resource_type not in ("xhr", "fetch"):
                            return
                        ctype = (resp.headers or {}).get("content-type", "")
                        if "json" not in ctype.lower() and "text/plain" not in ctype.lower():
                            return
                        text = resp.text()
                        if not text or len(text) > 2_000_000:
                            return
                        data = json.loads(text)
                        req_hdrs = {
                            k: v
                            for k, v in (req.headers or {}).items()
                            if k.lower() in ("content-type", "accept", "referer", "origin", "use-http-status")
                        }
                        post_data = req.post_data if req.method.upper() == "POST" else None
                        items, total, items_path, total_path = _extract_list_candidates(data)
                        if items:
                            captured_apis.append(
                                {
                                    "url": resp.url,
                                    "method": req.method.upper(),
                                    "status": resp.status,
                                    "req_headers": req_hdrs,
                                    "post_data": post_data,
                                    "item_count": len(items),
                                    "declared_total": total,
                                    "items_path": items_path,
                                    "total_path": total_path,
                                    "sample_keys": list(items[0].keys())[:16],
                                    "sample_item": items[0],
                                    "is_encrypted": False,
                                }
                            )
                        else:
                            is_enc, enc_key = _is_encrypted_json_envelope(data)
                            if is_enc:
                                encrypted_apis.append(
                                    {
                                        "url": resp.url,
                                        "method": req.method.upper(),
                                        "status": resp.status,
                                        "req_headers": req_hdrs,
                                        "post_data": post_data,
                                        "encrypted_key": enc_key,
                                        "body_length": len(text),
                                        "resp_preview": text[:160],
                                        "is_encrypted": True,
                                    }
                                )
                    except Exception:
                        pass

                page.on("response", on_response)
                target_p1 = page_url_tpl.format(page=1, page_size=30) if is_mokahr else entry_url
                try:
                    resp = page.goto(target_p1, wait_until="domcontentloaded", timeout=25000)
                    page_status = resp.status if resp else None
                except Exception as exc:
                    nav_error = str(exc)

                if not nav_error:
                    if is_mokahr:
                        b1 = _wait_moka_batch(page, 0, timeout_sec=wait_sec)
                        if b1:
                            page1_jobs = b1.get("jobs") or []
                            declared_total = b1.get("total")
                            if page1_jobs:
                                has_inline_description = bool(
                                    page1_jobs[0].get("jobDescription") or page1_jobs[0].get("requirement")
                                )
                            if declared_total is None or declared_total > len(page1_jobs):
                                prev_n = page.evaluate("() => (window.__MOKA_LIST_BATCHES__ || []).length")
                                page.evaluate("(h) => { window.location.hash = h; }", "#/jobs?page=2&pageSize=30")
                                b2 = _wait_moka_batch(page, prev_n, timeout_sec=wait_sec)
                                if b2:
                                    page2_jobs = b2.get("jobs") or []
                                    ids1 = {str(j.get("id") or "") for j in page1_jobs if j.get("id")}
                                    ids2 = {str(j.get("id") or "") for j in page2_jobs if j.get("id")}
                                    page2_verified = bool(ids2) and not ids2.issubset(ids1)
                            else:
                                page2_verified = True

                            if page1_jobs and not has_inline_description and page1_jobs[0].get("id"):
                                jid = str(page1_jobs[0]["id"])
                                page.evaluate("(id) => { window.location.hash = '#/job/' + id; }", jid)
                                deadline = time.monotonic() + 8.0
                                while time.monotonic() < deadline:
                                    det = page.evaluate("(id) => (window.__MOKA_DETAILS__ || {})[id] || null", jid)
                                    if det:
                                        detail_probe_ok = True
                                        break
                                    time.sleep(0.25)
                    else:
                        deadline = time.monotonic() + wait_sec
                        while time.monotonic() < deadline:
                            has_job_api = any(not _is_metadata_api_url(a["url"]) for a in (captured_apis + encrypted_apis))
                            if has_job_api:
                                time.sleep(1.2)
                                break
                            time.sleep(0.4)

                    try:
                        json_parse_hits = page.evaluate("() => window.__JSON_PARSE_HITS__ || []")
                    except Exception:
                        json_parse_hits = []
                    try:
                        page_title = page.title()
                        body_text = page.inner_text("body")
                        body_text_len = len(body_text or "")
                    except Exception:
                        body_text = ""
            finally:
                try:
                    page.close()
                except Exception:
                    pass
        finally:
            try:
                browser.close()
            except Exception:
                pass

    diag = classify_http_response(page_status, body_text[:8000] if not nav_error else (nav_error or ""))
    sample_item = None
    first_ids: list[str] = []
    second_ids: list[str] = []
    best_items_count = 0

    if page1_jobs:
        best_items_count = len(page1_jobs)
        sample_item = page1_jobs[0]
        first_ids = [str(j.get("id")) for j in page1_jobs if j.get("id")]
        second_ids = [str(j.get("id")) for j in page2_jobs if j.get("id")]
    elif captured_apis:
        captured_apis.sort(key=lambda x: x["item_count"], reverse=True)
        top = captured_apis[0]
        best_items_count = top["item_count"]
        declared_total = top["declared_total"]
        sample_item = top["sample_item"]
    elif json_parse_hits:
        top_hit = max(json_parse_hits, key=lambda h: h.get("count", 0))
        best_items_count = int(top_hit.get("count") or 0)
        sample_item = top_hit.get("sample")

    unique_2pages = list(dict.fromkeys(first_ids + second_ids))
    blocked_signal = diag["category"] in (
        "human_verification",
        "risk_control",
        "access_denied",
        "ip_restricted",
        "authentication_required",
        "rate_limited",
    )
    js_inject_decrypt_verified = bool(encrypted_apis) and bool(page1_jobs or json_parse_hits)
    ok = (not nav_error) and (not blocked_signal) and (page_status != 405) and (best_items_count > 0)
    return {
        "ok": ok,
        "source_label": source_label,
        "browser": ver_info["browser"],
        "user_agent": ver_info.get("user_agent", ""),
        "entry_url": entry_url,
        "page_url_template": page_url_tpl if is_mokahr else entry_url,
        "detail_url_template": detail_url_tpl if is_mokahr else "",
        "page_status": page_status,
        "page_title": page_title,
        "body_text_len": body_text_len,
        "nav_error": nav_error,
        "diagnostic": diag,
        "captured_apis": captured_apis[:8],
        "encrypted_apis": encrypted_apis[:5],
        "js_inject_decrypt_verified": js_inject_decrypt_verified,
        "captured_item_count": best_items_count,
        "page2_item_count": len(page2_jobs),
        "page2_verified": page2_verified,
        "first_ids": first_ids[:5],
        "second_ids": second_ids[:5],
        "unique_2pages_count": len(unique_2pages),
        "declared_total": declared_total,
        "has_inline_description": has_inline_description,
        "detail_probe_ok": detail_probe_ok,
        "sample_item": sample_item,
        "mapping_hint": infer_job_mapping_from_sample(sample_item) if ok else {},
        "needs_local_browser": not ok,
    }


def run_full_downgrade_probe(
    entry_url: str,
    *,
    is_mokahr: bool = False,
    wait_sec: float = 12.0,
    proxy_url: str | None = None,
    existing_cdp_url: str | None = None,
    source_label: str = "cloud_headed_chrome",
    progress_cb: Any = None,
) -> dict[str, Any]:
    """High-capability probe followed by systematic downgrade tests: L0 HTTP (GET/POST) -> L2 Headless + JS inject -> L3 Headed."""
    def emit(msg: str) -> None:
        if callable(progress_cb):
            try:
                progress_cb(msg)
            except Exception:
                pass

    # Step 1: High-capability headed Google Chrome CDP + JS injection observer
    emit("正在通过有头 Google Chrome CDP 抓取 XHR 接口、验证翻页与字段结构...")
    try:
        cm = contextlib.nullcontext(existing_cdp_url) if existing_cdp_url else launch_chrome(proxy_url=proxy_url, headless=False)
        with cm as cdp_url:
            headed_res = probe_site_via_cdp(
                cdp_url,
                entry_url,
                is_mokahr=is_mokahr,
                wait_sec=wait_sec,
                source_label=source_label,
            )
    except Exception as exc:
        return {
            "ok": False,
            "source_label": source_label,
            "error": str(exc),
            "needs_local_browser": True,
            "downgrade_attempts": [],
        }

    if not headed_res.get("ok"):
        headed_res["downgrade_attempts"] = []
        return headed_res

    downgrade_attempts: list[dict[str, Any]] = []
    chosen_level = "L3_headed_chrome_js_inject" if headed_res.get("js_inject_decrypt_verified") or is_mokahr else "L3_headed_chrome_cdp"
    l0_success: dict[str, Any] | None = None
    l2_headless_res: dict[str, Any] | None = None

    # Step 2: L0 Direct HTTP Replay test on the highest-scored job-list API (never let tiny metadata beat real list!)
    enc_apis = headed_res.get("encrypted_apis") or []
    plain_apis = headed_res.get("captured_apis") or []
    all_cands = list(plain_apis) + list(enc_apis)
    all_cands.sort(key=_score_candidate_api, reverse=True)
    candidate_api = all_cands[0] if all_cands else None

    if candidate_api:
        emit(f"正在实测接口降级（L0 纯 HTTP {candidate_api['method']} 复放 {candidate_api['url'].split('?')[0]}）...")
        l0_try = verify_http_api_downgrade(candidate_api)
        downgrade_attempts.append(l0_try)
        if l0_try.get("ok"):
            l0_success = l0_try
            chosen_level = "L0"

    # Step 3: If L0 failed (e.g., encrypted response or WAF), ALWAYS test L2 Headless Google Chrome (--headless=new) + JS injection!
    if l0_success is None and not existing_cdp_url:
        emit("L0 纯 HTTP 不可直接明文复现，正在实测无头 Google Chrome（--headless=new + JS 注入解密）降级...")
        try:
            with launch_chrome(proxy_url=proxy_url, headless=True) as hl_cdp:
                hl_res = probe_site_via_cdp(
                    hl_cdp,
                    entry_url,
                    is_mokahr=is_mokahr,
                    wait_sec=wait_sec,
                    source_label="cloud_headless_chrome_new",
                )
        except Exception as exc:
            hl_res = {"ok": False, "error": str(exc), "page_status": None, "captured_item_count": 0, "page2_verified": False}

        hl_ok = bool(hl_res.get("ok")) and (bool(hl_res.get("page2_verified")) or not is_mokahr)
        downgrade_attempts.append(
            {
                "level": "L2_headless_chrome_js_inject",
                "ok": hl_ok,
                "browser": hl_res.get("browser"),
                "page_status": hl_res.get("page_status"),
                "page_title": hl_res.get("page_title"),
                "captured_item_count": hl_res.get("captured_item_count", 0),
                "page2_item_count": hl_res.get("page2_item_count", 0),
                "page2_verified": bool(hl_res.get("page2_verified")),
                "js_inject_decrypt_verified": bool(hl_res.get("js_inject_decrypt_verified")),
                "diagnostic": hl_res.get("diagnostic"),
                "reason": (
                    f"无头 Google Chrome (--headless=new) + JS 注入解密成功（首屏 {hl_res.get('captured_item_count')} 条，第 2 页 {hl_res.get('page2_item_count')} 条），可降级至 L2 无头运行。"
                    if hl_ok
                    else f"无头 Google Chrome (--headless=new) 访问失败：HTTP {hl_res.get('page_status')}（标题={hl_res.get('page_title')!r}，捕获={hl_res.get('captured_item_count', 0)} 条，诊断={(hl_res.get('diagnostic') or {}).get('category')}），无法降级至无头模式。"
                ),
            }
        )
        if hl_ok:
            l2_headless_res = hl_res
            chosen_level = "L2_headless_chrome_js_inject"

    # Record L3 JS-injection decrypt proof explicitly
    downgrade_attempts.append(
        {
            "level": "L3_headed_chrome_js_inject",
            "ok": True,
            "browser": headed_res.get("browser"),
            "js_inject_decrypt_verified": bool(headed_res.get("js_inject_decrypt_verified")),
            "captured_item_count": headed_res.get("captured_item_count", 0),
            "page2_item_count": headed_res.get("page2_item_count", 0),
            "page2_verified": bool(headed_res.get("page2_verified")),
            "reason": (
                f"有头 Google Chrome + 只读 JSON.parse JS 注入成功解密并捕获两页不重复记录（首屏 {headed_res.get('captured_item_count')} 条，第 2 页 {headed_res.get('page2_item_count')} 条，声明总数 {headed_res.get('declared_total')}）。"
                if headed_res.get("js_inject_decrypt_verified")
                else f"有头 Google Chrome 捕获记录 {headed_res.get('captured_item_count')} 条（第 2 页 {headed_res.get('page2_item_count')} 条）。"
            ),
        }
    )

    headed_res["downgrade_attempts"] = downgrade_attempts
    headed_res["chosen_level"] = chosen_level
    headed_res["l0_downgrade"] = l0_success
    headed_res["l2_headless_ok"] = l2_headless_res is not None
    return headed_res


def collect_mokahr_pages(
    *,
    page_url_template: str,
    page_size: int = 30,
    pages: list[int] | None = None,
    max_pages: int = 40,
    cdp_url: str | None = None,
    proxy_url: str | None = None,
    headless: bool = False,
    wait_batch_sec: float = 15.0,
    delay_sec: float = 0.35,
) -> dict[str, Any]:
    """Deterministic zero-LLM MokaHR collector using real Google Chrome CDP (L2 headless or L3 headed) + JS-inject observer."""
    from playwright.sync_api import sync_playwright

    cm = contextlib.nullcontext(cdp_url) if cdp_url else launch_chrome(proxy_url=proxy_url, headless=headless)
    page_results: list[dict[str, Any]] = []
    declared_total: int | None = None
    browser_ver = ""

    with cm as active_cdp:
        ver = verify_cdp_endpoint(active_cdp)
        browser_ver = ver["browser"]
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(active_cdp.strip().rstrip("/"), timeout=15000)
            try:
                ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                page = ctx.new_page()
                try:
                    page.add_init_script(MOKA_OBSERVER_JS)
                    target_pages = list(pages) if pages else list(range(1, max_pages + 1))
                    total_pages_limit = max_pages

                    for idx, page_num in enumerate(target_pages):
                        if pages is None and page_num > total_pages_limit:
                            break
                        t0 = time.monotonic()
                        prev_len = (
                            page.evaluate("() => (window.__MOKA_LIST_BATCHES__ || []).length")
                            if idx > 0
                            else 0
                        )
                        url = page_url_template.format(page=page_num, page_size=page_size)
                        if idx == 0:
                            page.goto(url, wait_until="domcontentloaded", timeout=30000)
                        else:
                            page.evaluate(
                                "(h) => { window.location.hash = h; }",
                                f"#/jobs?page={page_num}&pageSize={page_size}",
                            )
                        batch = _wait_moka_batch(page, prev_len, timeout_sec=wait_batch_sec)
                        dur_ms = int((time.monotonic() - t0) * 1000)
                        if not batch:
                            raise RuntimeError(f"MokaHR page {page_num} timeout waiting for jobs/v2 batch")

                        if declared_total is None and batch.get("total") is not None:
                            declared_total = int(batch["total"])
                            total_pages_limit = min(max_pages, max(1, math.ceil(declared_total / page_size)))

                        jobs = batch.get("jobs") or []
                        page_results.append(
                            {
                                "page": page_num,
                                "url": url,
                                "total": batch.get("total"),
                                "jobs": jobs,
                                "duration_ms": dur_ms,
                            }
                        )
                        if not jobs:
                            break
                        if pages is None and page_num >= total_pages_limit:
                            break
                        if delay_sec > 0:
                            time.sleep(delay_sec)
                finally:
                    try:
                        page.close()
                    except Exception:
                        pass
            finally:
                try:
                    browser.close()
                except Exception:
                    pass

    return {
        "browser": browser_ver,
        "headless": headless,
        "declared_total": declared_total,
        "pages": page_results,
    }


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
            pass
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
                pass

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
                            "pagination": {"mode": "offset_auto", "max_pages": 60},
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
            pass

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
                                pass
                            time.sleep(0.35)
                        try:
                            webcrypto_calls = page.evaluate("() => window.__WEBCRYPTO_CALLS__ || []")
                            script_urls = page.evaluate(
                                "() => Array.from(document.querySelectorAll('script[src]')).map(s => s.src).slice(0, 20)"
                            )
                        except Exception:
                            pass
                    finally:
                        try:
                            page.close()
                        except Exception:
                            pass
                finally:
                    try:
                        browser.close()
                    except Exception:
                        pass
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
