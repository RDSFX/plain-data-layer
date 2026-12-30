"""Pure-stdlib UTF-8 IO, hashing, redaction, and ID utilities for flow packages."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import re
import uuid
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

SENSITIVE_KEYS = {
    "authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "api_key",
    "apikey",
    "token",
    "access_token",
    "refresh_token",
    "secret",
    "password",
    "passwd",
}


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def new_run_id(prefix: str = "run") -> str:
    ts = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%S%f")[:-3]
    short = uuid.uuid4().hex[:8]
    return f"{prefix}_{ts}_{short}"


def read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path: str | Path, data: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def _jsonl_dump_line(row: dict[str, Any]) -> str:
    return (
        json.dumps(row, ensure_ascii=False)
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
        .replace("\x85", "\\u0085")
    )


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in p.read_text(encoding="utf-8").split("\n"):
        s = line.strip()
        if s:
            rows.append(json.loads(s))
    return rows


def write_jsonl(path: str | Path, rows: Iterable[dict[str, Any]]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = [_jsonl_dump_line(r) for r in rows]
    p.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8", newline="\n")


def append_jsonl(path: str | Path, row: dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(_jsonl_dump_line(row) + "\n")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def redact_url(url: str) -> str:
    if not url:
        return url
    parts = urlsplit(url)
    if not parts.query:
        return url
    clean_q = []
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        if k.lower() in SENSITIVE_KEYS:
            clean_q.append((k, "***REDACTED***"))
        else:
            clean_q.append((k, v))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(clean_q), parts.fragment))


def redact_dict(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if str(k).lower() in SENSITIVE_KEYS:
                out[k] = "***REDACTED***"
            else:
                out[k] = redact_dict(v)
        return out
    if isinstance(obj, list):
        return [redact_dict(x) for x in obj]
    return obj


def extract_embedded_json(html_text: str, selector: str) -> Any:
    """Extract JSON from an HTML <script id="..."> tag (supports script#id or #id)."""
    m_sel = re.match(r"^(?:script)?#([A-Za-z0-9_:-]+)$", selector.strip())
    if m_sel:
        script_id = re.escape(m_sel.group(1))
        pattern = rf"<script\b[^>]*\bid\s*=\s*['\"]{script_id}['\"][^>]*>(.*?)</script>"
        match = re.search(pattern, html_text, flags=re.IGNORECASE | re.DOTALL)
        if not match:
            raise ValueError(f"Embedded JSON script block not found for selector: {selector}")
        return json.loads(match.group(1).strip())
    # Fallback: match script with class or first application/json script
    pattern = r"<script\b[^>]*type\s*=\s*['\"]application/json['\"][^>]*>(.*?)</script>"
    match = re.search(pattern, html_text, flags=re.IGNORECASE | re.DOTALL)
    if not match:
        raise ValueError(f"Embedded JSON script block not found for selector: {selector}")
    return json.loads(match.group(1).strip())


def read_dotted_path(obj: Any, path: str, default: Any = None) -> tuple[bool, Any]:
    """Traverse a dotted path like 'a.b.c'; returns (found, value)."""
    if not path:
        return True, obj
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                idx = int(part)
                cur = cur[idx]
            except (ValueError, IndexError):
                return False, default
        else:
            return False, default
    return True, cur


def make_record_id(source_id: str, key_fields: list[str], values: dict[str, Any]) -> str | None:
    parts: list[str] = []
    for k in key_fields:
        if k == "source_id":
            parts.append(str(source_id))
        else:
            v = values.get(k)
            if v is None or (isinstance(v, str) and not v.strip()):
                return None
            parts.append(str(v).strip())
    return ":".join(parts)
