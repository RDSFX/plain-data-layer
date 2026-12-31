"""Pure-stdlib HTTP fetching, task seeding, response parsing, URL building, and idempotent TaskLedger."""

from __future__ import annotations

import http.client
import http.cookiejar
import socket
import threading
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlencode

from .diagnostics import classify_http_response
from .utils import (
    extract_embedded_json,
    extract_html_table_rows,
    extract_item_id,
    parse_json_or_jsonp,
    read_dotted_path,
    utc_now_iso,
)


class CollectorError(Exception):
    def __init__(self, category: str, message: str, *, stop_retry: bool = False):
        super().__init__(message)
        self.category = category
        self.message = message
        self.stop_retry = stop_retry


def _http_fetch(
    url: str,
    headers: dict[str, str] | None = None,
    timeout_sec: float = 10.0,
    proxy_url: str | None = None,
    method: str = "GET",
    body_bytes: bytes | None = None,
    cookie_jar: http.cookiejar.CookieJar | None = None,
) -> tuple[int, str, str]:
    eff_headers = dict(headers or {})
    if "user-agent" not in {k.lower() for k in eff_headers}:
        eff_headers["User-Agent"] = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    req = urllib.request.Request(url, data=body_bytes, headers=eff_headers, method=method.upper())
    handlers: list[Any] = []
    if cookie_jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookie_jar))
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            status = getattr(resp, "status", 200)
            content_type = resp.headers.get("Content-Type", "")
            body = resp.read().decode("utf-8", errors="replace")
            return status, content_type, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        if exc.code == 504 or exc.code == 408:
            raise TimeoutError(f"HTTP {exc.code} timeout") from exc
        return exc.code, exc.headers.get("Content-Type", "") if exc.headers else "", body
    except (socket.timeout, TimeoutError, http.client.IncompleteRead, http.client.RemoteDisconnected) as exc:
        raise TimeoutError(str(exc) or "request timed out") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            raise TimeoutError(str(exc.reason)) from exc
        raise CollectorError("network_error", f"URLError: {exc.reason}") from exc


def _effective_list_site_cfg(task: dict[str, Any], site_cfg: dict[str, Any]) -> dict[str, Any]:
    variants = site_cfg.get("list_variants")
    t_in = task.get("input") or {}
    if isinstance(variants, list) and "variant_index" in t_in:
        vi = int(t_in["variant_index"])
        if 0 <= vi < len(variants) and isinstance(variants[vi], dict):
            merged = dict(site_cfg)
            merged.update(variants[vi])
            return merged
    return site_cfg


def seed_tasks(site_cfg: dict[str, Any], target: dict[str, Any]) -> list[dict[str, Any]]:
    """Generate initial logical tasks (L1 for cursor chain, or P1..Pn for independent page mode)."""
    pagination = site_cfg.get("pagination", {})
    mode = pagination.get("mode", "cursor")
    if mode == "offset_auto":
        variants = site_cfg.get("list_variants")
        if isinstance(variants, list) and len(variants) > 0:
            return [
                {
                    "task_id": f"V{vi + 1}_P1",
                    "task_type": "list",
                    "page_index": 1,
                    "input": {"page": 1, "variant_index": vi},
                    "parents": [],
                    "discovery_refs": [],
                }
                for vi in range(len(variants))
            ]
        return [
            {
                "task_id": "P1",
                "task_type": "list",
                "page_index": 1,
                "input": {"page": 1},
                "parents": [],
                "discovery_refs": [],
            }
        ]
    if mode in ("page", "offset_query"):
        pages = pagination.get("pages") or list(range(1, int(target.get("scope", {}).get("pages", 1)) + 1))
        variants = site_cfg.get("list_variants")
        if isinstance(variants, list) and len(variants) > 0:
            tasks = []
            for vi, var in enumerate(variants):
                v_pages = (var.get("pages") if isinstance(var, dict) else None) or pages
                for idx, page_no in enumerate(v_pages, start=1):
                    tasks.append(
                        {
                            "task_id": f"V{vi + 1}_P{idx}",
                            "task_type": "list",
                            "page_index": idx,
                            "input": {"page": page_no, "variant_index": vi},
                            "parents": [],
                            "discovery_refs": [],
                        }
                    )
            return tasks
        tasks = []
        for idx, page_no in enumerate(pages, start=1):
            tasks.append(
                {
                    "task_id": f"P{idx}",
                    "task_type": "list",
                    "page_index": idx,
                    "input": {"page": page_no},
                    "parents": [],
                    "discovery_refs": [],
                }
            )
        return tasks

    # Default cursor / item_cursor chain: only L1 initially (never guess future cursors)
    return [
        {
            "task_id": "L1",
            "task_type": "list",
            "page_index": 1,
            "input": {"start": True},
            "parents": [],
            "discovery_refs": [],
        }
    ]


def parse_list_response(
    task: dict[str, Any],
    raw_text: str,
    site_cfg: dict[str, Any],
    http_status: int,
) -> dict[str, Any]:
    """Parse list page response into items, total, pagination info, or raise structured parse error."""
    if http_status != 200:
        diag = classify_http_response(http_status, raw_text)
        raise CollectorError(
            diag["category"],
            f"HTTP {http_status} ({diag['category']}" + (f": {diag['signal']}" if diag["signal"] else "") + ")",
            stop_retry=diag["stop_retry"],
        )

    is_first = bool(task.get("input", {}).get("start"))
    first_format = site_cfg.get("first_page_format", "json")
    selector = site_cfg.get("selector", "script#jobs")

    if first_format == "html_table":
        rows = extract_html_table_rows(raw_text)
        if not rows:
            raise CollectorError("parse_error", "No valid HTML table rows (>=2) extracted")
        return {
            "items": rows,
            "declared_total": None,
            "has_next": False,
            "next_cursor": None,
            "raw_data": {"items": rows},
        }

    try:
        use_embedded = (
            first_format == "embedded_json"
            and (
                is_first
                or site_cfg.get("page_format") == "embedded_json"
                or raw_text.lstrip().startswith("<")
            )
        )
        if use_embedded:
            data = extract_embedded_json(raw_text, selector)
        else:
            data = parse_json_or_jsonp(raw_text)
    except Exception as exc:
        raise CollectorError("parse_error", f"Failed to parse response body: {exc}") from exc

    if isinstance(data, list):
        data = {"items": data, "total": len(data)}

    if not isinstance(data, dict):
        raise CollectorError("parse_error", "Parsed payload must be a JSON object")

    items_path = site_cfg.get("items_path", "items")
    if items_path in ("", ".", "$"):
        items_path = "items"
    found_items, items = read_dotted_path(data, items_path)
    if not found_items or not isinstance(items, list):
        raise CollectorError("parse_error", f"Missing required items array at '{items_path}'")

    total_path = site_cfg.get("total_path", "total")
    found_total, total_val = read_dotted_path(data, str(total_path)) if total_path else (False, None)
    try:
        declared_total = int(total_val) if (found_total and total_val is not None) else None
    except (TypeError, ValueError):
        declared_total = None

    has_next_path = site_cfg.get("has_next_path", "has_next")
    next_path = site_cfg.get("next_path", "next")
    found_has_next, has_next_val = read_dotted_path(data, str(has_next_path)) if has_next_path else (False, None)
    _, next_cursor = read_dotted_path(data, str(next_path)) if next_path else (False, None)

    pag_cfg = site_cfg.get("pagination", {}) if isinstance(site_cfg.get("pagination"), dict) else {}
    if pag_cfg.get("mode") == "item_cursor":
        c_field = str(pag_cfg.get("cursor_source_field") or "time")
        direction = str(pag_cfg.get("direction") or "older").lower()
        selector = str(pag_cfg.get("cursor_selector") or ("min" if direction == "older" else "last")).lower()
        vals: list[str] = []
        for it in items:
            if isinstance(it, dict):
                ok_c, cv = read_dotted_path(it, c_field)
                if ok_c and cv is not None and str(cv).strip():
                    vals.append(str(cv).strip())
        if vals:
            next_cursor = min(vals) if selector == "min" else (max(vals) if selector == "max" else vals[-1])
            cur_cursor = (task.get("input") or {}).get("cursor")
            cur_s = str(cur_cursor).strip() if cur_cursor is not None else ""
            if cur_s and (
                next_cursor == cur_s
                or (direction == "older" and next_cursor >= cur_s)
                or (direction == "newer" and next_cursor <= cur_s)
            ):
                has_next = False
                next_cursor = None
            else:
                has_next = True
        else:
            has_next = False
            next_cursor = None
    elif found_has_next:
        has_next = bool(has_next_val)
    else:
        has_next = next_cursor is not None and str(next_cursor).strip() != ""

    return {
        "items": items,
        "declared_total": declared_total,
        "has_next": has_next,
        "next_cursor": next_cursor,
        "raw_data": data,
    }


def parse_detail_response(raw_text: str, http_status: int) -> dict[str, Any]:
    if http_status != 200:
        diag = classify_http_response(http_status, raw_text)
        raise CollectorError(
            diag["category"],
            f"Detail HTTP {http_status} ({diag['category']}" + (f": {diag['signal']}" if diag["signal"] else "") + ")",
            stop_retry=diag["stop_retry"],
        )
    try:
        data = parse_json_or_jsonp(raw_text)
    except Exception as exc:
        raise CollectorError("parse_error", f"Failed to parse detail JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise CollectorError("parse_error", "Detail payload must be a JSON object")
    return data


class TaskLedger:
    """Idempotent task & discovery graph manager (satisfies A17 multi-parent & no duplicate tasks)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.tasks: dict[str, dict[str, Any]] = {}
        self.task_order: list[str] = []
        self.expanded_keys: set[tuple[str, str]] = set()
        self.edges: list[list[str]] = []
        self._edge_set: set[tuple[str, str]] = set()
        self.attempts: list[dict[str, Any]] = []
        self.records: list[dict[str, Any]] = []

    def register_task(
        self,
        task_id: str,
        task_type: str,
        task_input: dict[str, Any],
        parent_id: str | None = None,
        discovery_ref: str | None = None,
        page_index: int | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Register or merge a logical task. Returns (task, is_new)."""
        with self._lock:
            is_new = task_id not in self.tasks
            if is_new:
                task = {
                    "task_id": task_id,
                    "task_type": task_type,
                    "page_index": page_index,
                    "input": task_input,
                    "parents": [],
                    "discovery_refs": [],
                    "status": "pending",
                    "selected_attempt_id": None,
                    "attempt_count": 0,
                    "error_category": None,
                    "error_message": None,
                }
                self.tasks[task_id] = task
                self.task_order.append(task_id)
            else:
                task = self.tasks[task_id]

            if parent_id:
                if parent_id not in task["parents"]:
                    task["parents"].append(parent_id)
                edge = (parent_id, task_id)
                if edge not in self._edge_set:
                    self._edge_set.add(edge)
                    self.edges.append([parent_id, task_id])
            if discovery_ref and discovery_ref not in task["discovery_refs"]:
                task["discovery_refs"].append(discovery_ref)
            return task, is_new

    def expand_list_result(
        self,
        parent_task: dict[str, Any],
        attempt_id: str,
        parsed: dict[str, Any],
        site_cfg: dict[str, Any],
        target: dict[str, Any],
        visited_cursors: set[str],
    ) -> dict[str, Any]:
        """Idempotently expand a verified list task response into next-page & detail tasks."""
        parent_id = parent_task["task_id"]
        expand_key = (parent_id, attempt_id)
        with self._lock:
            already_expanded = expand_key in self.expanded_keys
            if already_expanded:
                return {"skipped_duplicate_expand": True, "next_task": None, "new_detail_tasks": [], "pagination_error": None}
            self.expanded_keys.add(expand_key)

        source_id = target["source_id"]
        id_field = site_cfg.get("item_id_field", "id")
        details_required = bool(site_cfg.get("details_required", False))
        detail_prefix = site_cfg.get("detail_task_prefix", "D")
        collected_at = utc_now_iso()

        new_detail_tasks: list[dict[str, Any]] = []
        for row_idx, item in enumerate(parsed["items"], start=1):
            raw_id = extract_item_id(item, id_field)
            location = f"{parent_id}:row{row_idx}"
            rec_id = f"{source_id}:{raw_id}" if raw_id else None
            with self._lock:
                self.records.append(
                    {
                        "record_id": rec_id,
                        "source_id": source_id,
                        "business_id": raw_id,
                        "kind": "list",
                        "task_id": parent_id,
                        "attempt_id": attempt_id,
                        "location": location,
                        "collected_at": collected_at,
                        "payload": item,
                    }
                )
            if details_required and raw_id:
                job_id = raw_id
                # Stable detail task ID: D01 for J01 when Jxx pattern, else D_<id>
                if job_id.startswith("J") and job_id[1:].isdigit():
                    detail_task_id = f"{detail_prefix}{job_id[1:]}"
                else:
                    detail_task_id = f"{detail_prefix}_{job_id}"
                d_task, is_new = self.register_task(
                    task_id=detail_task_id,
                    task_type="detail",
                    task_input={"id": job_id},
                    parent_id=parent_id,
                    discovery_ref=location,
                )
                if is_new:
                    new_detail_tasks.append(d_task)

        # Pagination expansion
        pagination_mode = site_cfg.get("pagination", {}).get("mode", "cursor")
        scope = target.get("scope", {})
        max_pages = scope.get("pages") if scope.get("mode") == "window" else site_cfg.get("pagination", {}).get("max_pages", 100)
        cur_page = parent_task.get("page_index") or 1
        next_task = None
        pagination_error = None

        if pagination_mode in ("cursor", "item_cursor"):
            if scope.get("mode") == "window" and max_pages is not None and cur_page >= int(max_pages):
                # Reached target window page bound cleanly; stop even if next cursor exists
                pass
            elif parsed["has_next"]:
                cursor = parsed["next_cursor"]
                if cursor is None or str(cursor).strip() == "":
                    if pagination_mode == "cursor":
                        pagination_error = {
                            "category": "pagination_error",
                            "message": "分页声明仍有下一页但缺少游标。",
                        }
                else:
                    cursor_str = str(cursor)
                    if cursor_str in visited_cursors:
                        if pagination_mode == "cursor":
                            pagination_error = {
                                "category": "pagination_error",
                                "message": "游标重复，不能证明到达终点。",
                            }
                    elif max_pages is not None and cur_page >= int(max_pages):
                        if pagination_mode == "cursor":
                            pagination_error = {
                                "category": "pagination_error",
                                "message": f"达到安全页数上限 ({max_pages}) 但未到达终点。",
                            }
                    else:
                        visited_cursors.add(cursor_str)
                        next_page_idx = cur_page + 1
                        next_task_id = f"L{next_page_idx}"
                        next_task, _ = self.register_task(
                            task_id=next_task_id,
                            task_type="list",
                            task_input={"cursor": cursor_str},
                            parent_id=parent_id,
                            discovery_ref=f"{parent_id}:next",
                            page_index=next_page_idx,
                        )

        return {
            "skipped_duplicate_expand": False,
            "next_task": next_task,
            "new_detail_tasks": new_detail_tasks,
            "pagination_error": pagination_error,
        }


def _build_task_url(task: dict[str, Any], site_cfg: dict[str, Any], run_cfg: dict[str, Any]) -> str:
    t_type = task["task_type"]
    eff_cfg = _effective_list_site_cfg(task, site_cfg) if t_type == "list" else site_cfg
    base_url = (run_cfg.get("base_url_override") or eff_cfg.get("base_url") or "").rstrip("/")
    t_in = task["input"]
    if t_type == "list":
        pag_cfg = eff_cfg.get("pagination") if isinstance(eff_cfg.get("pagination"), dict) else {}
        if t_in.get("start"):
            ep = eff_cfg.get("start_endpoint") or eff_cfg.get("page_endpoint") or "/open"
            return f"{base_url}{ep}"
        if "cursor" in t_in:
            ep = eff_cfg.get("cursor_endpoint", eff_cfg.get("page_endpoint", "/api/list"))
            if str(eff_cfg.get("http_method", "GET")).upper() == "POST" and (eff_cfg.get("cursor_body_key") or pag_cfg.get("cursor_body_key")):
                return f"{base_url}{ep}"
            param = eff_cfg.get("cursor_param") or pag_cfg.get("cursor_param") or "cursor"
            sep = "&" if "?" in ep else "?"
            return f"{base_url}{ep}{sep}{urlencode({param: t_in['cursor']})}"
        if "page" in t_in:
            ep = eff_cfg.get("page_endpoint", "/api/list")
            if str(eff_cfg.get("http_method", "GET")).upper() == "POST":
                return f"{base_url}{ep}"
            sep = "&" if "?" in ep else "?"
            off_param = eff_cfg.get("offset_param") or pag_cfg.get("offset_param")
            if off_param:
                step = int(eff_cfg.get("offset_step") or pag_cfg.get("offset_step") or pag_cfg.get("page_size") or 20)
                start_off = int(eff_cfg.get("start_offset") or pag_cfg.get("start_offset") or 0)
                params_q: dict[str, Any] = {off_param: start_off + (int(t_in["page"]) - 1) * step}
                lim_param = eff_cfg.get("limit_param") or pag_cfg.get("limit_param")
                if lim_param:
                    params_q[lim_param] = step
                return f"{base_url}{ep}{sep}{urlencode(params_q)}"
            if eff_cfg.get("page_param"):
                param = eff_cfg["page_param"]
                page_val = int(eff_cfg.get("page_base", 1)) + int(t_in["page"]) - 1
                return f"{base_url}{ep}{sep}{urlencode({param: page_val})}"
            return f"{base_url}{ep}"
    elif t_type == "detail":
        ep_tpl = site_cfg.get("detail_endpoint", "/api/detail/{id}")
        ep = ep_tpl.format(id=t_in["id"]) if "{id}" in ep_tpl else ep_tpl
        return ep if ep.startswith("http") else f"{base_url}{ep}"
    raise CollectorError("config_error", f"Cannot build URL for task {task['task_id']}")
