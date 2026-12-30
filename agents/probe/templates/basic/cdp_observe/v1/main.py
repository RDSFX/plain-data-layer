from __future__ import annotations
import os
import shutil
import socket
from pathlib import Path


def find_local_chrome(explicit_path: str | None = None) -> str | None:
    if explicit_path and Path(explicit_path).exists():
        return explicit_path
    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env_key)
        if base:
            c = Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
            if c.exists():
                return str(c)
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome"):
        w = shutil.which(name)
        if w:
            return w
    return None


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def build_chrome_args(
    executable_path: str,
    port: int,
    *,
    headed: bool = False,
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
    if not headed:
        args.append("--headless=new")
    if proxy_url:
        args.append(f"--proxy-server={proxy_url}")
    if user_data_dir:
        args.append(f"--user-data-dir={user_data_dir}")
    args.append("about:blank")
    return args
