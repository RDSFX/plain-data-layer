"""
0-collect/_common/feishu_collector.py

Reusable deterministic P2 CSRF-session static HTTP collector for Feishu Hire
(飞书招聘 `*.jobs.feishu.cn`) portals. Supports single-portal specs as well as
multi-portal specs (`portals: [...]`, e.g. experienced + campus) in one run.
Performs `POST /api/v1/csrf/token` inside a `SessionPlan` per portal,
then paginates `POST /api/v1/search/job/posts`.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
sys.path.insert(0, str(BASE_DIR / "0-dispatch"))
from dispatch_runtime import PageRequests, RequestTask, SessionPlan, collect_plan  # noqa: E402
from raw_io import DispatchStopped  # noqa: E402
from job_plan import JobPlan  # noqa: E402


def _resolve_portals(spec: dict[str, Any]) -> list[dict[str, Any]]:
    api = spec["api"]
    headers = api.get("headers") or {}
    origin = str(headers.get("Origin") or "").rstrip("/")
    portals = spec.get("portals")
    if not isinstance(portals, list) or not portals:
        # Single-portal sources keep their explicit URLs even if Origin is set.
        origin = ""
        portals = [dict(website_path=headers.get("website-path") or "",
                        default_category=spec.get("default_category"))]
    out = []
    for portal in portals:
        path = str(portal["website_path"]).strip("/")
        base = f"{origin}/{path}/" if origin else ""
        detail = base + "position/{id}/detail" if base else spec.get("detail_url_template", "")
        out.append(dict(
            website_path=path,
            default_category=str(portal.get("default_category") or "社招"),
            detail_url_template=str(portal.get("detail_url_template") or detail),
            referer=str(portal.get("referer") or base or headers.get("Referer") or ""),
            portal_entrance=int(portal.get("portal_entrance", (api.get("csrf_payload") or {}).get("portal_entrance", 1))),
            portal_type=int(portal.get("portal_type", (api.get("payload_template") or {}).get("portal_type", 6))),
        ))
    return out


@collect_plan()
def collect_feishu(spec_path: Path, run_id: str | None = None) -> dict[str, Any]:
    plan = JobPlan(spec_path, BASE_DIR, run_id)
    spec = plan.spec
    api = plan.api
    base_headers: dict[str, str] = dict(api.get("headers") or {})
    pag = api["pagination"]
    limit = int(pag.get("limit", 50))
    delay_sec = float(pag.get("request_delay_sec", 0.25))
    max_pages = int(pag.get("max_pages", 100))
    payload_template: dict[str, Any] = dict(api["payload_template"])
    portals = _resolve_portals(spec)

    seen_ids: set[str] = set()
    api_reported = None
    pages_fetched = 0
    portal_counts: dict[str, int] = {}

    for portal in portals:
        wp = portal["website_path"]
        p_headers = dict(base_headers)
        if wp:
            p_headers["website-path"] = wp
        if portal["referer"]:
            p_headers["Referer"] = portal["referer"]

        session = SessionPlan()
        csrf_token: str | None = None
        try:
            r_csrf = yield RequestTask(
                'POST',
                api['csrf_endpoint'],
                session=session,
                kind="csrf",
                headers=p_headers,
                json={'portal_entrance': portal['portal_entrance']},
                timeout=15,
            )
            r_csrf.raise_for_status()
            csrf_json = r_csrf.json()
            csrf_token = (csrf_json.get("data") or {}).get("token")
            if not csrf_token:
                raise RuntimeError(f"Missing CSRF token in response: {csrf_json}")
        except Exception as exc:
            raise DispatchStopped(f"[{wp}] CSRF handshake failed: {type(exc).__name__}") from None

        req_headers = dict(p_headers)
        req_headers["x-csrf-token"] = csrf_token
        portal_api_total: int | None = None
        before = len(seen_ids)

        # Audit each portal before global dedup. The CSRF-bound request sequence stays serial.
        pages = PageRequests(None, channel=wp or "default")
        for page_index in pages.indices(0, max_pages, page_size=limit):
            offset = page_index * limit
            body = dict(payload_template)
            body["limit"] = limit
            body["offset"] = offset
            body["portal_entrance"] = portal["portal_entrance"]
            body["portal_type"] = portal["portal_type"]
            try:
                resp = yield RequestTask(
                    'POST',
                    api['list_endpoint'],
                    session=session,
                    channel=pages.channel,
                    page_index=page_index,
                    extract_ids=lambda data: [r.get("id") or "" for r in data["data"]["job_post_list"]],
                    headers=req_headers,
                    json=body,
                    timeout=20,
                )
                resp.raise_for_status()
                j = resp.json()
            except Exception as exc:
                raise DispatchStopped(f"[{wp}] offset {offset}: {type(exc).__name__}") from None

            if j.get("code") != 0:
                raise DispatchStopped(f"[{wp}] offset {offset}: API code={j.get('code')}")

            pages_fetched += 1
            data = j.get("data") or {}
            if portal_api_total is None and data.get("count") is not None:
                portal_api_total = int(data["count"])
                if len(portals) == 1:
                    api_reported = portal_api_total

            posts = data.get("job_post_list")
            if not isinstance(posts, list) or (not posts and portal_api_total and offset < portal_api_total):
                raise DispatchStopped(f"[{wp}] missing job list at offset {offset}")
            pages.observe(
                page_index, posts, lambda item: item.get("id") or "",
                total=data.get("count"),
                last_page=max(0, (portal_api_total - 1) // limit) if portal_api_total is not None else None,
            )
            if not posts:
                break

            for item in posts:
                item_id = str(item.get("id") or "")
                if not item_id or item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                plan.add(
                    item_id, item, strategy=plan.strategy, endpoint=api["list_endpoint"], portal_path=wp,
                    portal_category=portal["default_category"], detail_url_template=portal["detail_url_template"],
                    offset=offset,
                )

            if portal_api_total is not None and offset + limit >= portal_api_total:
                break
            if delay_sec > 0:
                time.sleep(delay_sec)

        portal_counts[wp or "default"] = len(seen_ids) - before

    return (yield from plan.finish(pages_fetched, api_reported, portal_counts=portal_counts))
