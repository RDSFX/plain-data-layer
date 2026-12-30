"""Real Google Chrome (NO Chromium) headed CDP probe & local incognito browser attach helper."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

from ..runner.diagnostics import classify_http_response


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
    """Check /json/version on a CDP HTTP endpoint."""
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


def build_local_incognito_instructions(
    target_url: str,
    *,
    cloud_host: str = "35.206.197.219",
    local_port: int = 9222,
    tunnel_port: int = 19222,
) -> dict[str, Any]:
    """Build explicit commands for the user to launch local Google Chrome in Incognito mode."""
    return {
        "target_url": target_url,
        "incognito_required": True,
        "local_port": local_port,
        "tunnel_port": tunnel_port,
        "default_cdp_url": f"http://127.0.0.1:{tunnel_port}",
        "commands": {
            "windows_powershell": (
                f'& "$env:ProgramFiles\\Google\\Chrome\\Application\\chrome.exe" '
                f'--incognito --remote-debugging-port={local_port} '
                f'--user-data-dir="$env:TEMP\\pdl-incognito-cdp" --no-first-run "about:blank"'
            ),
            "macos": (
                f'"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" '
                f'--incognito --remote-debugging-port={local_port} '
                f'--user-data-dir="/tmp/pdl-incognito-cdp" --no-first-run "about:blank"'
            ),
            "linux": (
                f'google-chrome-stable --incognito --remote-debugging-port={local_port} '
                f'--user-data-dir="/tmp/pdl-incognito-cdp" --no-first-run "about:blank"'
            ),
            "ssh_reverse_tunnel": f"ssh -N -R {tunnel_port}:127.0.0.1:{local_port} root@{cloud_host}",
        },
        "steps": [
            "1. 在本机执行上方对应系统的命令，以【无痕模式 --incognito】和独立临时配置目录启动真实 Google Chrome。",
            f"2. 在另一终端建立 SSH 反向隧道，将本机 {local_port} 端口映射到云端 127.0.0.1:{tunnel_port}（如本机直连云端可填实际可达的 CDP 地址）。",
            "3. 确认无痕窗口已就绪后，点击下方【已启动本地无痕 Chrome，继续探测】按钮。",
        ],
    }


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


def _extract_list_candidates(payload: Any) -> tuple[list[dict[str, Any]], int | None]:
    """Find the most likely record list & total count inside a captured JSON payload."""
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


def probe_via_existing_cdp(
    cdp_url: str,
    entry_url: str,
    *,
    is_mokahr: bool = False,
    wait_sec: float = 8.0,
    source_label: str = "cloud_headed_chrome",
) -> dict[str, Any]:
    """Attach Playwright to a running headed Google Chrome CDP endpoint and capture XHR/MokaHR/DOM evidence."""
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
    moka_batches: list[dict[str, Any]] = []
    nav_error: str | None = None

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
                        rtype = req.resource_type
                        if rtype not in ("xhr", "fetch"):
                            return
                        ctype = (resp.headers or {}).get("content-type", "")
                        if "json" not in ctype.lower() and "text/plain" not in ctype.lower():
                            return
                        st = resp.status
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
                                    "status": st,
                                    "item_count": len(items),
                                    "declared_total": total,
                                    "sample_keys": list(items[0].keys())[:12] if items else [],
                                    "sample_item": items[0] if items else None,
                                }
                            )
                    except Exception:
                        pass

                page.on("response", on_response)
                try:
                    resp = page.goto(entry_url, wait_until="domcontentloaded", timeout=25000)
                    page_status = resp.status if resp else None
                except Exception as exc:
                    nav_error = str(exc)

                if not nav_error:
                    deadline = time.monotonic() + wait_sec
                    while time.monotonic() < deadline:
                        if is_mokahr:
                            try:
                                moka_batches = page.evaluate("() => window.__MOKA_LIST_BATCHES__ || []")
                                if moka_batches:
                                    break
                            except Exception:
                                pass
                        elif captured_apis:
                            break
                        time.sleep(0.4)
                    try:
                        page_title = page.title()
                        body_text = page.inner_text("body")
                        body_text_len = len(body_text or "")
                    except Exception:
                        body_text = ""
                else:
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
    best_items_count = 0
    declared_total = None
    sample_item = None

    if moka_batches:
        b0 = moka_batches[0]
        jobs = b0.get("jobs") or []
        best_items_count = len(jobs)
        declared_total = b0.get("total")
        sample_item = jobs[0] if jobs else None
    elif captured_apis:
        captured_apis.sort(key=lambda x: x["item_count"], reverse=True)
        top = captured_apis[0]
        best_items_count = top["item_count"]
        declared_total = top["declared_total"]
        sample_item = top["sample_item"]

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
        "page_status": page_status,
        "page_title": page_title,
        "body_text_len": body_text_len,
        "nav_error": nav_error,
        "diagnostic": diag,
        "moka_batches_count": len(moka_batches),
        "captured_apis": captured_apis[:5],
        "captured_item_count": best_items_count,
        "declared_total": declared_total,
        "sample_item": sample_item,
        "needs_local_browser": not ok,
    }


def probe_with_cloud_headed_chrome(
    entry_url: str,
    *,
    is_mokahr: bool = False,
    wait_sec: float = 10.0,
    proxy_url: str | None = None,
) -> dict[str, Any]:
    """Launch real headed Google Chrome on DISPLAY=:99 (incognito + fresh temp profile), probe via CDP, then clean up."""
    chrome = find_google_chrome()
    if not chrome:
        return {
            "ok": False,
            "source_label": "cloud_headed_chrome",
            "error": "云主机未检测到真实 Google Chrome（google-chrome-stable）。",
            "needs_local_browser": True,
        }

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
        for _ in range(40):
            try:
                verify_cdp_endpoint(cdp_url, timeout=1.0)
                ready = True
                break
            except Exception:
                time.sleep(0.25)
        if not ready:
            return {
                "ok": False,
                "source_label": "cloud_headed_chrome",
                "error": f"云端有头 Google Chrome 启动超时（DISPLAY={env.get('DISPLAY', '')}）。",
                "needs_local_browser": True,
            }
        return probe_via_existing_cdp(cdp_url, entry_url, is_mokahr=is_mokahr, wait_sec=wait_sec, source_label="cloud_headed_chrome")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmp_dir, ignore_errors=True)
