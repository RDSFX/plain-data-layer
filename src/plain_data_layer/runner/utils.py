"""Pure-stdlib UTF-8 IO, hashing, redaction, and ID utilities for flow packages."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import tempfile
import time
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


def _atomic_write_text(path: str | Path, text: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=p.parent,
            prefix=f".{p.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        last_err: PermissionError | None = None
        for attempt in range(4):
            try:
                os.replace(tmp_path, p)
                tmp_path = None
                return
            except PermissionError as exc:
                last_err = exc
                if attempt < 3:
                    time.sleep(0.01)
        if last_err is not None:
            raise last_err
    except BaseException:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def write_json(path: str | Path, data: Any) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_text(path, payload)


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
    lines = [_jsonl_dump_line(r) for r in rows]
    _atomic_write_text(path, ("\n".join(lines) + "\n") if lines else "")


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


def _extract_balanced_json_object(text: str, start_pos: int) -> str | None:
    """Extract a balanced JSON object/array starting at start_pos, respecting strings and escapes."""
    if start_pos < 0 or start_pos >= len(text) or text[start_pos] not in "{[":
        return None
    stack: list[str] = []
    in_str: str | None = None
    esc = False
    for idx in range(start_pos, len(text)):
        ch = text[idx]
        if in_str is not None:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'"):
            in_str = ch
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in ("}", "]"):
            if not stack or stack[-1] != ch:
                return None
            stack.pop()
            if not stack:
                return text[start_pos : idx + 1]
    return None


def extract_embedded_json(html_text: str, selector: str) -> Any:
    """Extract JSON from an HTML <script id="..."> tag or window.<VAR> assignment."""
    sel = selector.strip()
    if sel.startswith("window."):
        var_name = re.escape(sel[len("window.") :].strip())
        m = re.search(rf"window\.{var_name}\s*=\s*", html_text)
        if not m:
            raise ValueError(f"Embedded window state not found for selector: {selector}")
        pos = m.end()
        while pos < len(html_text) and html_text[pos].isspace():
            pos += 1
        blob = _extract_balanced_json_object(html_text, pos)
        if not blob:
            raise ValueError(f"Could not parse JSON object for selector: {selector}")
        return json.loads(blob)
    m_sel = re.match(r"^(?:script)?#([A-Za-z0-9_:-]+)$", sel)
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


def extract_ssr_json_candidates(html_text: str) -> list[dict[str, Any]]:
    """Scan HTML for SSR embedded JSON payloads (__NEXT_DATA__, application/json, window.__INITIAL_STATE__, etc.)."""
    out: list[dict[str, Any]] = []
    seen_selectors: set[str] = set()
    # 1. Named <script id="..." type="application/json"> or __NEXT_DATA__
    for m in re.finditer(
        r"<script\b([^>]*)>(.*?)</script>",
        html_text or "",
        flags=re.IGNORECASE | re.DOTALL,
    ):
        attrs = m.group(1) or ""
        content = (m.group(2) or "").strip()
        if not content or len(content) > 2_000_000 or content[0] not in "{[":
            continue
        id_m = re.search(r"""\bid\s*=\s*['"]([A-Za-z0-9_:-]+)['"]""", attrs, flags=re.I)
        type_m = re.search(r"""\btype\s*=\s*['"]([^'"]+)['"]""", attrs, flags=re.I)
        script_id = id_m.group(1) if id_m else ""
        script_type = (type_m.group(1) if type_m else "").lower()
        if script_id == "__NEXT_DATA__" or "json" in script_type or script_id in ("jobs", "init-data", "__NUXT_DATA__"):
            sel = f"script#{script_id}" if script_id else 'script[type="application/json"]'
            if sel in seen_selectors:
                continue
            try:
                parsed = json.loads(content)
                if isinstance(parsed, (dict, list)):
                    seen_selectors.add(sel)
                    out.append({"selector": sel, "data": parsed})
            except Exception:
                continue

    # 2. window.__INITIAL_STATE__ / __NUXT__ / __PRELOADED_STATE__ / __DATA__
    for var_name in ("__INITIAL_STATE__", "__PRELOADED_STATE__", "__NUXT__", "__DATA__", "__APOLLO_STATE__"):
        sel = f"window.{var_name}"
        if sel in seen_selectors:
            continue
        m = re.search(rf"window\.{re.escape(var_name)}\s*=\s*", html_text or "")
        if not m:
            continue
        pos = m.end()
        while pos < len(html_text) and html_text[pos].isspace():
            pos += 1
        blob = _extract_balanced_json_object(html_text, pos)
        if not blob or len(blob) > 2_000_000:
            continue
        try:
            parsed = json.loads(blob)
            if isinstance(parsed, (dict, list)):
                seen_selectors.add(sel)
                out.append({"selector": sel, "data": parsed})
        except Exception:
            continue
    return out


def extract_html_table_rows(html_text: str) -> list[dict[str, str]]:
    """Pure-stdlib HTML <table> extractor: returns rows from the largest data table (>= 2 rows)."""
    from html.parser import HTMLParser

    class _TableParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.tables: list[list[tuple[bool, list[str]]]] = []
            self._in_table = 0
            self._cur_rows: list[tuple[bool, list[str]]] = []
            self._in_row = False
            self._cur_cells: list[str] = []
            self._row_is_header = False
            self._in_cell = False
            self._cell_buf: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            if t == "table":
                if self._in_table == 0:
                    self._cur_rows = []
                self._in_table += 1
            elif self._in_table == 1 and t == "tr":
                self._in_row = True
                self._cur_cells = []
                self._row_is_header = False
            elif self._in_table == 1 and self._in_row and t in ("th", "td"):
                self._in_cell = True
                self._cell_buf = []
                if t == "th":
                    self._row_is_header = True

        def handle_data(self, data: str) -> None:
            if self._in_cell:
                self._cell_buf.append(data)

        def handle_endtag(self, tag: str) -> None:
            t = tag.lower()
            if self._in_table == 1 and self._in_cell and t in ("th", "td"):
                txt = re.sub(r"\s+", " ", "".join(self._cell_buf)).strip()
                self._cur_cells.append(txt)
                self._in_cell = False
                self._cell_buf = []
            elif self._in_table == 1 and self._in_row and t == "tr":
                if any(c for c in self._cur_cells):
                    self._cur_rows.append((self._row_is_header, self._cur_cells))
                self._in_row = False
                self._cur_cells = []
            elif t == "table" and self._in_table > 0:
                self._in_table -= 1
                if self._in_table == 0 and self._cur_rows:
                    self.tables.append(self._cur_rows)
                    self._cur_rows = []

    parser = _TableParser()
    parser.feed(html_text or "")

    best_rows: list[dict[str, str]] = []
    for raw_rows in parser.tables:
        if len(raw_rows) < 2:
            continue
        headers: list[str] = []
        data_rows: list[list[str]] = []
        if raw_rows[0][0] or (len(raw_rows) >= 3 and len(raw_rows[0][1]) == len(raw_rows[1][1])):
            raw_h = raw_rows[0][1]
            headers = [h.strip() or f"col_{i}" for i, h in enumerate(raw_h)]
            data_rows = [r[1] for r in raw_rows[1:]]
        else:
            max_c = max(len(r[1]) for r in raw_rows)
            headers = [f"col_{i}" for i in range(max_c)]
            data_rows = [r[1] for r in raw_rows]
        if len(data_rows) < 2:
            continue
        # Ensure headers are unique
        seen_h: dict[str, int] = {}
        uniq_h: list[str] = []
        for h in headers:
            cnt = seen_h.get(h, 0)
            seen_h[h] = cnt + 1
            uniq_h.append(h if cnt == 0 else f"{h}_{cnt}")
        parsed_dicts: list[dict[str, str]] = []
        for cells in data_rows:
            if len(cells) < 1:
                continue
            row_dict = {uniq_h[i]: (cells[i] if i < len(cells) else "") for i in range(len(uniq_h))}
            if any(v for v in row_dict.values()):
                parsed_dicts.append(row_dict)
        if len(parsed_dicts) > len(best_rows):
            best_rows = parsed_dicts
    return best_rows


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


_JSONP_RE = re.compile(r"^[A-Za-z_$][\w$.]*\s*\(([\s\S]*)\)\s*;?\s*$")
_JS_VAR_ASSIGN_RE = re.compile(
    r"^(?:(?:var|let|const)\s+[A-Za-z_$][\w$]*|window\.[A-Za-z_$][\w$.]*)\s*=\s*([\s\S]*?)\s*;?\s*$"
)


def is_jsonp_text(text: str) -> bool:
    """Return True if text looks like a JSONP callback or JS variable assignment wrapping JSON."""
    s = (text or "").strip()
    if not s or s[0] in "{[":
        return False
    m = _JSONP_RE.match(s) or _JS_VAR_ASSIGN_RE.match(s)
    if not m:
        return False
    inner = m.group(1).strip()
    return bool(inner) and inner[0] in "{["


def parse_json_or_jsonp(text: str) -> Any:
    """Parse raw JSON, JSONP-wrapped payload, or JS variable assignment (pure stdlib)."""
    s = (text or "").strip()
    if not s:
        raise ValueError("Empty response body")
    if s[0] in "{[":
        return json.loads(s)
    m = _JSONP_RE.match(s) or _JS_VAR_ASSIGN_RE.match(s)
    if m:
        return json.loads(m.group(1).strip())
    return json.loads(s)


def extract_item_id(item: Any, id_spec: str | list[str] | tuple[str, ...]) -> str | None:
    """Extract a single or composite business ID from a record dict.

    Supports single dotted paths (e.g. 'id', 'itemMap.id') and composite specs
    as a list/tuple (['c', 'tm', 't']) or '+'-delimited string ('c+tm+t').
    Returns None if any required part is missing or empty.
    """
    if not isinstance(item, dict):
        return None
    if isinstance(id_spec, (list, tuple)):
        parts = [str(p).strip() for p in id_spec if str(p).strip()]
    else:
        raw_spec = str(id_spec or "").strip()
        if not raw_spec:
            return None
        parts = [p.strip() for p in raw_spec.split("+") if p.strip()]
    if not parts:
        return None
    vals: list[str] = []
    for p in parts:
        found, v = read_dotted_path(item, p)
        if not found or v is None:
            return None
        sv = str(v).strip()
        if not sv:
            return None
        vals.append(sv)
    return "_".join(vals)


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
