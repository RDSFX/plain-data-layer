"""Basic template: diff interactive Page-2 XHR and parameterize First-Detail XHR."""

from __future__ import annotations

import copy
import json
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit


def diff_page_requests(req1: dict[str, Any], req2: dict[str, Any]) -> dict[str, Any] | None:
    """Compare page-1 & page-2 captured XHRs to infer exact pagination parameter & step."""
    u1, u2 = urlsplit(str(req1.get("url") or "")), urlsplit(str(req2.get("url") or ""))
    if u1.path != u2.path:
        return None
    m1 = str(req1.get("method") or "GET").upper()
    m2 = str(req2.get("method") or "GET").upper()
    if m1 != m2:
        return None

    q1 = dict(parse_qsl(u1.query, keep_blank_values=True))
    q2 = dict(parse_qsl(u2.query, keep_blank_values=True))
    for k, v2 in q2.items():
        v1 = q1.get(k)
        if v1 != v2 and v2.isdigit():
            n2 = int(v2)
            n1 = int(v1) if (v1 is not None and v1.isdigit()) else None
            if n1 is not None and n2 == n1 + 1 and n1 in (0, 1):
                return {"kind": "query_page", "param": k, "page_base": n1}
            if n1 is None and n2 == 2:
                return {"kind": "query_page", "param": k, "page_base": 1}
            if n1 is not None and n2 > n1 and (n2 - n1) >= 2:
                return {"kind": "query_offset", "param": k, "step": n2 - n1, "offset_base": n1}

    if m1 == "POST" and req1.get("post_data") and req2.get("post_data"):
        try:
            b1 = json.loads(req1["post_data"])
            b2 = json.loads(req2["post_data"])
        except Exception:
            return None
        if isinstance(b1, dict) and isinstance(b2, dict):
            for k, v2 in b2.items():
                v1 = b1.get(k)
                if v1 != v2 and isinstance(v2, int) and not isinstance(v2, bool):
                    n1 = v1 if (isinstance(v1, int) and not isinstance(v1, bool)) else None
                    if n1 is not None and v2 == n1 + 1 and n1 in (0, 1):
                        return {"kind": "body_page", "param": k, "page_base": n1, "base_body": b1}
                    if n1 is None and v2 == 2:
                        return {"kind": "body_page", "param": k, "page_base": 1, "base_body": b1}
                    if n1 is not None and v2 > n1 and (v2 - n1) >= 2:
                        return {"kind": "body_offset", "param": k, "step": v2 - n1, "base_body": b1}
    return None


def build_detail_config_from_capture(detail_req: dict[str, Any], sample_id: str) -> dict[str, Any] | None:
    """Turn a captured detail XHR into a reusable `{id}` endpoint or POST body template."""
    if not sample_id or not detail_req.get("url"):
        return None
    u = urlsplit(str(detail_req["url"]))
    method = str(detail_req.get("method") or "GET").upper()
    sid = str(sample_id)

    if sid in u.path:
        ep = u.path.replace(sid, "{id}") + (f"?{u.query}" if u.query else "")
        return {"detail_http_method": method, "detail_endpoint": ep}

    qpairs = parse_qsl(u.query, keep_blank_values=True)
    if any(v == sid for _, v in qpairs):
        new_q = "&".join(f"{k}={{id}}" if v == sid else urlencode([(k, v)]) for k, v in qpairs)
        return {"detail_http_method": method, "detail_endpoint": f"{u.path}?{new_q}"}

    if method == "POST" and detail_req.get("post_data"):
        try:
            body = json.loads(detail_req["post_data"])
        except Exception:
            body = None
        if isinstance(body, dict):
            replaced = False
            tpl = copy.deepcopy(body)
            for k, v in list(tpl.items()):
                if str(v) == sid:
                    tpl[k] = "{id}"
                    replaced = True
            if replaced:
                ep = u.path + (f"?{u.query}" if u.query else "")
                return {"detail_http_method": "POST", "detail_endpoint": ep, "detail_body_template": tpl}
    return None
