"""
Minimalist Playwright + Local Chrome CDP Probe Toolkit for 0-collect.

Supports:
1. Launching local Chrome with --remote-debugging-port (headless or headed,
   optionally with a persistent --user-data-dir for human warmup).
2. Attaching via Playwright `connect_over_cdp` and opening raw CDP sessions
   (including newly opened tabs) to capture full XHR/Fetch traffic with
   `headers`, `postData`, and `responseBody`.
3. Sample-as-Oracle reverse lookup across captured API responses and DOM.
4. Optional click-through on the sample item (`--click-sample`) to probe
   detail page URLs & APIs, plus pagination probe (`--scrolls` / `--next-page`).
5. Tiered HTTP strip-replay test (`bare` -> `+captured_headers` -> `+cookies`)
   to pinpoint the lightest viable strategy (P1 static HTTP vs P2 cookie/header vs P3 JS inject).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import requests
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "0-dispatch"))
import dispatch_probe
from dispatch_runtime import (AccessBlocked, DispatchStopped, ManualReviewRequired, check_access,
                              check_navigation, prefer_stop, watch_browser_access)
from probe_evidence import TIERS, historical_baseline, match_body, ordering_evidence, recommend
from playwright.sync_api import Page, BrowserContext, TimeoutError as PlaywrightTimeout, sync_playwright


@dataclass
class CapturedRequest:
    request_id: str
    url: str
    method: str
    resource_type: str
    headers: dict[str, Any] = field(default_factory=dict)
    post_data: str | None = None
    status: int | None = None
    mime_type: str | None = None
    response_body: str | None = None
    phase: str = "initial"


def find_local_chrome(explicit_path: str | None = None) -> str | None:
    if explicit_path and Path(explicit_path).exists():
        return explicit_path

    candidates: list[str] = []
    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env_key)
        if base:
            candidates.append(str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"))

    for c in candidates:
        if Path(c).exists():
            return c

    which = shutil.which("chrome") or shutil.which("google-chrome")
    if which:
        return which

    # Windows registry fallback
    if os.name == "nt":
        try:
            import winreg

            for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    with winreg.OpenKey(
                        root, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
                    ) as key:
                        val, _ = winreg.QueryValueEx(key, None)
                        if val and Path(val).exists():
                            return val
                except OSError:
                    pass
        except ImportError:
            pass
    return None


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for_cdp(port: int, timeout: float = 15.0) -> str:
    deadline = time.time() + timeout
    url = f"http://127.0.0.1:{port}/json/version"
    while time.time() < deadline:
        try:
            with requests.Session() as local:
                local.trust_env = False
                r = local.get(url, timeout=1.0)
            if r.status_code == 200:
                return f"http://127.0.0.1:{port}"
        except requests.RequestException:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"CDP endpoint on port {port} did not become ready within {timeout}s")


def launch_cdp_browser(
    executable_path: str,
    port: int,
    headed: bool = False,
    user_data_dir: str | None = None,
    route=None,
) -> subprocess.Popen:
    args = [
        executable_path,
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        (route or dispatch_probe.current()).chrome_arg(),
    ]
    if not headed:
        args.append("--headless=new")
    if user_data_dir:
        Path(user_data_dir).mkdir(parents=True, exist_ok=True)
        args.append(f"--user-data-dir={user_data_dir}")
    # Keep browser startup independent of the new-tab page while CDP attaches.
    args.append("about:blank")
    return subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def terminate_cdp_browser(
    proc: subprocess.Popen | None,
    tmp_profile_dir: Path | None = None,
) -> None:
    """Cleanly terminate Chrome (and child processes on Windows) and remove temporary profile."""
    if proc is not None and proc.poll() is None:
        if sys.platform == "win32":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    encoding="utf-8",
                    timeout=8,
                    check=False,
                )
            except Exception:
                proc.terminate()
        else:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
    if tmp_profile_dir and tmp_profile_dir.exists():
        for attempt in range(4):
            shutil.rmtree(tmp_profile_dir, ignore_errors=True)
            if not tmp_profile_dir.exists():
                break
            time.sleep(0.25 * (attempt + 1))


def attach_cdp_network_listener(
    context: BrowserContext,
    page: Page,
    captured: dict[str, CapturedRequest],
    current_phase: dict[str, str],
) -> None:
    cdp = context.new_cdp_session(page)
    cdp.send("Network.enable")

    def on_request(params: dict[str, Any]) -> None:
        rtype = params.get("type", "")
        if rtype not in ("XHR", "Fetch"):
            return
        req = params.get("request", {})
        req_id = f"{id(page)}:{params['requestId']}"
        captured[req_id] = CapturedRequest(
            request_id=req_id,
            url=req.get("url", ""),
            method=req.get("method", "GET"),
            resource_type=rtype,
            headers=req.get("headers", {}),
            post_data=req.get("postData"),
            phase=current_phase["name"],
        )

    def on_response(params: dict[str, Any]) -> None:
        req_id = f"{id(page)}:{params.get('requestId')}"
        if req_id not in captured:
            return
        resp = params.get("response", {})
        captured[req_id].status = resp.get("status")
        captured[req_id].mime_type = resp.get("mimeType")

    def on_loading_finished(params: dict[str, Any]) -> None:
        raw_id = params.get("requestId")
        req_id = f"{id(page)}:{raw_id}"
        if req_id not in captured:
            return
        try:
            body_obj = cdp.send("Network.getResponseBody", {"requestId": raw_id})
            captured[req_id].response_body = body_obj.get("body")
        except Exception:
            pass

    cdp.on("Network.requestWillBeSent", on_request)
    cdp.on("Network.responseReceived", on_response)
    cdp.on("Network.loadingFinished", on_loading_finished)


def looks_like_encrypted_payload(body: str | None) -> bool:
    if not body or len(body) < 80:
        return False
    try:
        j = json.loads(body)
    except Exception:
        return False
    if not isinstance(j, dict):
        return False
    data_val = j.get("data")
    if isinstance(data_val, str) and len(data_val) >= 64 and " " not in data_val[:64]:
        return True
    return False


def attach_json_parse_observer(page: Page, sample_text: str | None) -> None:
    """
    P3 probe primitive + window.open capture:
    1. Read-only init hook on JSON.parse to observe plaintext objects decoded
       by the page's own frontend runtime (e.g. encrypted API payloads).
    2. Captures URLs passed to window.open(...) so SPA card clicks that open
       detail pages programmatically are reliably followed in headless mode.
    """
    sample_js = json.dumps(sample_text or "", ensure_ascii=False)
    page.add_init_script(
        f"""
        (() => {{
            const SAMPLE = {sample_js};
            window.__CDP_PROBE_PARSED__ = [];
            window.__CDP_PROBE_OPENED_URLS__ = [];
            const _origOpen = window.open;
            window.open = function(url, ...rest) {{
                try {{ if (url) window.__CDP_PROBE_OPENED_URLS__.push(String(url)); }} catch (e) {{}}
                return _origOpen ? _origOpen.call(this, url, ...rest) : null;
            }};
            const _origParse = JSON.parse;
            JSON.parse = function(text, reviver) {{
                const res = _origParse.call(this, text, reviver);
                try {{
                    if (SAMPLE && typeof text === 'string' && text.includes(SAMPLE)) {{
                        if (window.__CDP_PROBE_PARSED__.length < 20) {{
                            window.__CDP_PROBE_PARSED__.push({{
                                len: text.length,
                                top_keys: res && typeof res === 'object' ? Object.keys(res).slice(0, 20) : null,
                                data_keys: res && res.data && typeof res.data === 'object' && !Array.isArray(res.data)
                                    ? Object.keys(res.data).slice(0, 20) : null,
                                preview: text.slice(0, 1200)
                            }});
                        }}
                    }}
                }} catch (e) {{}}
                return res;
            }};
        }})();
        """
    )


def summarize_json_body(body: str) -> dict[str, Any]:
    try:
        j = json.loads(body)
    except Exception:
        return {"non_json_len": len(body)}
    if isinstance(j, list):
        return {"type": "list", "len": len(j)}
    if not isinstance(j, dict):
        return {"type": type(j).__name__}
    summary: dict[str, Any] = {"keys": list(j.keys())[:15]}
    for k in ("code", "Code", "status", "success", "total", "Total", "count", "Count"):
        if k in j:
            summary[k] = j[k]
    for data_key in ("data", "Data", "jobs", "list", "items"):
        val = j.get(data_key)
        if isinstance(val, list):
            summary[f"{data_key}_len"] = len(val)
            if val and isinstance(val[0], dict):
                summary[f"{data_key}_0_keys"] = list(val[0].keys())[:20]
        elif isinstance(val, dict):
            summary[f"{data_key}_keys"] = list(val.keys())[:20]
            for sub in ("jobs", "list", "items", "records", "data"):
                sv = val.get(sub)
                if isinstance(sv, list):
                    summary[f"{data_key}.{sub}_len"] = len(sv)
                    if sv and isinstance(sv[0], dict):
                        summary[f"{data_key}.{sub}_0_keys"] = list(sv[0].keys())[:20]
    return summary


def _static_headers(headers):
    return {
        k: v for k, v in headers.items()
        if k.lower() not in ("cookie", "content-length", "host", "authorization", "proxy-authorization")
        and not any(tag in k.lower() for tag in ("token", "csrf", "xsrf", "sign", "key", "secret", "auth"))
    }


def _strip_headers(rec, cookie_header):
    bare = {"Accept": "application/json"}
    if rec.method == "POST":
        bare["Content-Type"] = "application/json"
    static = _static_headers(rec.headers)
    csrf = {k: v for k, v in rec.headers.items() if "csrf" in k.lower() or "xsrf" in k.lower()}
    session = {**static, **csrf}
    if cookie_header:
        session["Cookie"] = cookie_header
    return bare, static if static and static != bare else None, session if session != static else None


def _replay_list(rec, headers, sample_text):
    options = {"headers": headers, "timeout": 15}
    if rec.method == "POST" and rec.post_data:
        options["data"] = rec.post_data.encode("utf-8")
    resp = dispatch_probe.replay(rec.method, rec.url, **options)
    body = resp.text
    matched, list_matched = match_body(body, sample_text)
    return {
        "status": resp.status_code,
        "sample_matched": matched,
        "list_sample_matched": list_matched,
        "summary": summarize_json_body(body),
        "pagination_evidence": ordering_evidence(getattr(rec, "response_body", None), body, sample_text),
        "body_len": len(body),
    }


def _candidate_mismatch(exc):
    return (isinstance(exc, DispatchStopped) and not isinstance(exc, ManualReviewRequired)
            and exc.status in (404, 405, 410))


def probe_list_replays(candidates, sample_text, cookies_by_url):
    """Try all bare lists before any static headers, then normal session state."""
    tests = {}
    eligible = {}
    for rec in candidates:
        key = (rec.method, rec.url, rec.post_data)
        if key not in eligible:
            eligible[key] = (rec, _strip_headers(rec, cookies_by_url.get(rec.url)))
    for index, tier in enumerate(TIERS):
        for key, (rec, headers) in eligible.items():
            test = tests.setdefault(key, {"phase": rec.phase, "method": rec.method,
                                          "url": rec.url, "post_data": rec.post_data})
            if "error" in test or headers[index] is None:
                continue
            try:
                result = _replay_list(rec, headers[index], sample_text)
            except DispatchStopped as exc:
                if _candidate_mismatch(exc):
                    test["error"] = f"HTTP {exc.status}"
                    continue  # Exclude this request only, without repeating it.
                return list(tests.values()), stop_reason(exc, "http_replay")
            except requests.RequestException as exc:
                test["error"] = type(exc).__name__
                continue
            test[tier] = result
            if result["status"] == 200 and result["list_sample_matched"]:
                return list(tests.values()), None
    return list(tests.values()), None


def run_cdp_probe(*args, source_id=None, node=None, **kwargs):
    return dispatch_probe.choose(lambda: _probe_once(*args, **kwargs), source_id, node)


def _probe_once(
    target_url: str,
    sample_text: str | None = None,
    scroll_batches: int = 0,
    try_next_page: bool = False,
    click_sample: bool = False,
    headed: bool = False,
    chrome_path: str | None = None,
    user_data_dir: str | None = None,
    wait_seconds: float = 4.0,
) -> dict[str, Any]:
    port = find_free_port()
    proc: subprocess.Popen | None = None
    captured: dict[str, CapturedRequest] = {}
    current_phase = {"name": "initial"}
    detail_info: dict[str, Any] = {}
    cookies_by_url = {}
    initial_checked = False
    stop = None
    next_page_result = None
    static_document = {"sample_matched": False}

    tmp_profile_dir: Path | None = None
    if not user_data_dir:
        tmp_profile_dir = (Path(".data") / "_cdp_tmp_profile" / str(port)).resolve()

    with sync_playwright() as p:
        local_chrome = find_local_chrome(chrome_path)
        exe = local_chrome or p.chromium.executable_path
        browser_source = "local_chrome" if local_chrome else "playwright_chromium"
        proc = launch_cdp_browser(
            exe,
            port,
            headed=headed,
            user_data_dir=user_data_dir or str(tmp_profile_dir),
        )
        try:
            cdp_url = wait_for_cdp(port)
            browser = p.chromium.connect_over_cdp(cdp_url)
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.pages[0] if context.pages else context.new_page()

            access_stop = None

            def record_stop(exc):
                nonlocal access_stop
                access_stop = prefer_stop(access_stop, exc)

            def check_page(active):
                # Calling title also drains delivered browser events before the next action.
                title = active.title()
                scan_access()
                check_access(title, active.url)
                if access_stop:
                    raise access_stop

            scan_access = watch_browser_access(context, record_stop)
            attach_cdp_network_listener(context, page, captured, current_phase)
            if sample_text:
                attach_json_parse_observer(page, sample_text)

            def on_new_page(new_p: Page) -> None:
                try:
                    attach_cdp_network_listener(context, new_p, captured, current_phase)
                    if sample_text:
                        attach_json_parse_observer(new_p, sample_text)
                except Exception:
                    pass

            context.on("page", on_new_page)

            try:
                first = page.goto(target_url, wait_until="domcontentloaded", timeout=35000)
            except Exception as exc:
                if any(code in str(exc) for code in ("net::ERR_NAME_NOT_RESOLVED", "net::ERR_ADDRESS_UNREACHABLE",
                                                     "net::ERR_CONNECTION_REFUSED", "net::ERR_PROXY_CONNECTION_FAILED")):
                    raise dispatch_probe.InitialConnectionFailure() from None
                raise
            check_navigation(first, page, "Probe navigation")
            check_page(page)
            if sample_text:
                try:
                    page.get_by_text(sample_text, exact=False).first.wait_for(state="visible", timeout=15000)
                except Exception:
                    pass
            time.sleep(wait_seconds)

            check_page(page)
            page_title = page.title()
            final_url = page.url
            sample_visible_in_dom = False
            js_observer_hits: list[dict[str, Any]] = []
            if sample_text:
                try:
                    sample_visible_in_dom = sample_text in page.inner_text("body")
                except Exception:
                    sample_visible_in_dom = False
                try:
                    js_observer_hits = page.evaluate("() => window.__CDP_PROBE_PARSED__ || []")
                except Exception:
                    js_observer_hits = []

            if sample_text and first is not None:
                try:
                    static_document["sample_matched"] = sample_text in first.text()
                except Exception:
                    pass  # The browser may have evicted the original document.
            initial_checked = True

            # Optional scroll pagination
            for idx in range(scroll_batches):
                current_phase["name"] = f"scroll_{idx + 1}"
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                time.sleep(2.5)
                check_page(page)

            # Optional numbered next-page button probe
            if try_next_page:
                current_phase["name"] = "next_page"
                clicked = False
                for selector in (
                    "li.ant-pagination-next:not(.ant-pagination-disabled)",
                    "button.btn-next:not(:disabled)",
                    "a:has-text('下一页')",
                    "button:has-text('下一页')",
                    "li:has-text('2')",
                    "[class*='pagination'] [class*='next']",
                ):
                    loc = page.locator(selector).first
                    try:
                        if loc.is_visible(timeout=800):
                            loc.click(timeout=3000)
                            clicked = True
                            next_page_result = {"clicked_selector": selector}
                            time.sleep(3.0)
                            break
                    except Exception:
                        continue
                if not clicked:
                    next_page_result = {"clicked_selector": None}
                else:
                    check_page(page)
                    # Navigate back to page 1 before clicking sample if needed
                    if click_sample:
                        current_phase["name"] = "back_to_page1"
                        back = page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                        check_navigation(back, page, "Probe navigation")
                        if sample_text:
                            try:
                                page.get_by_text(sample_text, exact=False).first.wait_for(state="visible", timeout=10000)
                            except Exception:
                                pass
                        time.sleep(2.5)

            check_page(page)
            # Optional click sample to open detail page
            if click_sample and sample_text:
                current_phase["name"] = "detail_click"
                before_pages = list(context.pages)
                before_url = page.url
                loc = page.get_by_text(sample_text, exact=False).first
                try:
                    if loc.is_visible(timeout=5000):
                        anchor_href = None
                        try:
                            anchor_href = loc.evaluate(
                                """el => {
                                    let cur = el;
                                    while (cur && cur !== document.body) {
                                        if (cur.tagName === 'A' && cur.getAttribute('href')) {
                                            return cur.getAttribute('href');
                                        }
                                        cur = cur.parentElement;
                                    }
                                    return null;
                                }"""
                            )
                        except Exception:
                            pass
                        loc.click(timeout=5000)
                        time.sleep(4.0)
                        check_page(page)
                        after_pages = list(context.pages)
                        opened_urls = []
                        try:
                            opened_urls = page.evaluate("() => window.__CDP_PROBE_OPENED_URLS__ || []")
                        except Exception:
                            pass
                        if len(after_pages) > len(before_pages):
                            detail_page = [pg for pg in after_pages if pg not in before_pages][0]
                        elif page.url == before_url and (opened_urls or anchor_href):
                            from urllib.parse import urljoin

                            raw_target = opened_urls[-1] if opened_urls else anchor_href
                            follow_url = urljoin(before_url, raw_target)
                            followed = page.goto(follow_url, wait_until="domcontentloaded", timeout=25000)
                            check_navigation(followed, page, "Probe detail navigation")
                            detail_page = page
                        else:
                            detail_page = page
                        try:
                            detail_page.wait_for_load_state("domcontentloaded", timeout=10000)
                        except Exception:
                            pass
                        time.sleep(3.0)
                        check_page(detail_page)
                        detail_text = detail_page.inner_text("body")
                        detail_info = {
                            "clicked": True,
                            "opened_new_tab": detail_page is not page,
                            "before_url": before_url,
                            "detail_url": detail_page.url,
                            "detail_title": detail_page.title(),
                            "detail_text_preview": detail_text[:1500],
                        }
                    else:
                        detail_info = {"clicked": False, "reason": "sample text not visible on page"}
                except (DispatchStopped, PlaywrightTimeout):
                    raise
                except Exception as exc:
                    detail_info = {"clicked": False, "error": type(exc).__name__}

            check_page(page)
            # Keep cookies in memory and scoped to the URL the browser would send them to.
            for url in {r.url for r in captured.values() if r.phase == "initial" and r.status == 200}:
                try:
                    cookies_by_url[url] = "; ".join(f"{c['name']}={c['value']}" for c in context.cookies(url))
                except Exception:
                    continue  # Missing optional session state does not invalidate bare HTTP evidence.
            browser.close()
            scan_access()
            if access_stop:
                raise access_stop
        except (DispatchStopped, PlaywrightTimeout) as exc:
            if not initial_checked:
                raise
            if _candidate_mismatch(exc):
                # A missing optional page never invalidates an already captured list.
                failure = {"error": f"HTTP {exc.status}", "phase": current_phase["name"]}
                if current_phase["name"] == "detail_click":
                    detail_info = failure
                else:
                    next_page_result = failure
            else:
                stop = stop_reason(exc, current_phase["name"])
        finally:
            terminate_cdp_browser(proc, tmp_profile_dir)

    records = list(captured.values())
    matches = {r.request_id: match_body(r.response_body, sample_text) for r in records}
    strip_tests = []
    if not stop:
        # Detail hits, second pages and echoed search terms cannot establish a list strategy.
        candidates = [r for r in records if r.phase == "initial" and r.status == 200
                      and r.method in ("GET", "POST") and matches[r.request_id][1]]
        strip_tests, stop = probe_list_replays(candidates, sample_text, cookies_by_url)

    report = {
        "browser_source": browser_source,
        "headed": headed,
        "browser_executable": exe,
        "target_url": target_url,
        "final_url": final_url,
        "page_title": page_title,
        "sample_text": sample_text,
        "sample_visible_in_dom": sample_visible_in_dom,
        "static_document": static_document,
        "total_xhr_fetch": len(records),
        "sample_hit_urls": sorted({r.url for r in records if matches[r.request_id][0]}),
        "encrypted_api_urls": sorted({r.url for r in records if looks_like_encrypted_payload(r.response_body)}),
        "js_observer_hits": js_observer_hits,
        "next_page_probe": next_page_result,
        "detail_probe": detail_info,
        "requests": [
            {
                "phase": r.phase,
                "method": r.method,
                "url": r.url,
                "status": r.status,
                "mime_type": r.mime_type,
                "headers": {k: v for k, v in _static_headers(r.headers).items()
                            if k.lower() in ("referer", "user-agent", "website-path", "portal-channel",
                                             "portal-platform", "accept", "content-type")
                            or k.lower().startswith("x-")},
                "csrf_header_name": next((k for k in r.headers if "csrf" in k.lower() or "xsrf" in k.lower()), None),
                "post_data": r.post_data,
                "sample_matched": matches[r.request_id][0],
                "list_sample_matched": matches[r.request_id][1],
                "response_summary": summarize_json_body(r.response_body) if r.response_body else None,
                "response_preview": (r.response_body[:800] if r.response_body and not stop else None),
            }
            for r in records
        ],
        "strip_tests": strip_tests,
    }
    strategy, reason = recommend(report)
    if (not stop and not strategy.startswith(("P1:", "P2:"))
            and static_document["sample_matched"] and sample_visible_in_dom):
        try:
            doc = dispatch_probe.replay("GET", target_url, timeout=15)
            static_document.update(status=doc.status_code, http_sample_matched=(
                doc.status_code == 200 and sample_text in doc.text))
            strategy, reason = recommend(report)
        except DispatchStopped as exc:
            if _candidate_mismatch(exc):
                static_document.update(status=exc.status, http_sample_matched=False)
            else:
                stop = stop_reason(exc, "static_document")
        except requests.RequestException as exc:
            static_document["error"] = type(exc).__name__

    report.update(recommended_strategy=strategy, strategy_reason=reason,
                  probe_outcome="verified" if strategy != "undetermined" else "unresolved")
    if stop:
        report.update(probe_stop=stop, probe_outcome="stopped",
                      requires_human_warmup=stop["kind"] == "human_check")
    return report


def stop_reason(exc, phase):
    """Do not persist exception bodies, tokens, trace IDs or a guessed P6."""
    status = getattr(exc, "status", None)
    if isinstance(exc, AccessBlocked):
        kind = "access_denied"
    elif isinstance(exc, ManualReviewRequired):
        kind = "human_check"
    elif status in (401, 403):
        kind = "access_denied"
    elif status in (429, 503):
        kind = "rate_limit"
    elif isinstance(exc, PlaywrightTimeout) or "timed out" in str(exc).lower():
        kind = "timeout"
    elif isinstance(exc, ConnectionError):
        kind = "unreachable"
    else:
        kind = "http_error"
    return {"phase": phase, "kind": kind, "http_status": status}


def main() -> int:
    parser = argparse.ArgumentParser(description="Local Chrome CDP probe + tiered HTTP strip tester")
    parser.add_argument("--url", required=True, help="Target webpage URL")
    parser.add_argument("--sample", default=None, help="Sample text anchor for reverse lookup")
    parser.add_argument("--scrolls", type=int, default=0, help="Number of scroll batches to trigger")
    parser.add_argument("--next-page", action="store_true", help="Try clicking numbered next-page button")
    parser.add_argument("--click-sample", action="store_true", help="Click sample item to probe detail page")
    parser.add_argument("--headed", action="store_true", help="Launch visible headed browser")
    parser.add_argument("--chrome-path", default=None, help="Explicit path to local chrome.exe")
    parser.add_argument("--user-data-dir", default=None, help="Persistent browser profile dir (for warmup)")
    parser.add_argument("--out", default=None, help="Optional JSON output file path")
    parser.add_argument("--source", help="Source ID for dispatch draft and existing policy")
    parser.add_argument("--node", help="Pin probe to one registered proxy")
    args = parser.parse_args()
    sid = args.source
    if not sid and args.out and Path(args.out).name == "_probe_report.json" and Path(args.out).parent.parent.name == "0-raw":
        sid = Path(args.out).parent.name

    if sid:
        sid = dispatch_probe.validate_source_id(sid)
    try:
        result = run_cdp_probe(
            target_url=args.url, source_id=sid, node=args.node, sample_text=args.sample,
            scroll_batches=args.scrolls, try_next_page=args.next_page, click_sample=args.click_sample,
            headed=args.headed, chrome_path=args.chrome_path, user_data_dir=args.user_data_dir,
        )
    except (DispatchStopped, PlaywrightTimeout, ConnectionError) as exc:
        stop = stop_reason(exc, "initial")
        result = {"probe_outcome": "stopped", "probe_stop": stop, "headed": args.headed,
                  "sample_text": args.sample, "recommended_strategy": "undetermined",
                  "strategy_reason": "初始导航未完成，仅此路径未通过。核对历史基线和独立证据。",
                  "requires_human_warmup": stop["kind"] == "human_check"}
    if sid:
        result["source_id"] = sid
        result["probe_id"] = uuid4().hex
        if result.get("probe_outcome") != "verified":
            result["historical_baseline"] = historical_baseline(dispatch_probe.ROOT, sid)
    output_str = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(output_str, encoding="utf-8")
        if sid and result.get("probe_outcome") == "verified":
            dispatch_probe.draft(out_path, sid, result)
        print(f"Probe report saved to: {out_path} ({result['probe_outcome']}, {result['recommended_strategy']})")
        if result.get("probe_stop"):
            print("Probe stopped:", result["probe_stop"], "Historical baseline:", result.get("historical_baseline"))
    else:
        print(output_str)
    return 1 if result.get("probe_stop") else 0


if __name__ == "__main__":
    raise SystemExit(main())
