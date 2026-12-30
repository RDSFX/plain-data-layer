"""
0-collect/_common/generic_http_collector.py

Spec-driven deterministic P1/P2 static HTTP JSON collector supporting:
- Single-endpoint or multi-channel (`channels: [...]`) declarative specs
- GET (query params) or POST (JSON body) list endpoints
- page-index (0-based / 1-based) or offset/limit pagination
- Optional per-channel CSRF handshake (header_json or cookie_query modes)
- Dot-path extraction for items array and total count
- Optional Stage B detail enrichment via shared PostgreSQL `DetailCache`
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
sys.path.insert(0, str(BASE_DIR / "0-dispatch"))
from dispatch_runtime import PageRequests, RequestTask, SessionPlan, collect_plan, subplan  # noqa: E402
from detail_cache import DetailCache  # noqa: E402
from raw_io import DispatchStopped  # noqa: E402
from job_plan import job_cli, JobPlan, page_options  # noqa: E402
from dataflow.values import lookup_path  # noqa: E402


def get_by_path(obj: Any, path: str | None) -> Any:
    return lookup_path(obj, path) if path else obj


def _set_nested(d: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = d
    for p in parts[:-1]:
        if p not in cur or not isinstance(cur[p], dict):
            cur[p] = {}
        cur = cur[p]
    cur[parts[-1]] = value


def _deep_copy_json(obj: Any) -> Any:
    return json.loads(json.dumps(obj, ensure_ascii=False))


def _channel_template(api, channel, field, replace):
    """Apply a channel override and isolate nested request fields before CSRF or page updates."""
    base = {} if channel.get(replace) else api.get(field) or {}
    return _deep_copy_json({**base, **(channel.get(field) or {})})


@subplan
def _do_csrf_handshake(
    session: SessionPlan,
    csrf_cfg: dict[str, Any],
    headers: dict[str, str],
    query_tpl: dict[str, Any],
) -> None:
    cookie = csrf_cfg.get("mode") == "cookie_query"
    post = not cookie and str(csrf_cfg.get("method", "GET")).upper() == "POST"
    request_headers = {"User-Agent": headers.get("User-Agent", ""),
                       "Accept": "text/html,application/xhtml+xml,*/*"} if cookie else headers
    response = yield RequestTask(
        "POST" if post else "GET", str(csrf_cfg["endpoint"]), session=session, kind="csrf",
        headers=request_headers, json=(csrf_cfg.get("payload") or {}) if post else None,
        timeout=20 if cookie else 15,
    )
    response.raise_for_status()
    if cookie:
        token = session.cookies.get(str(csrf_cfg.get("cookie_name", "XSRF-TOKEN")))
        target, key = query_tpl, csrf_cfg.get("query_param", "_csrf")
    else:
        token = get_by_path(response.json(), str(csrf_cfg.get("token_path", "data")))
        target, key = headers, csrf_cfg.get("header_name", "X-CSRF")
    if not token:
        raise RuntimeError("Missing CSRF token")
    target[str(key)] = str(token)


@collect_plan()
def collect_generic_http(
    spec_path: Path,
    run_id: str | None = None,
    detail_budget_override: int | None = None,
) -> dict[str, Any]:
    plan = JobPlan(spec_path, BASE_DIR, run_id)
    spec = plan.spec
    api = plan.api
    base_endpoint: str = api["list_endpoint"]
    base_method: str = str(api.get("method", "GET")).upper()
    base_headers: dict[str, str] = dict(api.get("headers") or {"Accept": "application/json"})
    base_pag = dict(api.get("pagination") or {})
    base_items_path: str = str(api.get("items_path", "data"))
    base_total_path: str | None = api.get("total_path")
    base_id_field: str = str(api.get("id_field", "id"))
    version_field: str = str(api.get("version_field", ""))
    base_csrf_cfg = api.get("csrf_handshake")

    det_cfg = api.get("detail_enrichment")
    uses_detail_envelope = isinstance(det_cfg, dict) and bool(det_cfg.get("endpoint"))
    # Resolve single or multi-channel configurations
    raw_channels = spec.get("channels")
    if isinstance(raw_channels, list) and raw_channels:
        channels = raw_channels
    else:
        channels = [{"name": "default", "default_category": spec.get("default_category") or "社招"}]

    jobs: dict[str, tuple[dict, dict]] = {}
    detail_items = []
    api_total_count: int | None = None
    channel_counts: dict[str, int] = {}
    pages_fetched = 0

    for ch in channels:
        ch_name = str(ch.get("name") or "default")
        ch_endpoint = str(ch.get("list_endpoint") or base_endpoint)
        ch_method = str(ch.get("method") or base_method).upper()
        ch_headers = dict(base_headers)
        ch_headers.update(ch.get("headers") or {})
        ch_pag = dict(base_pag)
        ch_pag.update(ch.get("pagination") or {})
        pag_type = str(ch_pag.get("type", "page_index"))
        page_field = str(ch_pag.get("page_field", "page"))
        size_field = str(ch_pag.get("size_field", "pageSize"))
        page_size, max_pages, delay_sec = page_options(ch_pag, size=50, limit=100, delay=0.2)
        start_value = int(ch_pag.get("start_value", 1))

        ch_items_path = str(ch.get("items_path") or base_items_path)
        ch_total_path = ch["total_path"] if "total_path" in ch else base_total_path
        ch_id_field = str(ch.get("id_field") or base_id_field)
        ch_id_prefix = str(ch.get("id_prefix") or "")
        ch_version = ch.get("version_field", version_field)
        meta = {
            "channel_name": ch_name,
            "portal_category": str(ch.get("default_category") or "社招"),
            "detail_url_template": str(ch.get("detail_url_template") or spec.get("detail_url_template") or ""),
            "sub_company": str(ch.get("sub_company") or ""),
            "endpoint": ch_endpoint,
            "schema_flavor": str(ch.get("schema_flavor") or "default"),
        }

        ch_query_tpl = _channel_template(api, ch, "query_template", "replace_query")
        ch_body_tpl = _channel_template(api, ch, "payload_template", "replace_payload")
        ch_csrf_cfg = ch["csrf_handshake"] if "csrf_handshake" in ch else base_csrf_cfg
        session = SessionPlan()
        if isinstance(ch_csrf_cfg, dict) and ch_csrf_cfg.get("endpoint"):
            try:
                _do_csrf_handshake(session, ch_csrf_cfg, ch_headers, ch_query_tpl)
            except DispatchStopped:
                raise
            except Exception as exc:
                raise DispatchStopped(f"[{ch_name}] CSRF handshake failed: {type(exc).__name__}") from None

        indexed = pag_type in ("page_index", "offset_limit") and page_field
        independent = (spec.get("independent_pages") is True and not ch_csrf_cfg
                       and indexed and ch_total_path and ch_pag.get("independent_pages", True))
        step = page_size if pag_type == "offset_limit" else 1

        def raw_item_id(row):
            return str(get_by_path(row, ch_id_field) or "").strip() if isinstance(row, dict) else ""

        def extract_ids(data):
            return [raw_item_id(row) for row in get_by_path(data, ch_items_path)]

        def make_page(index):
            cursor = start_value + index * step
            q = _deep_copy_json(ch_query_tpl)
            b = _deep_copy_json(ch_body_tpl)

            if ch_method == "GET":
                if page_field:
                    q[page_field] = cursor
                if size_field:
                    q[size_field] = page_size
            else:
                if page_field:
                    _set_nested(b, page_field, cursor)
                if size_field:
                    _set_nested(b, size_field, page_size)

            return RequestTask(ch_method, ch_endpoint, session=session, headers=ch_headers,
                               params=q or None, json=None if ch_method == "GET" else b, timeout=25,
                               page_index=index, channel=ch_name, extract_ids=extract_ids)

        pages = PageRequests(make_page if independent else None, delay_sec=delay_sec, channel=ch_name)
        ch_total: int | None = None
        before = len(jobs)
        last_page = None
        for page_idx in pages.indices(0, max_pages, page_size=page_size):
            if independent:
                resp = yield from pages.fetch(page_idx, last_page)
                j = resp.json()
            else:
                # Session-bound channels stay on their original sequential handshake and retry path.
                for attempt in range(2):
                    try:
                        resp = yield make_page(page_idx)
                        resp.raise_for_status()
                        j = resp.json()
                        break
                    except Exception as exc:
                        if attempt == 0:
                            time.sleep(0.8)
                        else:
                            pages.fail(f"[{ch_name}] page_idx={page_idx}: {type(exc).__name__}")

            pages_fetched += int(not pages.reviewing)
            tv = get_by_path(j, ch_total_path) if ch_total_path else None
            if not pages.reviewing and ch_total is None and ch_total_path:
                if tv is not None:
                    try:
                        ch_total = int(tv)
                        if len(channels) == 1:
                            api_total_count = ch_total
                    except (ValueError, TypeError):
                        pass

            items = get_by_path(j, ch_items_path)
            if not isinstance(items, list):
                pages.fail(f"[{ch_name}] page {page_idx}: missing list")
            if indexed and page_idx == 0 and not pages.reviewing and ch_total is not None:
                last_page = (ch_total + page_size - 1) // page_size - 1
            if independent or not items:
                pages.check_page(page_idx, items, page_size, last_page, total=ch_total)
            items = pages.observe(page_idx, items, raw_item_id,
                                  total=tv if ch_total is not None else None, last_page=last_page)
            for item in items:
                if not isinstance(item, dict):
                    continue
                raw_iid = raw_item_id(item)
                if not raw_iid:
                    continue
                uid = f"{ch_id_prefix}{raw_iid}"
                if uid in jobs:
                    continue
                jobs[uid] = item, meta
                if uses_detail_envelope:
                    # Use the stable prefixed ID in the cache, and the original ID on its own session.
                    version = str(get_by_path(item, ch_version) or "") if ch_version else ""
                    detail_items.append(dict(uid=uid, raw_id=raw_iid, version=version,
                                             session=session, headers=ch_headers))

            if last_page is None and ch_total is not None and len(pages.seen) >= ch_total:
                break
            if not independent and delay_sec > 0:
                time.sleep(delay_sec)

        channel_counts[ch_name] = len(jobs) - before

    # One shared budget across all channels.
    errors = []
    detail_by_id = None
    det_stats: dict[str, Any] | None = None
    if uses_detail_envelope:
        det_endpoint: str = det_cfg["endpoint"]
        det_method: str = str(det_cfg.get("method", "GET")).upper()
        det_id_param: str = str(det_cfg.get("id_param", base_id_field))
        det_data_path: str | None = det_cfg.get("data_path")
        det_static_params: dict[str, Any] = dict(det_cfg.get("static_params") or {})

        @subplan
        def fetch_one_detail(item: dict[str, Any]) -> dict[str, Any] | None:
            iid = item["raw_id"]
            templated = "{id}" in det_endpoint
            url = det_endpoint.format(id=iid) if templated else det_endpoint
            params = _deep_copy_json(det_static_params)
            if det_method == "GET":
                if not templated:
                    params[det_id_param] = iid
                options = {"params": params}
            else:
                _set_nested(params, det_id_param, iid)
                options = {"json": params}
            r = yield RequestTask(det_method, url, session=item["session"], headers=item["headers"],
                                  kind="detail", timeout=20, **options)
            r.raise_for_status()
            dj = r.json()
            val = get_by_path(dj, det_data_path) if det_data_path else dj
            return val if isinstance(val, dict) else {"raw": val}

        detail_by_id, det_stats, errors = DetailCache(plan.source_id).enrich_items(
            list_items=detail_items, get_id=lambda it: it["uid"], get_version=lambda it: it["version"],
            fetch_detail=fetch_one_detail,
            collected_at=plan.collected_at,
            **plan.detail_options(detail_budget_override),
        )

    plan.add_ranked_jobs(jobs, detail_by_id)
    extra = {"detail_enrichment": det_stats} if det_stats is not None else {}
    return (yield from plan.finish(
        pages_fetched, api_total_count, channel_counts=channel_counts, errors=errors[:20], **extra,
    ))


def cli_main(spec_path: Path, description: str = "Collect jobs via generic HTTP collector") -> None:
    job_cli(description, collect_generic_http, spec_path)
