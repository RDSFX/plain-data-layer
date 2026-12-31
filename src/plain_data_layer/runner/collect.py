"""Pure-stdlib collection engine: seed, parse, idempotent expand, retry, cursor-loop guard."""

from __future__ import annotations

import concurrent.futures
import copy
import http.cookiejar
import json
import logging
import math
import random
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from .cdp_runtime import collect_mokahr_pages
from .collect_http import (
    CollectorError,
    TaskLedger,
    _build_task_url,
    _effective_list_site_cfg,
    _http_fetch,
    parse_detail_response,
    parse_list_response,
    seed_tasks,
)
from .crypto_decrypt import decrypt_response_body, fetch_html_init_data
from .pagination_scheduler import PaginationScheduler, compute_actual_metrics
from .utils import (
    extract_item_id,
    read_dotted_path,
    redact_dict,
    redact_url,
    utc_now_iso,
    write_jsonl,
)

logger = logging.getLogger(__name__)

__all__ = [
    "CollectorError",
    "TaskLedger",
    "_build_task_url",
    "_effective_list_site_cfg",
    "_http_fetch",
    "parse_detail_response",
    "parse_list_response",
    "run_collection",
    "seed_tasks",
]


@dataclass
class _CollectionContext:
    target: dict[str, Any]
    site_cfg: dict[str, Any]
    run_cfg: dict[str, Any]
    batch_dir: Path
    raw_dir: Path
    ledger: TaskLedger
    pag_scheduler: PaginationScheduler
    actual_dispatch: dict[str, Any]
    node_ids: list[str]
    node_proxy_map: dict[str, str | None]
    timeout_retries: int
    invalid_retries: int
    timeout_sec: float
    headers: dict[str, str]
    delay_sec: float
    has_csrf_cfg: bool
    decrypt_cfg: Any = None
    cached_iv: str | None = None
    session_cookie_jar: http.cookiejar.CookieJar | None = None
    csrf_headers: dict[str, str] = field(default_factory=dict)
    csrf_query_params: dict[str, str] = field(default_factory=dict)
    stats_lock: threading.Lock = field(default_factory=threading.Lock)
    stats: dict[str, Any] = field(
        default_factory=lambda: {
            "site_requests": 0,
            "recovered_timeouts": 0,
            "invalid_responses": 0,
            "declared_total": None,
            "completed_pages": 0,
        }
    )
    node_rr: int = 0
    visited_cursors: set[str] = field(default_factory=set)
    detail_queue: list[dict[str, Any]] = field(default_factory=list)
    execution_error: dict[str, Any] | None = None

    def pick_node(self) -> str:
        with self.stats_lock:
            nid = self.node_ids[self.node_rr % len(self.node_ids)]
            self.node_rr += 1
            return nid


def _resolve_dispatch_and_nodes(
    target: dict[str, Any],
    site_cfg: dict[str, Any],
    dispatch_cfg: dict[str, Any],
    run_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Resolve node pool, parallelism, retry counts, headers, and per-request delay."""
    nodes = run_cfg.get("nodes") or []
    node_proxy_map: dict[str, str | None] = {}
    if nodes:
        details_parallelism = int(run_cfg.get("details_parallelism", dispatch_cfg.get("details_parallelism", 1)))
        list_parallelism = int(run_cfg.get("list_parallelism", dispatch_cfg.get("list_parallelism", 1)))
        node_ids: list[str] = []
        for n in nodes:
            if isinstance(n, dict):
                nid = n["node_id"]
                node_ids.append(nid)
                node_proxy_map[nid] = n.get("proxy_url") or n.get("endpoint")
            else:
                nid = str(n)
                node_ids.append(nid)
                node_proxy_map[nid] = None
        fallback_used = False
    else:
        details_parallelism = int(
            run_cfg.get(
                "details_parallelism",
                dispatch_cfg.get("local_fallback", dispatch_cfg.get("details_parallelism", 1)),
            )
        )
        list_parallelism = int(run_cfg.get("list_parallelism", 1))
        node_ids = [run_cfg.get("local_node_id", "local-direct")]
        node_proxy_map[node_ids[0]] = run_cfg.get("proxy_url")
        fallback_used = True

    timeout_retries = int(
        run_cfg.get(
            "detail_timeout_retries",
            dispatch_cfg.get("detail_timeout_retries", site_cfg.get("retry_timeout", 1)),
        )
    )
    invalid_retries = int(
        run_cfg.get(
            "retry_invalid_response",
            target.get("retry_invalid_response", dispatch_cfg.get("retry_invalid_response", 0)),
        )
    )
    timeout_sec = float(run_cfg.get("timeout_sec", 10.0))
    headers = dict(run_cfg.get("headers", {}))
    if run_cfg.get("auth_header_value"):
        headers["Authorization"] = run_cfg["auth_header_value"]

    pag_sched_cfg = dict(run_cfg.get("pagination_scheduling") or site_cfg.get("pagination_scheduling") or {})
    delay_sec = float(pag_sched_cfg.get("request_delay_sec") or site_cfg.get("request_delay_sec") or 0.0)
    if delay_sec <= 0.0:
        d_min = float(site_cfg.get("request_delay_min_ms") or pag_sched_cfg.get("request_delay_min_ms") or 0.0)
        d_max = float(site_cfg.get("request_delay_max_ms") or pag_sched_cfg.get("request_delay_max_ms") or d_min)
        if d_min > 0:
            delay_sec = random.uniform(d_min, max(d_min, d_max)) / 1000.0

    req_page_nodes = run_cfg.get("page_nodes")
    if isinstance(req_page_nodes, list) and req_page_nodes:
        allowed_set = set(node_ids)
        bound = [str(n) for n in req_page_nodes if str(n) in allowed_set]
        if bound:
            node_ids = bound

    pag_mode_cfg = str(site_cfg.get("pagination", {}).get("mode", "cursor"))
    scope_mode_cfg = str((target.get("scope") or {}).get("mode", "snapshot"))
    pag_independent = (
        pag_mode_cfg in ("page", "offset_auto")
        and site_cfg.get("collection_mode") != "mokahr_cdp"
        and scope_mode_cfg != "window"
    )
    actual_dispatch = {
        "list_mode": pag_mode_cfg,
        "list_parallelism": 1 if pag_mode_cfg == "cursor" else list_parallelism,
        "details_parallelism": max(1, details_parallelism),
        "nodes": node_ids,
        "fallback_to_local": fallback_used,
        "detail_timeout_retries": timeout_retries,
        "retry_invalid_response": invalid_retries,
        "delay_sec": delay_sec,
    }
    return {
        "node_ids": node_ids,
        "node_proxy_map": node_proxy_map,
        "timeout_retries": timeout_retries,
        "invalid_retries": invalid_retries,
        "timeout_sec": timeout_sec,
        "headers": headers,
        "delay_sec": delay_sec,
        "pag_sched_cfg": pag_sched_cfg,
        "pag_independent": pag_independent,
        "actual_dispatch": actual_dispatch,
    }


def _run_mokahr_cdp_collection(
    target: dict[str, Any],
    site_cfg: dict[str, Any],
    run_cfg: dict[str, Any],
    batch_dir: Path,
    raw_dir: Path,
    ledger: TaskLedger,
    pag_scheduler: PaginationScheduler,
    actual_dispatch: dict[str, Any],
    delay_sec: float,
) -> dict[str, Any]:
    """Dedicated real Google Chrome CDP path for MokaHR SPAs."""
    scope = target.get("scope", {})
    pag = site_cfg.get("pagination", {})
    pages_list = pag.get("pages")
    if not pages_list and scope.get("mode") == "window" and scope.get("pages"):
        pages_list = list(range(1, int(scope["pages"]) + 1))
    cdp_url = run_cfg.get("cdp_url")
    execution_error_cdp: dict[str, Any] | None = None
    declared_total_cdp: int | None = None
    completed_pages_cdp = 0
    site_reqs_cdp = 0
    try:
        moka_res = collect_mokahr_pages(
            page_url_template=site_cfg["page_url_template"],
            page_size=int(site_cfg.get("page_size", 30)),
            pages=pages_list,
            max_pages=int(pag.get("max_pages", 40)),
            cdp_url=cdp_url,
            proxy_url=run_cfg.get("proxy_url"),
            headless=bool(site_cfg.get("headless", False)),
            wait_batch_sec=float(site_cfg.get("wait_batch_sec", 15.0)),
            delay_sec=float(site_cfg.get("delay_sec", 0.35)),
        )
        declared_total_cdp = moka_res.get("declared_total")
        id_field = site_cfg.get("item_id_field", "id")
        source_id = target["source_id"]
        for p_info in moka_res.get("pages", []):
            pno = int(p_info["page"])
            tid = f"L{pno}"
            att_id = f"{tid}:attempt1"
            site_reqs_cdp += 1
            completed_pages_cdp += 1
            task_obj, _ = ledger.register_task(
                task_id=tid,
                task_type="list",
                task_input={"page": pno},
                parent_id=f"L{pno - 1}" if pno > 1 else None,
                discovery_ref=f"L{pno - 1}:next" if pno > 1 else None,
                page_index=pno,
            )
            raw_filename = f"{tid}_a1.json"
            (raw_dir / raw_filename).write_text(
                json.dumps({"total": p_info.get("total"), "jobs": p_info.get("jobs", [])}, ensure_ascii=False),
                encoding="utf-8",
                newline="\n",
            )
            ts_now = utc_now_iso()
            ledger.attempts.append(
                {
                    "attempt_id": att_id,
                    "task_id": tid,
                    "attempt_no": 1,
                    "node_id": "local-incognito-cdp" if cdp_url else "cloud-headed-chrome",
                    "started_at": ts_now,
                    "finished_at": ts_now,
                    "duration_ms": int(p_info.get("duration_ms", 0)),
                    "http_status": 200,
                    "status": "ok",
                    "error_category": None,
                    "error_message": None,
                    "raw_file": f"raw/{raw_filename}",
                    "redacted_request": {"url": redact_url(p_info.get("url", "")), "headers": {}},
                }
            )
            task_obj["attempt_count"] = 1
            task_obj["status"] = "completed"
            task_obj["selected_attempt_id"] = att_id
            for row_idx, item in enumerate(p_info.get("jobs", []), start=1):
                raw_id = item.get(id_field) if isinstance(item, dict) else None
                rec_id = f"{source_id}:{raw_id}" if (raw_id is not None and str(raw_id).strip()) else None
                ledger.records.append(
                    {
                        "record_id": rec_id,
                        "source_id": source_id,
                        "business_id": str(raw_id).strip() if raw_id is not None else None,
                        "kind": "list",
                        "task_id": tid,
                        "attempt_id": att_id,
                        "location": f"{tid}:row{row_idx}",
                        "collected_at": ts_now,
                        "payload": item,
                    }
                )
    except Exception as exc:
        execution_error_cdp = {"category": "cdp_error", "message": str(exc)}

    ordered_tasks = [ledger.tasks[tid] for tid in ledger.task_order]
    write_jsonl(batch_dir / "tasks.jsonl", ordered_tasks)
    write_jsonl(batch_dir / "attempts.jsonl", ledger.attempts)
    write_jsonl(batch_dir / "records.jsonl", ledger.records)
    all_ok = bool(ordered_tasks) and all(t["status"] == "completed" for t in ordered_tasks) and execution_error_cdp is None
    actual_dispatch["list_mode"] = "mokahr_cdp_serial"
    actual_dispatch["list_parallelism"] = 1
    actual_dispatch["details_parallelism"] = 1
    pag_scheduler.decide("default", completed_pages_cdp, delay_sec=delay_sec, dependent=True)
    pag_scheduler.record_actual(
        "default",
        compute_actual_metrics(
            ledger.attempts,
            expected_total=declared_total_cdp,
            unique_count=len({r["record_id"] for r in ledger.records if r.get("record_id")}),
            pages=completed_pages_cdp,
        ),
    )
    return {
        "completed": all_ok,
        "execution_error": execution_error_cdp,
        "declared_total": declared_total_cdp,
        "completed_pages": completed_pages_cdp,
        "site_requests": site_reqs_cdp,
        "recovered_timeouts": 0,
        "invalid_responses": 0,
        "edges": ledger.edges,
        "actual_dispatch": actual_dispatch,
        "pagination_decision": pag_scheduler.result(),
    }


def _prepare_session_security(ctx: _CollectionContext) -> dict[str, Any] | None:
    """Pre-fetch dynamic decrypt IV and run optional L1 CSRF handshake. Returns error result dict on failure."""
    decrypt_cfg = ctx.site_cfg.get("response_decrypt")
    ctx.decrypt_cfg = decrypt_cfg
    if isinstance(decrypt_cfg, dict):
        ctx.cached_iv = decrypt_cfg.get("iv")
        if decrypt_cfg.get("iv_source") == "html_init_data" and not ctx.cached_iv:
            iv_url = str(decrypt_cfg.get("iv_url") or ctx.site_cfg.get("entry_url") or ctx.site_cfg.get("base_url") or "")
            iv_field = str(decrypt_cfg.get("iv_field") or "aesIv")
            input_id = str(decrypt_cfg.get("input_id") or "init-data")
            try:
                init_data = fetch_html_init_data(
                    iv_url,
                    input_id=input_id,
                    timeout_sec=ctx.timeout_sec,
                    proxy_url=ctx.run_cfg.get("proxy_url"),
                )
                ctx.cached_iv = str(init_data.get(iv_field) or "")
            except Exception as exc:
                err_msg = f"Failed to fetch decryption IV ({iv_field}) from {iv_url}: {exc}"
                write_jsonl(ctx.batch_dir / "tasks.jsonl", [])
                write_jsonl(ctx.batch_dir / "attempts.jsonl", [])
                write_jsonl(ctx.batch_dir / "records.jsonl", [])
                return {
                    "completed": False,
                    "execution_error": {"category": "decrypt_init_error", "message": err_msg},
                    "declared_total": None,
                    "completed_pages": 0,
                    "site_requests": 1,
                    "recovered_timeouts": 0,
                    "invalid_responses": 0,
                    "edges": [],
                    "actual_dispatch": ctx.actual_dispatch,
                }

    csrf_cfg = ctx.site_cfg.get("csrf_handshake")
    if isinstance(csrf_cfg, dict) and csrf_cfg.get("endpoint"):
        ctx.session_cookie_jar = http.cookiejar.CookieJar()
        base_u = (ctx.run_cfg.get("base_url_override") or ctx.site_cfg.get("base_url") or "").rstrip("/")
        csrf_ep = str(csrf_cfg["endpoint"])
        csrf_url = csrf_ep if csrf_ep.startswith("http") else f"{base_u}{csrf_ep}"
        csrf_method = str(csrf_cfg.get("method") or "POST").upper()
        csrf_hdrs = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "Accept": "application/json, text/html, */*",
            **(csrf_cfg.get("headers") or {}),
        }
        if csrf_method == "POST" and "content-type" not in {k.lower() for k in csrf_hdrs}:
            csrf_hdrs["Content-Type"] = "application/json"
        csrf_body = json.dumps(csrf_cfg.get("body") or {}).encode("utf-8") if csrf_method == "POST" else None
        csrf_last_exc: Exception | None = None
        for csrf_try in range(2):
            try:
                st_c, _, text_c = _http_fetch(
                    csrf_url,
                    headers=csrf_hdrs,
                    timeout_sec=max(ctx.timeout_sec, 12.0),
                    proxy_url=ctx.run_cfg.get("proxy_url"),
                    method=csrf_method,
                    body_bytes=csrf_body,
                    cookie_jar=ctx.session_cookie_jar,
                )
                tok = None
                if st_c == 200 and csrf_cfg.get("token_path"):
                    try:
                        jc = json.loads(text_c)
                        ok_t, tv = read_dotted_path(jc, str(csrf_cfg["token_path"]))
                        if ok_t and tv:
                            tok = str(tv)
                    except Exception:
                        logger.debug("CSRF token JSON parse skipped for %s", csrf_url, exc_info=True)
                if not tok and csrf_cfg.get("cookie_name"):
                    for ck in ctx.session_cookie_jar:
                        if ck.name == csrf_cfg["cookie_name"]:
                            tok = ck.value
                            break
                if tok and csrf_cfg.get("header_name"):
                    ctx.csrf_headers[str(csrf_cfg["header_name"])] = tok
                if tok and csrf_cfg.get("query_param"):
                    ctx.csrf_query_params[str(csrf_cfg["query_param"])] = tok
                csrf_last_exc = None
                break
            except TimeoutError as exc:
                csrf_last_exc = exc
                if csrf_try == 0:
                    time.sleep(1.5)
                    continue
            except Exception as exc:
                csrf_last_exc = exc
                break
        if csrf_last_exc is not None:
            err_msg = f"CSRF handshake failed ({csrf_url}): {csrf_last_exc}"
            write_jsonl(ctx.batch_dir / "tasks.jsonl", [])
            write_jsonl(ctx.batch_dir / "attempts.jsonl", [])
            write_jsonl(ctx.batch_dir / "records.jsonl", [])
            ctx.pag_scheduler.decide("default", None, delay_sec=ctx.delay_sec, dependent=True)
            return {
                "completed": False,
                "execution_error": {"category": "csrf_error", "message": err_msg},
                "declared_total": None,
                "completed_pages": 0,
                "site_requests": 1,
                "recovered_timeouts": 0,
                "invalid_responses": 0,
                "edges": [],
                "actual_dispatch": ctx.actual_dispatch,
                "pagination_decision": ctx.pag_scheduler.result(),
            }
    return None


def _build_request_for_task(
    ctx: _CollectionContext,
    task: dict[str, Any],
) -> tuple[str, dict[str, str], bytes | None]:
    t_type = task["task_type"]
    eff_cfg = _effective_list_site_cfg(task, ctx.site_cfg) if t_type == "list" else ctx.site_cfg
    req_method = (
        str(eff_cfg.get("http_method", "GET")).upper()
        if t_type == "list"
        else str(ctx.site_cfg.get("detail_http_method", "GET")).upper()
    )
    req_headers = {**(eff_cfg.get("request_headers") or {}), **ctx.csrf_headers, **ctx.headers}
    req_body_bytes = None
    if req_method == "POST" and t_type == "list":
        body_tpl = copy.deepcopy(eff_cfg.get("request_body_template") or {})
        t_in = task.get("input") or {}
        pno = int(t_in.get("page", 1))

        def _set_nested(d: dict[str, Any], key_path: str, val: Any) -> None:
            parts = key_path.split(".")
            cur: Any = d
            for p in parts[:-1]:
                if not isinstance(cur.get(p), dict):
                    cur[p] = {}
                cur = cur[p]
            cur[parts[-1]] = val

        if "cursor" in t_in and eff_cfg.get("cursor_body_key"):
            _set_nested(body_tpl, str(eff_cfg["cursor_body_key"]), t_in["cursor"])
        elif eff_cfg.get("page_body_key"):
            _set_nested(body_tpl, str(eff_cfg["page_body_key"]), int(eff_cfg.get("page_base", 1)) + pno - 1)
        elif eff_cfg.get("offset_body_key"):
            _set_nested(body_tpl, str(eff_cfg["offset_body_key"]), (pno - 1) * int(eff_cfg.get("offset_step", 20)))

        ctype_hdr = next((str(v).lower() for k, v in req_headers.items() if k.lower() == "content-type"), "")
        is_form = eff_cfg.get("body_format") == "form" or "application/x-www-form-urlencoded" in ctype_hdr
        if is_form:
            req_body_bytes = urlencode([(str(k), "" if v is None else str(v)) for k, v in body_tpl.items()]).encode("utf-8")
            if "content-type" not in {k.lower() for k in req_headers}:
                req_headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            req_body_bytes = json.dumps(body_tpl, ensure_ascii=False).encode("utf-8")
            if "content-type" not in {k.lower() for k in req_headers}:
                req_headers["Content-Type"] = "application/json"
    elif req_method == "POST" and t_type == "detail":
        dtpl = dict(ctx.site_cfg.get("detail_body_template") or {})
        det_id = str(task.get("input", {}).get("id", ""))
        for dk, dv in list(dtpl.items()):
            if dv == "{id}":
                dtpl[dk] = det_id
        req_body_bytes = json.dumps(dtpl, ensure_ascii=False).encode("utf-8")
        if "content-type" not in {k.lower() for k in req_headers}:
            req_headers["Content-Type"] = "application/json"
    return req_method, req_headers, req_body_bytes


def _execute_single_task(
    ctx: _CollectionContext,
    task: dict[str, Any],
    *,
    forced_node_id: str | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Run one logical task with configured retries. Returns (ok, parsed_result)."""
    t_id = task["task_id"]
    t_type = task["task_type"]
    vi_val = (task.get("input") or {}).get("variant_index")
    t_channel = f"V{int(vi_val) + 1}" if vi_val is not None else "default"
    url = _build_task_url(task, ctx.site_cfg, ctx.run_cfg)
    if ctx.csrf_query_params:
        url = f"{url}{'&' if '?' in url else '?'}{urlencode(ctx.csrf_query_params)}"
    max_timeout_tries = ctx.timeout_retries + 1
    max_invalid_tries = ctx.invalid_retries + 1
    timeout_seen = 0
    invalid_seen = 0
    attempt_no = 0
    last_err_cat = None
    last_err_msg = None

    while True:
        attempt_no += 1
        attempt_id = f"{t_id}:attempt{attempt_no}"
        node_id = forced_node_id if (forced_node_id and forced_node_id in ctx.node_ids) else ctx.pick_node()
        started_at = utc_now_iso()
        start_ms = round(time.time() * 1000, 1)
        t0 = time.monotonic()
        http_status = None
        raw_rel_path = None
        response_bytes = 0
        status = "error"
        err_cat = None
        err_msg = None
        parsed_out = None
        with ctx.stats_lock:
            ctx.stats["site_requests"] += 1

        try:
            proxy_url = ctx.run_cfg.get("proxy_url") or ctx.node_proxy_map.get(node_id)
            if proxy_url and ("127.0.0.1" in url or "localhost" in url):
                proxy_url = None
            req_method, req_headers, req_body_bytes = _build_request_for_task(ctx, task)
            http_status, content_type, body = _http_fetch(
                url,
                headers=req_headers,
                timeout_sec=ctx.timeout_sec,
                proxy_url=proxy_url,
                method=req_method,
                body_bytes=req_body_bytes,
                cookie_jar=ctx.session_cookie_jar,
            )
            response_bytes = len(body.encode("utf-8", errors="replace"))
            if http_status == 200 and isinstance(ctx.decrypt_cfg, dict):
                try:
                    body = decrypt_response_body(body, ctx.decrypt_cfg, cached_iv=ctx.cached_iv)
                except Exception as dec_exc:
                    raise CollectorError("decrypt_error", f"Response decrypt failed: {dec_exc}") from dec_exc
            ext = "html" if ("html" in content_type.lower() or body.lstrip().startswith(("<!doctype", "<html"))) else "json"
            raw_filename = f"{t_id}_a{attempt_no}.{ext}"
            (ctx.raw_dir / raw_filename).write_text(body, encoding="utf-8")
            raw_rel_path = f"raw/{raw_filename}"
            parsed_out = (
                parse_list_response(task, body, ctx.site_cfg, http_status)
                if t_type == "list"
                else parse_detail_response(body, http_status)
            )
            status = "ok"
        except TimeoutError as exc:
            status, err_cat, err_msg = "timeout", "timeout", str(exc) or "timeout"
            timeout_seen += 1
        except CollectorError as exc:
            status = "invalid_response" if exc.category == "parse_error" else "error"
            err_cat, err_msg = exc.category, exc.message
            if exc.category == "parse_error":
                invalid_seen += 1
                with ctx.stats_lock:
                    ctx.stats["invalid_responses"] += 1
        except Exception as exc:
            status, err_cat, err_msg = "error", "executor_error", str(exc)

        duration_ms = int((time.monotonic() - t0) * 1000)
        end_ms = round(time.time() * 1000, 1)
        finished_at = utc_now_iso()
        attempt_rec = {
            "attempt_id": attempt_id, "task_id": t_id, "kind": t_type, "channel": t_channel,
            "page_index": task.get("page_index"), "attempt_no": attempt_no, "node_id": node_id,
            "started_at": started_at, "finished_at": finished_at, "start_ms": start_ms, "end_ms": end_ms,
            "duration_ms": duration_ms, "response_bytes": response_bytes, "http_status": http_status,
            "status": status, "error_category": err_cat, "error_message": err_msg, "raw_file": raw_rel_path,
            "redacted_request": {"url": redact_url(url), "headers": redact_dict(ctx.headers)},
        }
        with ctx.ledger._lock:
            ctx.ledger.attempts.append(attempt_rec)
            task["attempt_count"] = attempt_no

        if status == "ok":
            with ctx.ledger._lock:
                task["status"] = "completed"
                task["selected_attempt_id"] = attempt_id
                task["error_category"] = None
                task["error_message"] = None
            if timeout_seen > 0:
                with ctx.stats_lock:
                    ctx.stats["recovered_timeouts"] += 1
            if t_type == "detail":
                job_id = str(task["input"]["id"])
                with ctx.ledger._lock:
                    ctx.ledger.records.append(
                        {
                            "record_id": f"{ctx.target['source_id']}:{job_id}",
                            "source_id": ctx.target["source_id"],
                            "business_id": job_id,
                            "kind": "detail",
                            "task_id": t_id,
                            "attempt_id": attempt_id,
                            "location": attempt_id,
                            "collected_at": finished_at,
                            "payload": parsed_out,
                        }
                    )
            return True, parsed_out

        last_err_cat, last_err_msg = err_cat, err_msg
        if status == "timeout" and timeout_seen < max_timeout_tries:
            continue
        if status == "invalid_response" and invalid_seen < max_invalid_tries:
            continue
        break

    with ctx.ledger._lock:
        task["status"] = "failed"
        task["error_category"] = last_err_cat
        task["error_message"] = last_err_msg
    return False, None


def _run_offset_auto_pagination(ctx: _CollectionContext, registered_seeds: list[dict[str, Any]]) -> None:
    """Fetch P1 per variant, decide serial/parallel wave size, and collect remaining pages."""
    max_pages = int(ctx.site_cfg.get("pagination", {}).get("max_pages", 300))
    scope = ctx.target.get("scope", {})
    total_sum = 0
    any_declared = False

    for p1_task in registered_seeds:
        vi = p1_task["input"].get("variant_index")
        prefix = f"V{int(vi) + 1}_" if vi is not None else ""
        ch_name = f"V{int(vi) + 1}" if vi is not None else "default"
        ok1, parsed1 = _execute_single_task(ctx, p1_task, forced_node_id=ctx.node_ids[0])
        if not ok1 or parsed1 is None:
            ctx.pag_scheduler.decide(ch_name, None, delay_sec=ctx.delay_sec, dependent=ctx.has_csrf_cfg)
            ctx.execution_error = {
                "category": p1_task["error_category"] or "request_error",
                "message": p1_task["error_message"] or f"List task {p1_task['task_id']} failed",
            }
            continue
        ctx.stats["completed_pages"] += 1
        v_total = parsed1.get("declared_total")
        if v_total is not None and int(v_total) > 0:
            any_declared = True
            total_sum += int(v_total)
        exp1 = ctx.ledger.expand_list_result(
            p1_task, p1_task["selected_attempt_id"], parsed1, ctx.site_cfg, ctx.target, ctx.visited_cursors
        )
        ctx.detail_queue.extend(exp1["new_detail_tasks"])

        eff_v_cfg = _effective_list_site_cfg(p1_task, ctx.site_cfg)
        p1_items = parsed1.get("items") or []
        is_offset_mode = bool(eff_v_cfg.get("offset_param") or eff_v_cfg.get("offset_body_key"))
        step = (
            max(1, int(eff_v_cfg.get("offset_step", len(p1_items) or 20)))
            if is_offset_mode
            else max(1, len(p1_items) or int(eff_v_cfg.get("offset_step", 20)))
        )
        if scope.get("mode") == "window" and scope.get("pages"):
            total_pages: int | None = min(max_pages, int(scope["pages"]))
        elif v_total is not None and int(v_total) > 0:
            total_pages = min(max_pages, max(1, math.ceil(int(v_total) / step)))
        else:
            total_pages = None

        p1_att = next((a for a in ctx.ledger.attempts if a["attempt_id"] == p1_task.get("selected_attempt_id")), None)
        dec = ctx.pag_scheduler.decide(ch_name, total_pages, first=p1_att, delay_sec=ctx.delay_sec, dependent=ctx.has_csrf_cfg)
        ctx.actual_dispatch["list_parallelism"] = max(ctx.actual_dispatch["list_parallelism"], dec.window_size)

        if total_pages is not None:
            _run_known_total_pages(ctx, p1_task, vi, prefix, total_pages, dec.window_size)
        elif len(p1_items) >= step:
            _run_unknown_total_pages(ctx, p1_task, vi, prefix, p1_items, step, max_pages)

        ch_atts = [a for a in ctx.ledger.attempts if a.get("kind") == "list" and a.get("channel") == ch_name]
        ch_ids = {r["record_id"] for r in ctx.ledger.records if r.get("kind") == "list" and r.get("record_id") and str(r.get("task_id", "")).startswith(prefix)}
        ctx.pag_scheduler.record_actual(
            ch_name,
            compute_actual_metrics(ch_atts, expected_total=v_total, unique_count=len(ch_ids), pages=sum(1 for a in ch_atts if a.get("status") == "ok")),
        )

    if any_declared:
        ctx.stats["declared_total"] = total_sum


def _run_known_total_pages(
    ctx: _CollectionContext,
    p1_task: dict[str, Any],
    vi: Any,
    prefix: str,
    total_pages: int,
    wave_w: int,
) -> None:
    rem_tasks: list[dict[str, Any]] = []
    for pno in range(2, total_pages + 1):
        t_in = {"page": pno, **({"variant_index": vi} if vi is not None else {})}
        pt, _ = ctx.ledger.register_task(
            task_id=f"{prefix}P{pno}", task_type="list", task_input=t_in,
            parent_id=p1_task["task_id"], discovery_ref=f"{p1_task['task_id']}:total", page_index=pno,
        )
        rem_tasks.append(pt)
    if not rem_tasks:
        return
    if wave_w > 1:
        for w_start in range(0, len(rem_tasks), wave_w):
            wave = rem_tasks[w_start : w_start + wave_w]
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(wave)) as pool:
                futs = {}
                for w_idx, pt in enumerate(wave):
                    if ctx.delay_sec > 0 and w_idx > 0:
                        time.sleep(ctx.delay_sec)
                    futs[pool.submit(_execute_single_task, ctx, pt, forced_node_id=ctx.node_ids[w_idx % len(ctx.node_ids)])] = pt
                for fut in concurrent.futures.as_completed(futs):
                    pt = futs[fut]
                    ok_p, parsed_p = fut.result()
                    if not ok_p or parsed_p is None:
                        ctx.execution_error = {"category": pt["error_category"] or "request_error", "message": pt["error_message"] or f"List task {pt['task_id']} failed"}
                        continue
                    with ctx.stats_lock:
                        ctx.stats["completed_pages"] += 1
                    exp_p = ctx.ledger.expand_list_result(pt, pt["selected_attempt_id"], parsed_p, ctx.site_cfg, ctx.target, ctx.visited_cursors)
                    ctx.detail_queue.extend(exp_p["new_detail_tasks"])
            if ctx.delay_sec > 0 and (w_start + wave_w) < len(rem_tasks):
                time.sleep(ctx.delay_sec)
        return
    for pt in rem_tasks:
        if ctx.delay_sec > 0:
            time.sleep(ctx.delay_sec)
        ok_p, parsed_p = _execute_single_task(ctx, pt, forced_node_id=ctx.node_ids[0])
        if not ok_p or parsed_p is None:
            ctx.execution_error = {"category": pt["error_category"] or "request_error", "message": pt["error_message"] or f"List task {pt['task_id']} failed"}
            break
        ctx.stats["completed_pages"] += 1
        exp_p = ctx.ledger.expand_list_result(pt, pt["selected_attempt_id"], parsed_p, ctx.site_cfg, ctx.target, ctx.visited_cursors)
        ctx.detail_queue.extend(exp_p["new_detail_tasks"])


def _run_unknown_total_pages(
    ctx: _CollectionContext,
    p1_task: dict[str, Any],
    vi: Any,
    prefix: str,
    p1_items: list[Any],
    step: int,
    max_pages: int,
) -> None:
    seen_v_ids = {rid for it in p1_items if (rid := extract_item_id(it, ctx.site_cfg.get("item_id_field", "id")))}
    for pno in range(2, max_pages + 1):
        if ctx.delay_sec > 0:
            time.sleep(ctx.delay_sec)
        t_in = {"page": pno, **({"variant_index": vi} if vi is not None else {})}
        pt, _ = ctx.ledger.register_task(
            task_id=f"{prefix}P{pno}", task_type="list", task_input=t_in,
            parent_id=p1_task["task_id"], discovery_ref=f"{p1_task['task_id']}:auto", page_index=pno,
        )
        ok_p, parsed_p = _execute_single_task(ctx, pt, forced_node_id=ctx.node_ids[0])
        if not ok_p or parsed_p is None:
            ctx.execution_error = {"category": pt["error_category"] or "request_error", "message": pt["error_message"] or f"List task {pt['task_id']} failed"}
            break
        ctx.stats["completed_pages"] += 1
        p_items = parsed_p.get("items") or []
        if not p_items:
            break
        cur_ids = {rid for it in p_items if (rid := extract_item_id(it, ctx.site_cfg.get("item_id_field", "id")))}
        if cur_ids and cur_ids.issubset(seen_v_ids):
            break
        seen_v_ids.update(cur_ids)
        exp_p = ctx.ledger.expand_list_result(pt, pt["selected_attempt_id"], parsed_p, ctx.site_cfg, ctx.target, ctx.visited_cursors)
        ctx.detail_queue.extend(exp_p["new_detail_tasks"])
        if len(p_items) < step:
            break


def _run_page_or_cursor_pagination(
    ctx: _CollectionContext,
    registered_seeds: list[dict[str, Any]],
    pagination_mode: str,
) -> None:
    if pagination_mode == "page" and ctx.actual_dispatch["list_parallelism"] > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=ctx.actual_dispatch["list_parallelism"]) as pool:
            futs = {pool.submit(_execute_single_task, ctx, t): t for t in registered_seeds}
            for fut in concurrent.futures.as_completed(futs):
                t = futs[fut]
                ok, parsed = fut.result()
                if not ok or parsed is None:
                    ctx.execution_error = {"category": t["error_category"] or "request_error", "message": t["error_message"] or f"List task {t['task_id']} failed"}
                    continue
                with ctx.stats_lock:
                    ctx.stats["completed_pages"] += 1
                    if parsed.get("declared_total") is not None:
                        ctx.stats["declared_total"] = parsed["declared_total"]
                exp = ctx.ledger.expand_list_result(t, t["selected_attempt_id"], parsed, ctx.site_cfg, ctx.target, ctx.visited_cursors)
                ctx.detail_queue.extend(exp["new_detail_tasks"])
        return

    queue = list(registered_seeds)
    while queue:
        cur_task = queue.pop(0)
        ok, parsed = _execute_single_task(ctx, cur_task)
        if not ok or parsed is None:
            ctx.execution_error = {"category": cur_task["error_category"] or "request_error", "message": cur_task["error_message"] or f"List task {cur_task['task_id']} failed"}
            break
        ctx.stats["completed_pages"] += 1
        if parsed.get("declared_total") is not None:
            ctx.stats["declared_total"] = parsed["declared_total"]
        exp = ctx.ledger.expand_list_result(cur_task, cur_task["selected_attempt_id"], parsed, ctx.site_cfg, ctx.target, ctx.visited_cursors)
        ctx.detail_queue.extend(exp["new_detail_tasks"])
        if exp["pagination_error"]:
            ctx.execution_error = exp["pagination_error"]
            break
        if exp["next_task"] is not None:
            queue.append(exp["next_task"])


def _run_detail_tasks(ctx: _CollectionContext) -> None:
    if not ctx.detail_queue:
        return
    workers = ctx.actual_dispatch["details_parallelism"]
    if workers <= 1:
        for d_task in ctx.detail_queue:
            ok, _ = _execute_single_task(ctx, d_task)
            if not ok and ctx.execution_error is None:
                ctx.execution_error = {"category": d_task["error_category"] or "request_error", "message": d_task["error_message"] or f"Detail task {d_task['task_id']} failed"}
        return
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_execute_single_task, ctx, d_task): d_task for d_task in ctx.detail_queue}
        for fut in concurrent.futures.as_completed(futs):
            d_task = futs[fut]
            ok, _ = fut.result()
            if not ok and ctx.execution_error is None:
                ctx.execution_error = {"category": d_task["error_category"] or "request_error", "message": d_task["error_message"] or f"Detail task {d_task['task_id']} failed"}


def run_collection(
    package_dir: Path,
    target: dict[str, Any],
    site_cfg: dict[str, Any],
    dispatch_cfg: dict[str, Any],
    run_cfg: dict[str, Any],
    batch_dir: Path,
) -> dict[str, Any]:
    """Execute full collection for a batch and persist tasks, attempts, raw files, records."""
    manifest = json.loads((package_dir / "manifest.json").read_text(encoding="utf-8"))
    missing_caps = sorted(set(manifest.get("required_capabilities", ["http"])) - set(run_cfg.get("capabilities", ["http"])))
    raw_dir = batch_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    ledger = TaskLedger()

    if missing_caps:
        write_jsonl(batch_dir / "tasks.jsonl", [])
        write_jsonl(batch_dir / "attempts.jsonl", [])
        write_jsonl(batch_dir / "records.jsonl", [])
        return {
            "completed": False,
            "execution_error": {"category": "environment_error", "message": f"Missing required runtime capabilities before requests: {missing_caps}"},
            "declared_total": None, "completed_pages": 0, "site_requests": 0,
            "recovered_timeouts": 0, "invalid_responses": 0, "edges": [], "actual_dispatch": {},
        }

    cfg = _resolve_dispatch_and_nodes(target, site_cfg, dispatch_cfg, run_cfg)
    pag_scheduler = PaginationScheduler(
        source_id=str(target.get("source_id") or "unknown"),
        runs_dir=batch_dir.parent,
        nodes=tuple(cfg["node_ids"]),
        scheduling=cfg["pag_sched_cfg"],
        independent=cfg["pag_independent"],
    )

    if run_cfg.get("reset_mock_server") and run_cfg.get("base_url_override"):
        try:
            req = urllib.request.Request(run_cfg["base_url_override"].rstrip("/") + "/__reset", data=b"{}", method="POST")
            urllib.request.urlopen(req, timeout=5.0).read()
        except Exception:
            logger.debug("Optional mock server reset skipped", exc_info=True)

    if site_cfg.get("collection_mode") == "mokahr_cdp":
        return _run_mokahr_cdp_collection(
            target, site_cfg, run_cfg, batch_dir, raw_dir, ledger,
            pag_scheduler, cfg["actual_dispatch"], cfg["delay_sec"],
        )

    ctx = _CollectionContext(
        target=target, site_cfg=site_cfg, run_cfg=run_cfg, batch_dir=batch_dir, raw_dir=raw_dir,
        ledger=ledger, pag_scheduler=pag_scheduler, actual_dispatch=cfg["actual_dispatch"],
        node_ids=cfg["node_ids"], node_proxy_map=cfg["node_proxy_map"],
        timeout_retries=cfg["timeout_retries"], invalid_retries=cfg["invalid_retries"],
        timeout_sec=cfg["timeout_sec"], headers=cfg["headers"], delay_sec=cfg["delay_sec"],
        has_csrf_cfg=bool(site_cfg.get("csrf_handshake")),
    )
    sec_err = _prepare_session_security(ctx)
    if sec_err is not None:
        return sec_err

    registered_seeds = [
        ledger.register_task(task_id=st["task_id"], task_type=st["task_type"], task_input=st["input"], page_index=st.get("page_index"))[0]
        for st in seed_tasks(site_cfg, target)
    ]
    pagination_mode = site_cfg.get("pagination", {}).get("mode", "cursor")
    if pagination_mode == "offset_auto":
        _run_offset_auto_pagination(ctx, registered_seeds)
    else:
        _run_page_or_cursor_pagination(ctx, registered_seeds, pagination_mode)
    _run_detail_tasks(ctx)

    ordered_tasks = [ledger.tasks[tid] for tid in ledger.task_order]
    write_jsonl(batch_dir / "tasks.jsonl", ordered_tasks)
    write_jsonl(batch_dir / "attempts.jsonl", ledger.attempts)
    write_jsonl(batch_dir / "records.jsonl", ledger.records)

    all_tasks_ok = all(t["status"] == "completed" for t in ordered_tasks) and ctx.execution_error is None
    if not pag_scheduler.decisions:
        pag_scheduler.decide(
            "default", ctx.stats["completed_pages"] or len(registered_seeds),
            delay_sec=ctx.delay_sec, dependent=ctx.has_csrf_cfg or pagination_mode in ("cursor", "item_cursor"),
        )
        list_atts = [a for a in ledger.attempts if a.get("kind") == "list"]
        list_ids = {r["record_id"] for r in ledger.records if r.get("kind") == "list" and r.get("record_id")}
        pag_scheduler.record_actual(
            "default",
            compute_actual_metrics(list_atts, expected_total=ctx.stats["declared_total"], unique_count=len(list_ids), pages=ctx.stats["completed_pages"]),
        )
    return {
        "completed": all_tasks_ok, "execution_error": ctx.execution_error,
        "declared_total": ctx.stats["declared_total"], "completed_pages": ctx.stats["completed_pages"],
        "site_requests": ctx.stats["site_requests"], "recovered_timeouts": ctx.stats["recovered_timeouts"],
        "invalid_responses": ctx.stats["invalid_responses"], "edges": ledger.edges,
        "actual_dispatch": ctx.actual_dispatch, "pagination_decision": pag_scheduler.result(),
    }
