"""Chrome CDP runtime: browser discovery, page probing, MokaHR collection, and sub-module re-exports."""

from __future__ import annotations

import contextlib
import json
import logging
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
from urllib.parse import urlsplit

from .cdp_downgrade import (
    _VOLATILE_OR_SENSITIVE_X_HEADERS,
    _append_query_params,
    _apply_csrf_handshake,
    _filter_safe_replay_headers,
    _http_request_raw,
    _mutate_page2_request,
    _set_dotted_key,
    verify_http_api_downgrade,
)
from .cdp_js_trace import (
    JS_REVERSE_TRACE_JS,
    _CRYPTO_SIGNAL_PATTERNS,
    _extract_caller_from_stack,
    _fetch_script_snippet,
    analyze_ciphertext_payload,
    trace_js_decrypt_via_cdp,
)
from .cdp_mapping import (
    _DETAIL_REQUIRE_KEYS,
    _JOB_LIST_API_HINTS,
    _METADATA_API_HINTS,
    _SCHEMA_META_ARRAY_KEYS,
    _STRICT_METADATA_HINTS,
    _extract_list_candidates,
    _find_detail_require_path,
    _infer_scalar_type,
    _is_encrypted_json_envelope,
    _is_metadata_api_url,
    _read_dotted,
    _score_candidate_api,
    build_detail_config_from_capture,
    build_mokahr_templates,
    diff_page_requests,
    infer_generic_mapping_from_sample,
    infer_job_mapping_from_sample,
    infer_mapping_from_sample,
)
from .diagnostics import classify_http_response
from .utils import extract_html_table_rows, extract_item_id, extract_ssr_json_candidates, is_jsonp_text, parse_json_or_jsonp

logger = logging.getLogger(__name__)

__all__ = [
    "JS_REVERSE_TRACE_JS",
    "MOKA_OBSERVER_JS",
    "_CRYPTO_SIGNAL_PATTERNS",
    "_DETAIL_REQUIRE_KEYS",
    "_JOB_LIST_API_HINTS",
    "_METADATA_API_HINTS",
    "_SCHEMA_META_ARRAY_KEYS",
    "_STRICT_METADATA_HINTS",
    "_VOLATILE_OR_SENSITIVE_X_HEADERS",
    "_append_query_params",
    "_apply_csrf_handshake",
    "_extract_caller_from_stack",
    "_extract_list_candidates",
    "_fetch_script_snippet",
    "_filter_safe_replay_headers",
    "_find_detail_require_path",
    "_http_request_raw",
    "_infer_scalar_type",
    "_is_encrypted_json_envelope",
    "_is_metadata_api_url",
    "_mutate_page2_request",
    "_read_dotted",
    "_score_candidate_api",
    "_set_dotted_key",
    "analyze_ciphertext_payload",
    "build_detail_config_from_capture",
    "build_mokahr_templates",
    "collect_mokahr_pages",
    "diff_page_requests",
    "find_free_port",
    "find_google_chrome",
    "infer_generic_mapping_from_sample",
    "infer_job_mapping_from_sample",
    "infer_mapping_from_sample",
    "launch_chrome",
    "launch_headed_chrome",
    "probe_site_via_cdp",
    "run_full_downgrade_probe",
    "trace_js_decrypt_via_cdp",
    "verify_cdp_endpoint",
    "verify_http_api_downgrade",
]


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

def _wait_moka_batch(page: Any, prev_len: int, timeout_sec: float = 15.0) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            cur_len = page.evaluate("() => (window.__MOKA_LIST_BATCHES__ || []).length")
            if cur_len > prev_len:
                return page.evaluate("(i) => window.__MOKA_LIST_BATCHES__[i]", cur_len - 1)
        except Exception:
            logger.debug("cdp_runtime best-effort skipped near: %s", 'return page.evaluate("(i) => window.__MOKA_LIST_BATCHES__[i]', exc_info=True)
        time.sleep(0.25)
    return None


def _new_cdp_probe_state(entry_url: str, domain: str) -> dict[str, Any]:
    page_url_tpl, detail_url_tpl = build_mokahr_templates(entry_url)
    return {
        "domain": domain,
        "entry_url": entry_url,
        "page_url_tpl": page_url_tpl,
        "detail_url_tpl": detail_url_tpl,
        "captured_apis": [],
        "encrypted_apis": [],
        "observed_xhr": [],
        "observed_other": [],
        "ssr_candidates": [],
        "html_table_candidate": None,
        "page_html_snippet": "",
        "full_html": "",
        "csrf_events": [],
        "detail_candidates": [],
        "interactive_pag_meta": None,
        "detail_capture": None,
        "csrf_hints": {"endpoints": [], "cookies": []},
        "explored_nav_steps": [],
        "spa_page1_ids": [],
        "spa_page2_ids": [],
        "page_status": None,
        "page_title": "",
        "body_text_len": 0,
        "body_text": "",
        "nav_error": None,
        "page1_jobs": [],
        "page2_jobs": [],
        "json_parse_hits": [],
        "declared_total": None,
        "page2_verified": False,
        "has_inline_description": False,
        "detail_probe_ok": False,
        "popup_pages": [],
    }


def _install_cdp_listeners(ctx: Any, page: Any, state: dict[str, Any]) -> None:
    """Attach Playwright response and popup listeners capturing plaintext/encrypted/CSRF/detail XHRs."""
    obs_data_tokens = ("flash", "news", "newest", "api", "data", "list", "json", "feed", "quote", "stock", "job")
    domain = state["domain"]

    def on_response(resp: Any) -> None:
        try:
            req = resp.request
            rtype = req.resource_type
            ctype = ((resp.headers or {}).get("content-type") or "").lower()
            if rtype in ("xhr", "fetch"):
                if len(state["observed_xhr"]) < 80:
                    state["observed_xhr"].append({
                        "url": resp.url[:240], "method": req.method.upper(), "resource_type": rtype,
                        "status": resp.status, "content_type": ctype[:80],
                        "post_data_preview": (req.post_data or "")[:240] if req.method.upper() == "POST" else "",
                    })
            elif rtype in ("script", "document"):
                low_u = resp.url.lower()
                if len(state["observed_other"]) < 30 and (len(state["observed_other"]) < 15 or any(tok in low_u for tok in obs_data_tokens)):
                    state["observed_other"].append({
                        "url": resp.url[:240], "method": req.method.upper(), "resource_type": rtype,
                        "status": resp.status, "content_type": ctype[:80], "post_data_preview": "",
                    })
            if rtype not in ("xhr", "fetch", "script"):
                return
            if rtype == "script":
                if ctype and not any(k in ctype for k in ("javascript", "ecmascript", "json", "text/plain")):
                    return
            elif ctype and not any(k in ctype for k in ("json", "text/plain", "javascript")):
                return
            text = resp.text()
            if not text or len(text) > 2_000_000:
                return
            stripped = text.strip()
            if not stripped:
                return
            if stripped[0] not in "{[":
                is_jsonp_pre = "(" in stripped[:120] and (stripped.endswith(")") or stripped.endswith(");"))
                is_js_var_pre = bool(re.match(r"^(?:(?:var|let|const)\s+[A-Za-z_$][\w$]*|window\.[A-Za-z_$][\w$.]*)\s*=\s*[\[{]", stripped[:120])) and stripped.endswith(("]", "];", "}", "};"))
                if not (is_jsonp_pre or is_js_var_pre):
                    return
            elif rtype == "script":
                return

            data = parse_json_or_jsonp(stripped)
            is_jsonp_hit = is_jsonp_text(stripped)
            req_hdrs = _filter_safe_replay_headers(req.headers, include_csrf=True)
            post_data = req.post_data if req.method.upper() == "POST" else None
            low_url = resp.url.lower()
            if ("csrf" in low_url or "/auth/" in low_url) and isinstance(data, dict):
                tok_path = None
                if isinstance(data.get("data"), dict) and isinstance(data["data"].get("token"), str):
                    tok_path = "data.token"
                elif isinstance(data.get("data"), str) and 8 <= len(data["data"]) <= 256:
                    tok_path = "data"
                elif isinstance(data.get("token"), str):
                    tok_path = "token"
                if tok_path:
                    state["csrf_events"].append({
                        "endpoint": resp.url, "method": req.method.upper(), "token_path": tok_path,
                        "headers": _filter_safe_replay_headers(req.headers, include_csrf=False),
                    })
            items, total, items_path, total_path = _extract_list_candidates(data)
            if items:
                if domain != "recruitment":
                    _mh, _inf, cap_id_path = infer_generic_mapping_from_sample(items[0], items)
                else:
                    cap_id_path = infer_job_mapping_from_sample(items[0])["job_id"]["path"]
                cap_ids = [rid for it in items[:30] if (rid := extract_item_id(it, cap_id_path))]
                if domain == "recruitment" and not cap_ids:
                    _mh, _inf, cap_id_path = infer_generic_mapping_from_sample(items[0], items)
                    cap_ids = [rid for it in items[:30] if (rid := extract_item_id(it, cap_id_path))]
                state["captured_apis"].append({
                    "url": resp.url, "method": req.method.upper(), "status": resp.status,
                    "req_headers": req_hdrs, "post_data": post_data, "item_count": len(items),
                    "declared_total": total, "items_path": items_path, "total_path": total_path,
                    "sample_keys": list(items[0].keys())[:16], "sample_item": items[0],
                    "item_ids": cap_ids, "is_encrypted": False, "is_jsonp": is_jsonp_hit,
                })
            else:
                is_enc, enc_key = _is_encrypted_json_envelope(data)
                if is_enc:
                    state["encrypted_apis"].append({
                        "url": resp.url, "method": req.method.upper(), "status": resp.status,
                        "req_headers": req_hdrs, "post_data": post_data, "encrypted_key": enc_key,
                        "body_length": len(text), "resp_preview": text[:160], "is_encrypted": True,
                    })
            if isinstance(data, dict) and not _is_metadata_api_url(resp.url):
                rp, rv = _find_detail_require_path(data)
                if rp and rv and len(rv) >= 30:
                    state["detail_candidates"].append({
                        "url": resp.url, "method": req.method.upper(), "status": resp.status,
                        "req_headers": req_hdrs, "post_data": post_data, "require_path": rp, "require_len": len(rv),
                    })
        except Exception:
            logger.debug("cdp_runtime on_response best-effort skipped", exc_info=True)

    page.on("response", on_response)

    def _on_popup(new_p: Any) -> None:
        state["popup_pages"].append(new_p)
        try:
            new_p.on("response", on_response)
        except Exception:
            logger.debug("cdp_runtime popup listener skipped", exc_info=True)

    ctx.on("page", _on_popup)


def _explore_mokahr_page(page: Any, state: dict[str, Any], wait_sec: float) -> None:
    b1 = _wait_moka_batch(page, 0, timeout_sec=wait_sec)
    if not b1:
        return
    state["page1_jobs"] = b1.get("jobs") or []
    state["declared_total"] = b1.get("total")
    if state["page1_jobs"]:
        state["has_inline_description"] = bool(state["page1_jobs"][0].get("jobDescription") or state["page1_jobs"][0].get("requirement"))
    if state["declared_total"] is None or state["declared_total"] > len(state["page1_jobs"]):
        prev_n = page.evaluate("() => (window.__MOKA_LIST_BATCHES__ || []).length")
        page.evaluate("(h) => { window.location.hash = h; }", "#/jobs?page=2&pageSize=30")
        b2 = _wait_moka_batch(page, prev_n, timeout_sec=wait_sec)
        if b2:
            state["page2_jobs"] = b2.get("jobs") or []
            ids1 = {str(j.get("id") or "") for j in state["page1_jobs"] if j.get("id")}
            ids2 = {str(j.get("id") or "") for j in state["page2_jobs"] if j.get("id")}
            state["page2_verified"] = bool(ids2) and not ids2.issubset(ids1)
    else:
        state["page2_verified"] = True
    if state["page1_jobs"] and not state["has_inline_description"] and state["page1_jobs"][0].get("id"):
        jid = str(state["page1_jobs"][0]["id"])
        page.evaluate("(id) => { window.location.hash = '#/job/' + id; }", jid)
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if page.evaluate("(id) => (window.__MOKA_DETAILS__ || {})[id] || null", jid):
                state["detail_probe_ok"] = True
                break
            time.sleep(0.25)


def _explore_portal_navigation(active_page: Any, state: dict[str, Any]) -> Any:
    nav_priority = (
        ("社会招聘", 100), ("社招", 95), ("在招职位", 92), ("全部职位", 90), ("热招职位", 88),
        ("职位列表", 86), ("positions", 85), ("experienced hire", 84), ("social recruitment", 82),
        ("jobs", 78), ("校园招聘", 70), ("校招", 68), ("职位搜索", 65), ("招聘岗位", 64), ("search", 50),
    )
    for nav_step in range(2 if state["domain"] == "recruitment" else 0):
        if any(not _is_metadata_api_url(a["url"]) for a in (state["captured_apis"] + state["encrypted_apis"])):
            break
        try:
            clickables = active_page.evaluate(
                """() => {
                    const out = []; const seen = new Set();
                    for (const el of document.querySelectorAll('a,button,li,div,span,p,[role="button"],[role="menuitem"],[onclick]')) {
                        const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ');
                        if (!txt || txt.length < 2 || txt.length > 26 || el.children.length > 2 || seen.has(txt)) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width < 10 || r.height < 10) continue;
                        const cs = getComputedStyle(el);
                        if (el.tagName === 'A' || el.tagName === 'BUTTON' || cs.cursor === 'pointer' || el.hasAttribute('onclick') || el.getAttribute('role') === 'button') {
                            seen.add(txt); out.push({tag: el.tagName, text: txt, href: el.getAttribute('href') || ''});
                        }
                    }
                    return out.slice(0, 60);
                }"""
            )
        except Exception:
            clickables = []
        already_clicked = {st["text"] for st in state["explored_nav_steps"]}
        scored = []
        for item_el in clickables:
            t_raw = str(item_el.get("text") or "").strip()
            if not t_raw or t_raw in already_clicked:
                continue
            t_low = t_raw.lower()
            best_sc = max(((pts + 20 if t_low == kw else pts) for kw, pts in nav_priority if kw in t_low), default=0)
            if best_sc > 0:
                scored.append((best_sc, item_el))
        if not scored:
            break
        scored.sort(key=lambda pair: pair[0], reverse=True)
        chosen_nav = scored[0][1]
        nav_txt = str(chosen_nav["text"])
        url_before = active_page.url
        clicked_nav = False
        for exact_flag in (True, False):
            try:
                nloc = active_page.get_by_text(nav_txt, exact=exact_flag).first
                if nloc.count() > 0 and nloc.is_visible():
                    nloc.click(timeout=3000)
                    clicked_nav = True
                    break
            except Exception:
                continue
        if not clicked_nav:
            break
        nav_deadline = time.monotonic() + 7.5
        while time.monotonic() < nav_deadline:
            if any(not _is_metadata_api_url(a["url"]) for a in (state["captured_apis"] + state["encrypted_apis"])):
                time.sleep(1.5)
                break
            time.sleep(0.4)
        if state["popup_pages"]:
            active_page = state["popup_pages"][-1]
        state["explored_nav_steps"].append({
            "step": nav_step + 1, "text": nav_txt, "tag": chosen_nav.get("tag"),
            "url_before": url_before, "url_after": active_page.url,
            "job_apis_found": sum(1 for a in (state["captured_apis"] + state["encrypted_apis"]) if not _is_metadata_api_url(a["url"])),
        })
    return active_page


def _explore_spa_page2_and_detail(active_page: Any, state: dict[str, Any]) -> None:
    if not state["captured_apis"]:
        return
    for csel in ("#onetrust-accept-btn-handler", "button:has-text('Accept all')", "button:has-text('Accept Cookies')", "button:has-text('Accept All')", "button:has-text('同意')", "button:has-text('接受')"):
        try:
            cloc = active_page.locator(csel).first
            if cloc.count() > 0 and cloc.is_visible():
                cloc.click(timeout=1500)
                time.sleep(0.3)
                break
        except Exception:
            continue

    top_list = sorted(state["captured_apis"], key=_score_candidate_api, reverse=True)[0]
    top_path = urlsplit(top_list["url"]).path
    if state["domain"] != "recruitment":
        mh_p1, _inf, p1_id_field = infer_generic_mapping_from_sample(top_list["sample_item"])
        p1_title_field = (mh_p1.get("title") or {}).get("path", "")
        state["has_inline_description"] = True
    else:
        mh_p1 = infer_job_mapping_from_sample(top_list["sample_item"])
        p1_id_field, p1_title_field = mh_p1["job_id"]["path"], mh_p1["title"]["path"]
        state["has_inline_description"] = bool(_read_dotted(top_list["sample_item"], mh_p1["require"]["path"]))
    state["spa_page1_ids"] = list(top_list.get("item_ids") or [])

    try:
        active_page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
        time.sleep(0.5)
    except Exception:
        logger.debug("cdp_runtime scroll bottom skipped", exc_info=True)
    prev_api_len = len(state["captured_apis"])
    page2_selectors = [
        "button:has-text('下一页'):not([disabled])", "a:has-text('下一页')",
        "li.ant-pagination-next:not(.ant-pagination-disabled)", ".el-pagination .btn-next:not(:disabled)",
        ".atsx-pagination-next:not(.atsx-pagination-disabled)", "[aria-label*='next' i]:not([disabled])",
        "li.ant-pagination-item-2", ".el-pager li:text-is('2')", "button:text-is('2')", "a:text-is('2')",
    ]
    clicked_p2 = False
    for sel in page2_selectors:
        try:
            loc = active_page.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                loc.click(timeout=2500)
                clicked_p2 = True
                break
        except Exception:
            continue
    if clicked_p2:
        p2_deadline = time.monotonic() + 4.5
        p2_xhr = None
        while time.monotonic() < p2_deadline:
            for cand in state["captured_apis"][prev_api_len:]:
                if urlsplit(cand["url"]).path == top_path:
                    p2_xhr = cand
                    break
            if p2_xhr:
                break
            time.sleep(0.25)
        if p2_xhr:
            state["interactive_pag_meta"] = diff_page_requests(top_list, p2_xhr)
            state["spa_page2_ids"] = list(p2_xhr.get("item_ids") or [])
            if state["spa_page2_ids"] and not set(state["spa_page2_ids"]).issubset(set(state["spa_page1_ids"])):
                state["page2_verified"] = True
            elif _read_dotted(top_list.get("sample_item") or {}, p1_id_field) != _read_dotted(p2_xhr.get("sample_item") or {}, p1_id_field):
                state["page2_verified"] = True

    if state["has_inline_description"]:
        return
    try:
        active_page.evaluate("() => window.scrollTo(0, 0)")
        time.sleep(0.3)
    except Exception:
        logger.debug("cdp_runtime scroll top skipped", exc_info=True)
    prev_det_len = len(state["detail_candidates"])
    first_title = str(_read_dotted(top_list["sample_item"], p1_title_field) or "").strip()
    clicked_det = False
    if first_title:
        try:
            tloc = active_page.get_by_text(first_title[:18], exact=False).first
            if tloc.count() > 0 and tloc.is_visible():
                tloc.click(timeout=2500)
                clicked_det = True
        except Exception:
            logger.debug("cdp_runtime detail title click skipped", exc_info=True)
    if not clicked_det:
        for dsel in ("a[href*='jobDetail']", "a[href*='position']", "a[href*='detail']", "a[href*='job/']", "[class*='job-title']", "[class*='position-name']", "[class*='job-card']"):
            try:
                dloc = active_page.locator(dsel).first
                if dloc.count() > 0 and dloc.is_visible():
                    dloc.click(timeout=2500)
                    clicked_det = True
                    break
            except Exception:
                continue
    if clicked_det:
        det_deadline = time.monotonic() + 5.0
        while time.monotonic() < det_deadline:
            if len(state["detail_candidates"]) > prev_det_len:
                time.sleep(0.5)
                break
            time.sleep(0.25)
        new_dets = state["detail_candidates"][prev_det_len:] or state["detail_candidates"]
        if new_dets:
            sample_id = str(_read_dotted(top_list["sample_item"], p1_id_field) or "")
            id_matched = [d for d in new_dets if sample_id and (sample_id in d["url"] or sample_id in str(d.get("post_data") or ""))]
            state["detail_capture"] = max(id_matched or new_dets, key=lambda d: d.get("require_len", 0))
            state["detail_probe_ok"] = True
    elif state["detail_candidates"]:
        state["detail_capture"] = max(state["detail_candidates"], key=lambda d: d.get("require_len", 0))
        state["detail_probe_ok"] = True


def _finalize_cdp_probe_result(
    state: dict[str, Any],
    ver_info: dict[str, Any],
    *,
    is_mokahr: bool,
    source_label: str,
) -> dict[str, Any]:
    diag = classify_http_response(
        state["page_status"],
        state["body_text"][:16384] if not state["nav_error"] else (state["nav_error"] or ""),
        content_type="text/html" if not state["nav_error"] else "",
    )
    sample_item = None
    first_ids: list[str] = []
    second_ids: list[str] = []
    best_items_count = 0
    declared_total = state["declared_total"]
    page2_verified = state["page2_verified"]
    captured_apis = state["captured_apis"]

    if state["page1_jobs"]:
        best_items_count = len(state["page1_jobs"])
        sample_item = state["page1_jobs"][0]
        first_ids = [str(j.get("id")) for j in state["page1_jobs"] if j.get("id")]
        second_ids = [str(j.get("id")) for j in state["page2_jobs"] if j.get("id")]
    elif captured_apis:
        captured_apis.sort(key=_score_candidate_api, reverse=True)
        top = captured_apis[0]
        best_items_count, declared_total, sample_item = top["item_count"], top["declared_total"], top["sample_item"]
        first_ids = state["spa_page1_ids"] or list(top.get("item_ids") or [])
        second_ids = list(state["spa_page2_ids"])
        if not second_ids:
            top_p = urlsplit(top["url"]).path
            for other in captured_apis[1:]:
                if urlsplit(other["url"]).path == top_p:
                    o_ids = list(other.get("item_ids") or [])
                    if o_ids and not set(o_ids).issubset(set(first_ids)):
                        second_ids, page2_verified = o_ids, True
                        break
    elif state["json_parse_hits"]:
        top_hit = max(state["json_parse_hits"], key=lambda h: h.get("count", 0))
        best_items_count, sample_item = int(top_hit.get("count") or 0), top_hit.get("sample")
    elif state["full_html"]:
        for cand in extract_ssr_json_candidates(state["full_html"]):
            c_data = cand.get("data")
            if isinstance(c_data, dict):
                c_items, c_tot, c_ipath, c_tpath = _extract_list_candidates(c_data)
                if len(c_items) >= 2:
                    state["ssr_candidates"].append({
                        "selector": cand["selector"], "item_count": len(c_items), "declared_total": c_tot,
                        "items_path": c_ipath, "total_path": c_tpath, "sample_item": c_items[0],
                    })
        if state["ssr_candidates"]:
            state["ssr_candidates"].sort(key=lambda x: x["item_count"], reverse=True)
            top_ssr = state["ssr_candidates"][0]
            best_items_count, declared_total, sample_item = int(top_ssr["item_count"]), top_ssr["declared_total"], top_ssr["sample_item"]
        else:
            t_rows = extract_html_table_rows(state["full_html"])
            if len(t_rows) >= 2:
                state["html_table_candidate"] = {"item_count": len(t_rows), "sample_item": t_rows[0], "headers": list(t_rows[0].keys())}
                best_items_count, sample_item = len(t_rows), t_rows[0]

    unique_2pages = list(dict.fromkeys(first_ids + second_ids))
    blocked_signal = diag["category"] in ("human_verification", "risk_control", "access_denied", "ip_restricted", "authentication_required", "rate_limited")
    ok = (not state["nav_error"]) and (not blocked_signal) and (state["page_status"] != 405) and (best_items_count > 0)
    out_mapping_hint: dict[str, Any] = {}
    out_inferred_fields: dict[str, str] | None = None
    out_item_id_field: str | None = None
    if ok:
        inf = infer_mapping_from_sample(sample_item, None, domain=state["domain"])
        out_mapping_hint, out_inferred_fields, out_item_id_field = inf["mapping_hint"], inf["inferred_fields"], inf["id_field"]
    return {
        "ok": ok, "source_label": source_label, "browser": ver_info["browser"],
        "user_agent": ver_info.get("user_agent", ""), "entry_url": state["entry_url"],
        "page_url_template": state["page_url_tpl"] if is_mokahr else state["entry_url"],
        "detail_url_template": state["detail_url_tpl"] if is_mokahr else "",
        "page_status": state["page_status"], "page_title": state["page_title"],
        "body_text_len": state["body_text_len"], "nav_error": state["nav_error"], "diagnostic": diag,
        "explored_nav_steps": state["explored_nav_steps"], "captured_apis": captured_apis[:8],
        "encrypted_apis": state["encrypted_apis"][:5],
        "observed_requests": (state["observed_xhr"] + state["observed_other"])[:100],
        "ssr_candidates": state["ssr_candidates"][:5], "html_table_candidate": state["html_table_candidate"],
        "page_html_snippet": state["page_html_snippet"], "interactive_pag_meta": state["interactive_pag_meta"],
        "detail_capture": state["detail_capture"], "detail_candidates": state["detail_candidates"][:8],
        "csrf_hints": state["csrf_hints"],
        "js_inject_decrypt_verified": bool(state["encrypted_apis"]) and bool(state["page1_jobs"] or state["json_parse_hits"]),
        "captured_item_count": best_items_count,
        "page2_item_count": len(second_ids) if second_ids else len(state["page2_jobs"]),
        "page2_verified": page2_verified, "first_ids": first_ids[:5], "second_ids": second_ids[:5],
        "unique_2pages_count": len(unique_2pages), "declared_total": declared_total,
        "has_inline_description": state["has_inline_description"], "detail_probe_ok": state["detail_probe_ok"],
        "sample_item": sample_item, "item_id_field": out_item_id_field,
        "inferred_fields": out_inferred_fields, "mapping_hint": out_mapping_hint,
        "needs_local_browser": not ok,
    }


def probe_site_via_cdp(
    cdp_url: str,
    entry_url: str,
    *,
    is_mokahr: bool = False,
    wait_sec: float = 12.0,
    source_label: str = "cloud_headed_chrome",
    domain: str = "recruitment",
    exclude_endpoints: list[str] | None = None,
) -> dict[str, Any]:
    """Attach Playwright to real Google Chrome CDP, capture BOTH plaintext & encrypted XHRs, test JS-inject decrypt & page 2."""
    ver_info = verify_cdp_endpoint(cdp_url)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        return {"ok": False, "source_label": source_label, "browser": ver_info["browser"], "error": f"Playwright library not installed: {exc}", "needs_local_browser": True}

    state = _new_cdp_probe_state(entry_url, domain)
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(cdp_url.strip().rstrip("/"), timeout=15000)
        try:
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            page = ctx.new_page()
            try:
                page.add_init_script(MOKA_OBSERVER_JS)
                _install_cdp_listeners(ctx, page, state)
                target_p1 = state["page_url_tpl"].format(page=1, page_size=30) if is_mokahr else entry_url
                try:
                    resp = page.goto(target_p1, wait_until="domcontentloaded", timeout=25000)
                    state["page_status"] = resp.status if resp else None
                except Exception as exc:
                    state["nav_error"] = str(exc)

                if not state["nav_error"]:
                    if is_mokahr:
                        _explore_mokahr_page(page, state, wait_sec)
                    else:
                        deadline = time.monotonic() + wait_sec
                        while time.monotonic() < deadline:
                            if any(not _is_metadata_api_url(a["url"]) for a in (state["captured_apis"] + state["encrypted_apis"])):
                                time.sleep(1.5)
                                break
                            time.sleep(0.4)
                        active_page = _explore_portal_navigation(page, state)
                        _explore_spa_page2_and_detail(active_page, state)

                    try:
                        ck_names = list(dict.fromkeys(c.get("name") for c in ctx.cookies() if c.get("name")))
                        seen_csrf_hdr = next((hk for api_rec in state["captured_apis"] for hk in (api_rec.get("req_headers") or {}) if hk.lower() in ("x-csrf-token", "x-csrf", "x-xsrf-token")), None)
                        for ev in state["csrf_events"]:
                            if seen_csrf_hdr and not ev.get("header_name"):
                                ev["header_name"] = seen_csrf_hdr
                        state["csrf_hints"] = {"endpoints": state["csrf_events"][:5], "cookies": ck_names[:30]}
                    except Exception:
                        logger.debug("cdp_runtime csrf hints collection skipped", exc_info=True)
                    try:
                        state["json_parse_hits"] = page.evaluate("() => window.__JSON_PARSE_HITS__ || []")
                    except Exception:
                        state["json_parse_hits"] = []
                    try:
                        state["page_title"] = page.title()
                        state["body_text"] = page.inner_text("body")
                        state["body_text_len"] = len(state["body_text"] or "")
                        state["full_html"] = page.content() or ""
                        state["page_html_snippet"] = state["full_html"][:4000]
                    except Exception:
                        state["body_text"] = ""
            finally:
                for pp in state["popup_pages"]:
                    try:
                        pp.close()
                    except Exception:
                        logger.debug("cdp_runtime close skipped (pp.close())")
                try:
                    page.close()
                except Exception:
                    logger.debug("cdp_runtime close skipped (page.close())")
        finally:
            try:
                browser.close()
            except Exception:
                logger.debug("cdp_runtime close skipped (browser.close())")

    return _finalize_cdp_probe_result(state, ver_info, is_mokahr=is_mokahr, source_label=source_label)


def run_full_downgrade_probe(
    entry_url: str,
    *,
    is_mokahr: bool = False,
    wait_sec: float = 12.0,
    proxy_url: str | None = None,
    existing_cdp_url: str | None = None,
    source_label: str = "cloud_headed_chrome",
    progress_cb: Any = None,
    domain: str = "recruitment",
    exclude_endpoints: list[str] | None = None,
) -> dict[str, Any]:
    """High-capability probe followed by systematic downgrade tests: L0 HTTP (GET/POST) -> L2 Headless + JS inject -> L3 Headed."""
    def emit(msg: str) -> None:
        if callable(progress_cb):
            try:
                progress_cb(msg)
            except Exception:
                logger.debug("cdp_runtime best-effort skipped near: %s", 'progress_cb(msg)', exc_info=True)

    # Step 1: High-capability headed Google Chrome CDP + JS injection observer
    emit("正在通过有头 Google Chrome CDP 抓取 XHR/JSONP 接口、验证翻页与字段结构...")
    try:
        cm = contextlib.nullcontext(existing_cdp_url) if existing_cdp_url else launch_chrome(proxy_url=proxy_url, headless=False)
        with cm as cdp_url:
            headed_res = probe_site_via_cdp(
                cdp_url,
                entry_url,
                is_mokahr=is_mokahr,
                wait_sec=wait_sec,
                source_label=source_label,
                domain=domain,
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

    def _ep_norm(u: str) -> str:
        s = str(u or "").strip().lower().split("?", 1)[0].rstrip("/")
        return s

    excl_norms = {_ep_norm(x) for x in (exclude_endpoints or []) if _ep_norm(x)}

    def _is_excluded(api: dict[str, Any]) -> bool:
        if not excl_norms:
            return False
        au = _ep_norm(api.get("url") or "")
        ap = _ep_norm(urlsplit(str(api.get("url") or "")).path)
        for ex in excl_norms:
            if ex == au or (ap and ex == ap) or (ex.startswith("/") and ap.endswith(ex)):
                return True
        return False

    # Step 2: L0 Direct HTTP Replay test on the highest-scored non-excluded list APIs (try top 3)
    enc_apis = headed_res.get("encrypted_apis") or []
    plain_apis = headed_res.get("captured_apis") or []
    all_cands = [a for a in (list(plain_apis) + list(enc_apis)) if not _is_excluded(a)]
    all_cands.sort(key=_score_candidate_api, reverse=True)
    candidate_api = all_cands[0] if all_cands else None

    for cand in all_cands[:3]:
        emit(f"正在实测接口降级（L0/L1 纯 HTTP {cand['method']} 复放 {cand['url'].split('?')[0]}）...")
        l0_try = verify_http_api_downgrade(
            cand,
            entry_url=entry_url,
            interactive_pag_meta=headed_res.get("interactive_pag_meta"),
            detail_capture=headed_res.get("detail_capture"),
            detail_candidates=headed_res.get("detail_candidates"),
            csrf_hints=headed_res.get("csrf_hints"),
            proxy_url=proxy_url,
            domain=domain,
        )
        downgrade_attempts.append(l0_try)
        if l0_try.get("ok"):
            l0_success = l0_try
            chosen_level = l0_try.get("used_level", "L0")
            break

    # Step 2B: If no API captured, verify SSR embedded JSON or HTML <table> directly via L0 GET!
    if l0_success is None and not candidate_api:
        u_ent = urlsplit(entry_url)
        base_ent = f"{u_ent.scheme}://{u_ent.netloc}"
        ep_ent = u_ent.path + (f"?{u_ent.query}" if u_ent.query else "")
        if headed_res.get("ssr_candidates"):
            top_ssr = headed_res["ssr_candidates"][0]
            sn_ssr = infer_mapping_from_sample(top_ssr.get("sample_item"), None, domain=domain)
            ssr_sc = {
                "base_url": base_ent,
                "http_method": "GET",
                "first_page_format": "embedded_json",
                "selector": top_ssr["selector"],
                "page_endpoint": ep_ent or "/",
                "items_path": top_ssr.get("items_path") or "items",
                "total_path": top_ssr.get("total_path") or "total",
                "item_id_field": sn_ssr["id_field"],
                "details_required": False,
                "pagination": {"mode": "page", "pages": [1]},
                "retry_timeout": 1,
            }
            l0_success = {
                "level": "L0_ssr_embedded_json",
                "ok": True,
                "used_level": "L0",
                "page1_count": top_ssr["item_count"],
                "page2_count": 0,
                "declared_total": top_ssr.get("declared_total"),
                "item_id_field": sn_ssr["id_field"],
                "inferred_fields": sn_ssr["inferred_fields"],
                "sample_item": top_ssr.get("sample_item"),
                "mapping_hint": sn_ssr["mapping_hint"],
                "site_config": ssr_sc,
                "reason": f"从 SSR 内嵌状态 `{top_ssr['selector']}` 直接提取 {top_ssr['item_count']} 条记录，运行期零浏览器。",
            }
            downgrade_attempts.append(l0_success)
            chosen_level = "L0"
        elif headed_res.get("html_table_candidate"):
            top_tbl = headed_res["html_table_candidate"]
            sn_tbl = infer_mapping_from_sample(top_tbl.get("sample_item"), None, domain=domain)
            tbl_sc = {
                "base_url": base_ent,
                "http_method": "GET",
                "first_page_format": "html_table",
                "page_endpoint": ep_ent or "/",
                "items_path": "items",
                "total_path": "total",
                "item_id_field": sn_tbl["id_field"],
                "details_required": False,
                "pagination": {"mode": "page", "pages": [1]},
                "retry_timeout": 1,
            }
            l0_success = {
                "level": "L0_html_table",
                "ok": True,
                "used_level": "L0",
                "page1_count": top_tbl["item_count"],
                "page2_count": 0,
                "declared_total": None,
                "item_id_field": sn_tbl["id_field"],
                "inferred_fields": sn_tbl["inferred_fields"],
                "sample_item": top_tbl.get("sample_item"),
                "mapping_hint": sn_tbl["mapping_hint"],
                "site_config": tbl_sc,
                "reason": f"从 HTML `<table>` 直接提取 {top_tbl['item_count']} 行记录，运行期零浏览器。",
            }
            downgrade_attempts.append(l0_success)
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
                    domain=domain,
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
                        logger.debug("cdp_runtime close skipped (%s)", "page.close()")
            finally:
                try:
                    browser.close()
                except Exception:
                    logger.debug("cdp_runtime close skipped (%s)", "browser.close()")

    return {
        "browser": browser_ver,
        "headless": headless,
        "declared_total": declared_total,
        "pages": page_results,
    }
