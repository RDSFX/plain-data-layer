"""Lightweight sing-box URL importer (VLESS REALITY/TLS) and chained proxy (detour) manager (B2)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID

from ..runner.utils import utc_now_iso


def parse_vless_uri(link: str) -> tuple[str, dict[str, Any]]:
    """Parse a VLESS URI (REALITY or TLS, TCP/raw) into (label, sing-box outbound dict)."""
    cleaned = link.strip().replace("vless\\://", "vless://", 1)
    u = urlsplit(cleaned)
    if u.scheme.lower() != "vless" or not u.hostname or not u.port or u.password:
        raise ValueError("仅支持标准 vless:// 链接（须含 UUID、主机与端口）。")

    q_raw = parse_qs(u.query, keep_blank_values=True, strict_parsing=False)
    if any(len(v) != 1 for v in q_raw.values()):
        raise ValueError("VLESS 参数包含重复键。")
    q = {k: v[0] for k, v in q_raw.items()}

    sec = q.get("security", "none").lower()
    net_type = q.get("type", "tcp").lower()
    enc = q.get("encryption", "none").lower()
    hdr_type = q.get("headerType", "none").lower()
    flow = q.get("flow", "")

    if net_type not in ("tcp", "raw"):
        raise ValueError(f"暂不支持的传输类型 type={net_type}（仅支持 tcp/raw）。")
    if enc != "none" or hdr_type != "none":
        raise ValueError("不支持的 VLESS encryption 或 headerType 参数。")
    if flow not in ("", "xtls-rprx-vision"):
        raise ValueError(f"不支持的 flow={flow}。")

    uid = str(UUID(unquote(u.username or "")))
    outbound: dict[str, Any] = {
        "type": "vless",
        "server": u.hostname,
        "server_port": int(u.port),
        "uuid": uid,
    }
    if flow:
        outbound["flow"] = flow

    if sec == "reality":
        sni = q.get("sni", "").strip()
        pbk = q.get("pbk", "").strip()
        sid = q.get("sid", "").strip()
        if not sni:
            raise ValueError("VLESS REALITY 缺少 sni 参数。")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", pbk):
            raise ValueError("VLESS REALITY pbk 公钥格式无效（须为 43 位 base64url）。")
        if not re.fullmatch(r"(?:[0-9a-fA-F]{2}){0,8}", sid):
            raise ValueError("VLESS REALITY sid 格式无效（须为偶数位十六进制，最长 16 字符）。")
        outbound["tls"] = {
            "enabled": True,
            "server_name": sni,
            "utls": {"enabled": True, "fingerprint": q.get("fp") or "chrome"},
            "reality": {"enabled": True, "public_key": pbk, "short_id": sid},
        }
    elif sec == "tls":
        sni = q.get("sni", "").strip() or u.hostname
        outbound["tls"] = {
            "enabled": True,
            "server_name": sni,
            "utls": {"enabled": True, "fingerprint": q.get("fp") or "chrome"},
        }
    else:
        raise ValueError(f"不支持的 security={sec}（仅支持 reality 或 tls）。")

    label = unquote(u.fragment or "").strip() or f"{u.hostname}:{u.port}"
    return label, outbound


def parse_proxy_uris(text: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse one or more VLESS URIs (newline separated, optional base64 payload)."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("请输入至少一条代理节点 URL。")
    if "://" not in raw and "\\://" not in raw:
        compact = "".join(raw.split())
        try:
            raw = base64.b64decode(compact + "=" * (-len(compact) % 4), altchars=b"-_").decode("utf-8-sig")
        except Exception as exc:
            raise ValueError("无法解析代理 URL（既不是 vless:// 链接，也不是有效 Base64 列表）。") from exc

    lines = [ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not lines or len(lines) > 128:
        raise ValueError("单次导入支持 1 至 128 条代理 URL。")
    return [parse_vless_uri(ln) for ln in lines]


def make_node_id(label: str, outbound: dict[str, Any], prefix: str = "sb") -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", label).strip("_").lower()[:20]
    h = hashlib.sha256(f"{outbound['server']}:{outbound['server_port']}:{outbound['uuid']}".encode("utf-8")).hexdigest()[:6]
    return f"{prefix}_{slug}_{h}" if slug else f"{prefix}_{h}"


def next_free_port(existing_nodes: list[dict[str, Any]], start_port: int = 20801) -> int:
    used: set[int] = set()
    for n in existing_nodes:
        ep = n.get("endpoint") or n.get("proxy_url") or ""
        m = re.search(r":(\d+)$", ep)
        if m:
            used.add(int(m.group(1)))
    for p in range(start_port, 65000):
        if p not in used:
            return p
    raise ValueError("无可用本地代理端口。")


def build_singbox_config(
    public_nodes: list[dict[str, Any]],
    private_outbounds: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Build sing-box JSON config for all enabled managed proxy and chained (detour) nodes."""
    by_id = {n["node_id"]: n for n in public_nodes}
    inbounds: list[dict[str, Any]] = []
    outbounds: list[dict[str, Any]] = []
    rules: list[dict[str, Any]] = []
    added_outbounds: set[str] = set()

    def ensure_base_outbound(nid: str) -> None:
        if nid in added_outbounds:
            return
        if nid not in private_outbounds:
            raise ValueError(f"缺少节点凭据：{nid}")
        outbounds.append({**private_outbounds[nid], "tag": nid})
        added_outbounds.add(nid)

    for node in public_nodes:
        if not node.get("enabled"):
            continue
        mode = node.get("mode")
        nid = node["node_id"]
        if mode not in ("singbox", "chain"):
            continue
        ep = node.get("endpoint") or node.get("proxy_url") or ""
        m = re.search(r":(\d+)$", ep)
        if not m:
            continue
        port = int(m.group(1))

        if mode == "chain":
            relay_id = node.get("relay_node_id")
            exit_id = node.get("exit_node_id")
            if not relay_id or not exit_id or relay_id == exit_id:
                raise ValueError(f"链式节点 {nid} 缺少有效的前置(relay)或落地(exit)节点。")
            if relay_id not in by_id or exit_id not in by_id:
                raise ValueError(f"链式节点 {nid} 引用的节点不存在。")
            ensure_base_outbound(relay_id)
            if exit_id not in private_outbounds:
                raise ValueError(f"缺少落地节点凭据：{exit_id}")
            chain_out = {**private_outbounds[exit_id], "tag": nid, "detour": relay_id}
            outbounds.append(chain_out)
            added_outbounds.add(nid)
        else:
            if nid not in private_outbounds:
                continue
            ensure_base_outbound(nid)

        in_tag = f"in-{nid}"
        inbounds.append(
            {
                "type": "mixed",
                "tag": in_tag,
                "listen": "127.0.0.1",
                "listen_port": port,
            }
        )
        rules.append({"inbound": [in_tag], "action": "route", "outbound": nid})

    if not inbounds:
        return None

    return {
        "log": {"level": "warn"},
        "inbounds": inbounds,
        "outbounds": outbounds,
        "route": {"rules": rules},
    }


def find_singbox_binary() -> str | None:
    env_bin = os.environ.get("SING_BOX_EXE")
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for cand in ("sing-box", "/usr/local/bin/sing-box", "/usr/bin/sing-box"):
        found = shutil.which(cand) if "/" not in cand else (cand if Path(cand).is_file() else None)
        if found:
            return found
    return None


class SingBoxManager:
    """Stores private outbounds under data/singbox/ (mode 600) and manages local sing-box process."""

    def __init__(self, data_dir: str | Path) -> None:
        self.dir = Path(data_dir).resolve() / "singbox"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.private_file = self.dir / "outbounds.private.json"
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._last_error: str | None = None
        self._active_ports: list[int] = []
        self._reloaded_at: str | None = None

    def load_private(self) -> dict[str, dict[str, Any]]:
        if not self.private_file.exists():
            return {}
        return json.loads(self.private_file.read_text(encoding="utf-8"))

    def save_private(self, entries: dict[str, dict[str, Any]]) -> None:
        self.private_file.write_text(json.dumps(entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        try:
            os.chmod(self.private_file, 0o600)
        except OSError:
            pass

    def check_config(self, cfg: dict[str, Any]) -> tuple[bool, str]:
        exe = find_singbox_binary()
        if not exe:
            return False, "未检测到 sing-box 可执行文件（可安装 sing-box 或设置 SING_BOX_EXE）。"
        proc = subprocess.run(
            [exe, "check", "-c", "stdin"],
            input=json.dumps(cfg),
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=15,
        )
        if proc.returncode == 0:
            return True, "ok"
        return False, (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:400]

    def reload(self, public_nodes: list[dict[str, Any]]) -> dict[str, Any]:
        """Validate & (re)start managed sing-box process via stdin config (no secrets in argv/disk)."""
        with self._lock:
            self._stop_unlocked()
            private = self.load_private()
            cfg = build_singbox_config(public_nodes, private)
            if cfg is None:
                self._active_ports = []
                self._last_error = None
                return self.status()

            exe = find_singbox_binary()
            if not exe:
                self._last_error = "未找到 sing-box 可执行文件，配置已保存但未启动本地代理进程。"
                return self.status()

            ok, msg = self.check_config(cfg)
            if not ok:
                self._last_error = f"sing-box 配置校验失败：{msg}"
                return self.status()

            self._proc = subprocess.Popen(
                [exe, "run", "-c", "stdin"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            assert self._proc.stdin is not None
            self._proc.stdin.write(json.dumps(cfg))
            self._proc.stdin.close()
            self._active_ports = [ib["listen_port"] for ib in cfg["inbounds"]]
            self._last_error = None
            self._reloaded_at = utc_now_iso()
            return self.status()

    def _stop_unlocked(self) -> None:
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
            if self._proc.stderr is not None:
                try:
                    self._proc.stderr.close()
                except Exception:
                    pass
        self._proc = None

    def stop(self) -> None:
        with self._lock:
            self._stop_unlocked()

    def status(self) -> dict[str, Any]:
        running = self._proc is not None and self._proc.poll() is None
        return {
            "binary": find_singbox_binary(),
            "running": running,
            "pid": self._proc.pid if running and self._proc else None,
            "active_ports": list(self._active_ports) if running else [],
            "reloaded_at": self._reloaded_at,
            "last_error": self._last_error,
            "managed_count": len(self.load_private()),
        }
