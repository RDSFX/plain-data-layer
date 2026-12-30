from __future__ import annotations
import json
import urllib.request
from typing import Any
from urllib.parse import urlencode
from plain_data_layer.runner.utils import read_dotted_path


def _get_json(url: str, params: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    sep = "&" if "?" in url else "?"
    full = f"{url}{sep}{urlencode(params)}"
    req = urllib.request.Request(full, headers={"Accept": "application/json", **headers}, method="GET")
    with urllib.request.urlopen(req, timeout=15.0) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def probe_page_json_api(cfg: dict[str, Any]) -> dict[str, Any]:
    url = cfg["list_endpoint"]
    headers = dict(cfg.get("headers") or {})
    q_tpl = dict(cfg.get("query_template") or {})
    page_param = cfg.get("page_param", "pageIndex")
    start_page = int(cfg.get("start_page", 1))
    items_path = cfg.get("items_path", "Data.Posts")
    total_path = cfg.get("total_path", "Data.Count")
    id_field = cfg.get("id_field", "PostId")

    d1 = _get_json(url, {**q_tpl, page_param: start_page}, headers)
    ok1, items1 = read_dotted_path(d1, items_path)
    if not ok1 or not isinstance(items1, list):
        return {"ok": False, "issue": f"page1_missing_{items_path}", "ready_for_build": False}
    _, total = read_dotted_path(d1, total_path)
    ids1 = [str(it.get(id_field) or "") for it in items1 if isinstance(it, dict)]

    ids2: list[str] = []
    dup_page = False
    if total is None or int(total) > len(ids1):
        d2 = _get_json(url, {**q_tpl, page_param: start_page + 1}, headers)
        ok2, items2 = read_dotted_path(d2, items_path)
        if not ok2 or not isinstance(items2, list):
            return {"ok": False, "issue": f"page2_missing_{items_path}", "ready_for_build": False}
        ids2 = [str(it.get(id_field) or "") for it in items2 if isinstance(it, dict)]
        if ids2 and not [i for i in ids2 if i not in set(ids1)]:
            dup_page = True

    return {
        "ok": not dup_page,
        "issue": "duplicate_first_page" if dup_page else None,
        "ready_for_build": not dup_page,
        "runtime_level": "L0",
        "declared_total": int(total) if total is not None else None,
        "first_ids": ids1,
        "second_ids": ids2,
        "unique_ids": list(dict.fromkeys(ids1 + ids2)),
        "sample_item": items1[0] if items1 else None,
    }
