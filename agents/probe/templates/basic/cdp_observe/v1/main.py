from __future__ import annotations
import os
from plain_data_layer.agents.cdp_helper import find_free_port, find_google_chrome


def find_local_chrome(explicit_path: str | None = None) -> str | None:
    """Locate official Google Chrome ONLY (excludes Chromium)."""
    return find_google_chrome(explicit_path)


def build_chrome_args(
    executable_path: str,
    port: int,
    *,
    headed: bool = True,
    incognito: bool = True,
    proxy_url: str | None = None,
    user_data_dir: str | None = None,
) -> list[str]:
    args = [
        executable_path,
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
    ]
    if incognito:
        args.append("--incognito")
    if not headed:
        args.append("--headless=new")
    if os.name != "nt":
        args.extend(["--no-sandbox", "--disable-dev-shm-usage"])
    if proxy_url:
        args.append(f"--proxy-server={proxy_url}")
    if user_data_dir:
        args.append(f"--user-data-dir={user_data_dir}")
    args.append("about:blank")
    return args
