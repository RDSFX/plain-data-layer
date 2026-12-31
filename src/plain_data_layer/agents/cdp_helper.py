"""Real Google Chrome (NO Chromium) headed CDP probe & local incognito browser attach helper."""

from __future__ import annotations

from typing import Any

from ..runner.cdp_runtime import (
    MOKA_OBSERVER_JS,
    find_free_port,
    find_google_chrome,
    launch_chrome,
    launch_headed_chrome,
    probe_site_via_cdp,
    run_full_downgrade_probe,
    trace_js_decrypt_via_cdp,
    verify_cdp_endpoint,
    verify_http_api_downgrade,
)

__all__ = [
    "MOKA_OBSERVER_JS",
    "build_local_incognito_instructions",
    "find_free_port",
    "find_google_chrome",
    "launch_chrome",
    "probe_via_existing_cdp",
    "probe_with_cloud_headed_chrome",
    "run_full_downgrade_probe",
    "trace_js_decrypt_via_cdp",
    "verify_cdp_endpoint",
    "verify_http_api_downgrade",
]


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


def probe_via_existing_cdp(
    cdp_url: str,
    entry_url: str,
    *,
    is_mokahr: bool = False,
    wait_sec: float = 12.0,
    source_label: str = "cloud_headed_chrome",
    domain: str = "recruitment",
    field_hints: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return probe_site_via_cdp(
        cdp_url,
        entry_url,
        is_mokahr=is_mokahr,
        wait_sec=wait_sec,
        source_label=source_label,
        domain=domain,
        field_hints=field_hints,
    )


def probe_with_cloud_headed_chrome(
    entry_url: str,
    *,
    is_mokahr: bool = False,
    wait_sec: float = 12.0,
    proxy_url: str | None = None,
    domain: str = "recruitment",
    field_hints: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Launch real headed Google Chrome on DISPLAY=:99 (incognito + fresh temp profile), probe via CDP, then clean up."""
    try:
        with launch_headed_chrome(proxy_url=proxy_url) as cdp_url:
            return probe_site_via_cdp(
                cdp_url,
                entry_url,
                is_mokahr=is_mokahr,
                wait_sec=wait_sec,
                source_label="cloud_headed_chrome",
                domain=domain,
                field_hints=field_hints,
            )
    except Exception as exc:
        return {
            "ok": False,
            "source_label": "cloud_headed_chrome",
            "error": str(exc),
            "needs_local_browser": True,
        }
