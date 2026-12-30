"""Standalone real Google Chrome (NO Chromium) headed CDP runtime for probing and MokaHR collection."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Iterator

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
def launch_headed_chrome(proxy_url: str | None = None) -> Iterator[str]:
    """Launch real headed Google Chrome in incognito mode with fresh temp profile and yield CDP URL."""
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
        f"--user-data-dir={tmp_dir}",
    ]
    if os.name != "nt":
        args.extend(["--no-sandbox", "--disable-dev-shm-usage"])
    if proxy_url:
        args.append(f"--proxy-server={proxy_url}")
    args.append("about:blank")

    env = dict(os.environ)
    if os.name != "nt" and not env.get("DISPLAY"):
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
            raise RuntimeError(f"云端有头 Google Chrome 启动超时（DISPLAY={env.get('DISPLAY', '')}）。")
        yield cdp_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmp_dir, ignore_errors=True)


MOKA_OBSERVER_JS = """
(() => {
  window.__MOKA_LIST_BATCHES__ = [];
  window.__MOKA_DETAILS__ = {};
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


def _extract_list_candidates(payload: Any) -> tuple[list[dict[str, Any]], int | None]:
    if not isinstance(payload, dict):
        return [], None
    best_items: list[dict[str, Any]] = []
    declared_total: int | None = None

    def walk(obj: Any, depth: int = 0) -> None:
        nonlocal best_items, declared_total
        if depth > 4:
            return
        if isinstance(obj, dict):
            for tk in ("total", "Total", "count", "Count", "totalCount", "jobTotal"):
                v = obj.get(tk)
                if isinstance(v, int) and v >= 0 and declared_total is None:
                    declared_total = v
            for v in obj.values():
                walk(v, depth + 1)
        elif isinstance(obj, list) and len(obj) >= 2 and all(isinstance(x, dict) for x in obj[:3]):
            if len(obj) > len(best_items):
                best_items = obj

    walk(payload)
    return best_items, declared_total


def infer_job_mapping_from_sample(sample: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Infer clean field mapping directly from a probed real item sample."""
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
        return default

    id_key = pick(["id", "jobId", "PostId", "code", "Id"], "id")
    title_key = pick(["title", "RecruitPostName", "name", "jobTitle", "postName"], "title")
    loc_key = pick(["locations", "LocationName", "city", "cities", "workLocation", "location"], "locations")
    req_key = pick(
        ["jobDescription", "requirement", "Requirement", "Responsibility", "description", "summary", "content"],
        "jobDescription",
    )
    req_rule: dict[str, Any] = {"source": "list", "path": req_key}
    raw_req = sample.get(req_key)
    if isinstance(raw_req, str) and ("<" in raw_req and ">" in raw_req):
        req_rule["strip_html"] = True
    elif req_key == "jobDescription":
        req_rule["strip_html"] = True

    return {
        "job_id": {"source": "list", "path": id_key},
        "title": {"source": "list", "path": title_key},
        "cities": {"source": "list", "path": loc_key},
        "require": req_rule,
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
    """Attach Playwright to real Google Chrome CDP, capture page 1, and continue debugging page 2 + schema."""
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
    page_status: int | None = None
    page_title = ""
    body_text_len = 0
    body_text = ""
    nav_error: str | None = None
    page1_jobs: list[dict[str, Any]] = []
    page2_jobs: list[dict[str, Any]] = []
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
                if is_mokahr:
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
                        items, total = _extract_list_candidates(data)
                        if items:
                            captured_apis.append(
                                {
                                    "url": resp.url,
                                    "method": req.method,
                                    "status": resp.status,
                                    "item_count": len(items),
                                    "declared_total": total,
                                    "sample_keys": list(items[0].keys())[:16],
                                    "sample_item": items[0],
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
                            # Continue debugging: verify page 2 via hash route in the same SPA session!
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
                                page2_verified = True  # Single-page site

                            # If description was not inline, probe 1 detail hash route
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
                            if captured_apis:
                                break
                            time.sleep(0.4)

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

    unique_2pages = list(dict.fromkeys(first_ids + second_ids))
    blocked_signal = diag["category"] in (
        "human_verification",
        "risk_control",
        "access_denied",
        "ip_restricted",
        "authentication_required",
        "rate_limited",
    )
    ok = (not nav_error) and (not blocked_signal) and (best_items_count > 0)
    return {
        "ok": ok,
        "source_label": source_label,
        "browser": ver_info["browser"],
        "entry_url": entry_url,
        "page_url_template": page_url_tpl if is_mokahr else entry_url,
        "detail_url_template": detail_url_tpl if is_mokahr else "",
        "page_status": page_status,
        "page_title": page_title,
        "body_text_len": body_text_len,
        "nav_error": nav_error,
        "diagnostic": diag,
        "captured_apis": captured_apis[:5],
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


def collect_mokahr_pages(
    *,
    page_url_template: str,
    page_size: int = 30,
    pages: list[int] | None = None,
    max_pages: int = 40,
    cdp_url: str | None = None,
    proxy_url: str | None = None,
    wait_batch_sec: float = 15.0,
    delay_sec: float = 0.35,
) -> dict[str, Any]:
    """Deterministic zero-LLM MokaHR collector using real headed Google Chrome CDP."""
    from playwright.sync_api import sync_playwright

    cm = contextlib.nullcontext(cdp_url) if cdp_url else launch_headed_chrome(proxy_url=proxy_url)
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
        "declared_total": declared_total,
        "pages": page_results,
    }
