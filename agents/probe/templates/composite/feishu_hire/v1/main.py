from __future__ import annotations
import http.cookiejar
import json
import urllib.request
from typing import Any


def probe_feishu_hire(cfg: dict[str, Any]) -> dict[str, Any]:
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    base_hdrs = {"Accept": "application/json", "Content-Type": "application/json", **(cfg.get("headers") or {})}

    r1 = urllib.request.Request(
        cfg["csrf_endpoint"],
        data=json.dumps(cfg.get("csrf_payload") or {"portal_entrance": 1}).encode("utf-8"),
        headers=base_hdrs,
        method="POST",
    )
    with opener.open(r1, timeout=15.0) as resp:
        cj = json.loads(resp.read().decode("utf-8", errors="replace"))
    token = (cj.get("data") or {}).get("token")
    if not token:
        return {"ok": False, "issue": "csrf_token_missing", "ready_for_build": False}

    req_hdrs = {**base_hdrs, "x-csrf-token": token}
    limit = int(cfg.get("limit", 10))
    tpl = dict(cfg.get("payload_template") or {})

    def fetch_offset(offset: int) -> dict[str, Any]:
        body = dict(tpl, limit=limit, offset=offset)
        rq = urllib.request.Request(cfg["list_endpoint"], data=json.dumps(body).encode("utf-8"), headers=req_hdrs, method="POST")
        with opener.open(rq, timeout=15.0) as rp:
            return json.loads(rp.read().decode("utf-8", errors="replace"))

    j1 = fetch_offset(0)
    if j1.get("code") != 0:
        return {"ok": False, "issue": f"page1_code_{j1.get('code')}", "ready_for_build": False}
    posts1 = (j1.get("data") or {}).get("job_post_list") or []
    total = (j1.get("data") or {}).get("count")
    ids1 = [str(x.get("id") or "") for x in posts1]

    ids2: list[str] = []
    dup_page = False
    if total is None or total > len(ids1):
        j2 = fetch_offset(limit)
        if j2.get("code") != 0:
            return {"ok": False, "issue": f"page2_code_{j2.get('code')}", "ready_for_build": False}
        posts2 = (j2.get("data") or {}).get("job_post_list") or []
        ids2 = [str(x.get("id") or "") for x in posts2]
        if ids2 and not [i for i in ids2 if i not in set(ids1)]:
            dup_page = True

    return {
        "ok": not dup_page,
        "issue": "duplicate_first_page" if dup_page else None,
        "ready_for_build": not dup_page,
        "runtime_level": "L1",
        "declared_total": total,
        "first_ids": ids1,
        "second_ids": ids2,
        "unique_ids": list(dict.fromkeys(ids1 + ids2)),
    }
