from __future__ import annotations
import json
import urllib.request
from typing import Any


def _post(url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Accept": "application/json", "Content-Type": "application/json", **headers},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15.0) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def probe_beisen(cfg: dict[str, Any]) -> dict[str, Any]:
    url = cfg["list_endpoint"]
    headers = dict(cfg.get("headers") or {})
    tpl = dict(cfg.get("payload_template") or {})
    idx_field = cfg.get("page_index_field", "PageIndex")
    size_field = cfg.get("page_size_field", "PageSize")
    start_idx = int(cfg.get("start_index", 0))
    page_size = int(cfg.get("page_size", 10))

    p1 = dict(tpl, **{idx_field: start_idx, size_field: page_size})
    d1 = _post(url, p1, headers)
    if d1.get("Code") != 200 or not isinstance(d1.get("Data"), list):
        return {"ok": False, "issue": f"page1_invalid_code_{d1.get('Code')}", "ready_for_build": False}
    ids1 = [str(r.get("Id") or r.get("JobAdId") or "") for r in d1["Data"]]
    total = d1.get("Count") if d1.get("Count") is not None else d1.get("Total")

    ids2: list[str] = []
    dup_page = False
    if total is None or total > len(ids1):
        p2 = dict(tpl, **{idx_field: start_idx + 1, size_field: page_size})
        d2 = _post(url, p2, headers)
        if d2.get("Code") != 200 or not isinstance(d2.get("Data"), list):
            return {"ok": False, "issue": "page2_invalid", "ready_for_build": False}
        ids2 = [str(r.get("Id") or r.get("JobAdId") or "") for r in d2["Data"]]
        if ids2 and not [i for i in ids2 if i not in set(ids1)]:
            dup_page = True

    unique_ids = list(dict.fromkeys(ids1 + ids2))
    return {
        "ok": not dup_page,
        "issue": "duplicate_first_page" if dup_page else None,
        "ready_for_build": not dup_page,
        "runtime_level": "L0",
        "declared_total": total,
        "first_ids": ids1,
        "second_ids": ids2,
        "unique_ids": unique_ids,
    }
