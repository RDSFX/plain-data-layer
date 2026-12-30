from __future__ import annotations
import json
from typing import Any
from urllib.parse import urlencode
from plain_data_layer.runner.utils import extract_embedded_json, read_dotted_path
import urllib.request


def _fetch(url: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        return getattr(resp, "status", 200), resp.read().decode("utf-8", errors="replace")


def probe_jobs_cursor(cfg: dict[str, Any]) -> dict[str, Any]:
    headers = cfg.get("headers") or {}
    st1, html1 = _fetch(cfg["start_url"], headers)
    if st1 != 200:
        return {"ok": False, "issue": f"first_page_http_{st1}", "ready_for_build": False}

    first_data = extract_embedded_json(html1, cfg["selector"])
    ok_items1, items1 = read_dotted_path(first_data, cfg.get("items_path", "items"))
    if not ok_items1 or not isinstance(items1, list):
        return {"ok": False, "issue": "first_page_missing_items", "ready_for_build": False}

    id_field = cfg.get("id_field", "id")
    first_ids = [str(x[id_field]) for x in items1 if isinstance(x, dict) and id_field in x]

    found_hn, hn_val = read_dotted_path(first_data, cfg.get("has_next_path", "has_next"))
    _, cursor = read_dotted_path(first_data, cfg.get("next_path", "next"))
    has_next = bool(hn_val) if found_hn else bool(cursor)

    if has_next and not cursor:
        return {
            "ok": False,
            "issue": "missing_cursor",
            "first_ids": first_ids,
            "ready_for_build": False,
        }

    second_ids: list[str] = []
    duplicate_first_page = False
    second_data = None
    if has_next and cursor:
        sep = "&" if "?" in cfg["list_url"] else "?"
        url2 = f"{cfg['list_url']}{sep}{urlencode({cfg.get('cursor_param', 'cursor'): cursor})}"
        st2, body2 = _fetch(url2, headers)
        if st2 != 200:
            return {"ok": False, "issue": f"second_page_http_{st2}", "first_ids": first_ids, "ready_for_build": False}
        second_data = json.loads(body2)
        ok_items2, items2 = read_dotted_path(second_data, cfg.get("items_path", "items"))
        if not ok_items2 or not isinstance(items2, list):
            return {"ok": False, "issue": "second_page_missing_items", "first_ids": first_ids, "ready_for_build": False}
        second_ids = [str(x[id_field]) for x in items2 if isinstance(x, dict) and id_field in x]
        new_ids = [i for i in second_ids if i not in set(first_ids)]
        if second_ids and not new_ids:
            duplicate_first_page = True

    unique_ids = list(dict.fromkeys(first_ids + second_ids))
    return {
        "ok": not duplicate_first_page,
        "issue": "duplicate_first_page" if duplicate_first_page else None,
        "ready_for_build": not duplicate_first_page,
        "runtime_level": "L0",
        "first_ids": first_ids,
        "second_ids": second_ids,
        "unique_ids": unique_ids,
        "cursor": cursor,
        "has_next": has_next,
    }
