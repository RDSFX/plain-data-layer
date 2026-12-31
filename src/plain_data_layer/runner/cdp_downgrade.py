"""Pure-stdlib HTTP L0/L1 replay, CSRF handshake, page-2 mutation, and downgrade verification."""

from __future__ import annotations

import copy
import http.cookiejar
import json
import logging
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .cdp_mapping import (
    _extract_list_candidates,
    _find_detail_require_path,
    _is_encrypted_json_envelope,
    _read_dotted,
    build_detail_config_from_capture,
    infer_mapping_from_sample,
)
from .diagnostics import classify_http_response
from .utils import extract_item_id, is_jsonp_text, parse_json_or_jsonp

logger = logging.getLogger(__name__)


def _http_request_raw(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body_bytes: bytes | None = None,
    timeout_sec: float = 20.0,
    proxy_url: str | None = None,
    cookie_jar: http.cookiejar.CookieJar | None = None,
) -> tuple[int, str, str]:
    hdrs = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        **(headers or {}),
    }
    handlers: list[Any] = []
    if cookie_jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookie_jar))
    if proxy_url and "127.0.0.1" not in url and "localhost" not in url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    opener = urllib.request.build_opener(*handlers)
    last_res: tuple[int, str, str] = (0, "", "NETWORK_ERROR: unknown")
    for attempt in range(2):
        req = urllib.request.Request(url, data=body_bytes, headers=hdrs, method=method.upper())
        try:
            with opener.open(req, timeout=timeout_sec) as resp:
                status = getattr(resp, "status", 200)
                ctype = resp.headers.get("Content-Type", "")
                text = resp.read().decode("utf-8", errors="replace")
                # Retry once on transient cross-border mid-stream truncation of JSON responses
                if attempt == 0 and status == 200 and "json" in ctype.lower():
                    try:
                        json.loads(text)
                    except Exception:
                        time.sleep(0.4)
                        last_res = (status, ctype, text)
                        continue
                return status, ctype, text
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
            return exc.code, ctype, body
        except Exception as exc:
            last_res = (0, "", f"NETWORK_ERROR: {exc}")
            if attempt == 0:
                time.sleep(0.4)
                continue
            return last_res
    return last_res

_VOLATILE_OR_SENSITIVE_X_HEADERS = (
    "x-request-id", "x-trace-id", "x-correlation-id", "x-forwarded-", "x-real-ip",
    "x-b3-", "x-amzn-", "x-client-data", "x-csrf-token", "x-csrf", "x-xsrf-token",
)


def _filter_safe_replay_headers(raw_hdrs: dict[str, Any] | None, *, include_csrf: bool = False) -> dict[str, str]:
    """Preserve standard & non-sensitive custom x-* app headers (e.g. X-AppKey, X-UserType, website-path)."""
    out: dict[str, str] = {}
    for k, v in (raw_hdrs or {}).items():
        if not isinstance(k, str) or not isinstance(v, str) or not v.strip():
            continue
        kl = k.lower()
        if kl in (
            "content-type", "accept", "referer", "origin", "use-http-status",
            "website-path", "portal-channel", "x-requested-with",
        ):
            out[k] = v
        elif include_csrf and kl in ("x-csrf-token", "x-csrf", "x-xsrf-token"):
            out[k] = v
        elif kl.startswith("x-") and not any(kl == b or kl.startswith(b) for b in _VOLATILE_OR_SENSITIVE_X_HEADERS):
            if len(v) <= 256:
                out[k] = v
    return out


def _set_dotted_key(obj: dict[str, Any], dotted_key: str, value: Any) -> None:
    parts = dotted_key.split(".")
    cur: Any = obj
    for p in parts[:-1]:
        if not isinstance(cur.get(p), dict):
            cur[p] = {}
        cur = cur[p]
    cur[parts[-1]] = value

def _mutate_page2_request(
    url: str,
    method: str,
    post_data: str | None,
) -> tuple[str | None, str | None, dict[str, Any] | None]:
    """Try building a page-2 request by incrementing known page/offset keys in query or JSON body."""
    m = method.upper()
    _PAGE_KEYS = (
        "page", "pageindex", "pageno", "pagenum", "currentpage", "page_index",
        "page_no", "page_num", "current", "currpage", "curpage", "pagenumber",
    )
    if m == "GET":
        u = urlsplit(url)
        pairs = parse_qsl(u.query, keep_blank_values=True)
        for idx, (k, v) in enumerate(pairs):
            kl = k.lower()
            if kl in _PAGE_KEYS and v.isdigit():
                new_pairs = list(pairs)
                new_pairs[idx] = (k, str(int(v) + 1))
                return urlunsplit((u.scheme, u.netloc, u.path, urlencode(new_pairs), "")), None, {"kind": "query_page", "param": k, "page_base": int(v)}
            if kl in ("offset", "start") and v.isdigit():
                step = 20
                for ok, ov in pairs:
                    if ok.lower() in ("limit", "pagesize", "size", "count") and ov.isdigit():
                        step = int(ov)
                        break
                new_pairs = list(pairs)
                new_pairs[idx] = (k, str(int(v) + step))
                return urlunsplit((u.scheme, u.netloc, u.path, urlencode(new_pairs), "")), None, {"kind": "query_offset", "param": k, "step": step}
        return None, None, None

    if m == "POST" and post_data:
        stripped_pd = post_data.strip()
        # Form-urlencoded POST body support (e.g. page=1&size=20)
        if not stripped_pd.startswith("{") and "=" in stripped_pd:
            pairs = parse_qsl(stripped_pd, keep_blank_values=True)
            if pairs:
                for idx, (k, v) in enumerate(pairs):
                    kl = k.lower()
                    if kl in _PAGE_KEYS and v.isdigit():
                        new_pairs = list(pairs)
                        new_pairs[idx] = (k, str(int(v) + 1))
                        return url, urlencode(new_pairs), {
                            "kind": "form_page",
                            "param": k,
                            "page_base": int(v),
                            "base_body": dict(pairs),
                            "body_format": "form",
                        }
                    if kl in ("offset", "start") and v.isdigit():
                        step = 20
                        for ok, ov in pairs:
                            if ok.lower() in ("limit", "pagesize", "size", "count") and ov.isdigit():
                                step = int(ov)
                                break
                        new_pairs = list(pairs)
                        new_pairs[idx] = (k, str(int(v) + step))
                        return url, urlencode(new_pairs), {
                            "kind": "form_offset",
                            "param": k,
                            "step": step,
                            "base_body": dict(pairs),
                            "body_format": "form",
                        }
            return None, None, None
        try:
            obj = json.loads(post_data)
        except Exception:
            return None, None, None
        if not isinstance(obj, dict):
            return None, None, None
        def _find_body_pag(d: dict[str, Any], prefix: str = "") -> tuple[str | None, str | None, dict[str, Any] | None]:
            for k in list(d.keys()):
                kl = k.lower()
                v = d[k]
                full_k = f"{prefix}.{k}" if prefix else k
                if kl in _PAGE_KEYS and isinstance(v, int) and not isinstance(v, bool):
                    obj2 = copy.deepcopy(obj)
                    _set_dotted_key(obj2, full_k, v + 1)
                    return url, json.dumps(obj2, ensure_ascii=False), {"kind": "body_page", "param": full_k, "page_base": v, "base_body": obj}
                if kl in ("offset", "start") and isinstance(v, int) and not isinstance(v, bool):
                    step = 20
                    for ok in ("limit", "pageSize", "page_size", "size", "count", "PageSize"):
                        if isinstance(d.get(ok), int) and d[ok] > 0:
                            step = d[ok]
                            break
                    obj2 = copy.deepcopy(obj)
                    _set_dotted_key(obj2, full_k, v + step)
                    return url, json.dumps(obj2, ensure_ascii=False), {"kind": "body_offset", "param": full_k, "step": step, "base_body": obj}
            if prefix.count(".") < 2:
                for k, v in d.items():
                    if isinstance(v, dict) and k.lower() in (
                        "page", "pagination", "pageinfo", "pager", "pageparam", "paging",
                        "variables", "params", "filter", "query", "search", "payload", "data",
                    ):
                        res = _find_body_pag(v, prefix=f"{prefix}.{k}" if prefix else k)
                        if res[0]:
                            return res
            return None, None, None

        return _find_body_pag(obj)
    return None, None, None


def _apply_csrf_handshake(
    csrf_cfg: dict[str, Any],
    *,
    base_url: str,
    cookie_jar: http.cookiejar.CookieJar,
    proxy_url: str | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Run L1 CSRF handshake and return (extra_headers, extra_query_params)."""
    ep = str(csrf_cfg.get("endpoint") or "")
    url = ep if ep.startswith("http") else f"{base_url.rstrip('/')}{ep}"
    method = str(csrf_cfg.get("method") or "GET").upper()
    hdrs = {"Content-Type": "application/json", "Accept": "application/json, text/html", **(csrf_cfg.get("headers") or {})}
    body_b = json.dumps(csrf_cfg.get("body") or {}).encode("utf-8") if method == "POST" else None
    st, _, text = _http_request_raw(url, method=method, headers=hdrs, body_bytes=body_b, proxy_url=proxy_url, cookie_jar=cookie_jar)
    tok = None
    if st == 200 and csrf_cfg.get("token_path"):
        try:
            j = json.loads(text)
            cur: Any = j
            for part in str(csrf_cfg["token_path"]).split("."):
                cur = cur.get(part) if isinstance(cur, dict) else None
            if cur:
                tok = str(cur)
        except Exception:
            logger.debug("cdp_downgrade best-effort skipped near: %s", 'tok = str(cur)', exc_info=True)
    if not tok and csrf_cfg.get("cookie_name"):
        for ck in cookie_jar:
            if ck.name.lower() == str(csrf_cfg["cookie_name"]).lower():
                tok = ck.value
                break
    out_h: dict[str, str] = {}
    out_q: dict[str, str] = {}
    if tok:
        if csrf_cfg.get("header_name"):
            out_h[str(csrf_cfg["header_name"])] = tok
        if csrf_cfg.get("query_param"):
            out_q[str(csrf_cfg["query_param"])] = tok
    return out_h, out_q


def _append_query_params(url: str, extra: dict[str, str]) -> str:
    if not extra:
        return url
    u = urlsplit(url)
    pairs = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if k not in extra]
    pairs.extend(extra.items())
    return urlunsplit((u.scheme, u.netloc, u.path, urlencode(pairs), ""))


def _bootstrap_downgrade_session(
    url: str,
    method: str,
    safe_headers: dict[str, str],
    body_bytes: bytes | None,
    *,
    entry_url: str,
    csrf_hints: dict[str, Any] | None,
    proxy_url: str | None,
) -> tuple[int, str, str, dict[str, str], dict[str, str], http.cookiejar.CookieJar | None, dict[str, Any] | None, str]:
    """Try L0 direct replay first, then L1 CSRF / CookieJar handshake if L0 fails or returns empty."""
    cookie_jar: http.cookiejar.CookieJar | None = None
    active_csrf_cfg: dict[str, Any] | None = None
    extra_q: dict[str, str] = {}
    used_level = "L0"

    st1, ctype1, text1 = _http_request_raw(url, method=method, headers=safe_headers, body_bytes=body_bytes, proxy_url=proxy_url)
    need_csrf = st1 != 200
    if not need_csrf:
        try:
            j_tmp = parse_json_or_jsonp(text1)
            it_tmp, _, _, _ = _extract_list_candidates(j_tmp)
            is_enc_tmp, _ = _is_encrypted_json_envelope(j_tmp)
            if not it_tmp and not is_enc_tmp:
                need_csrf = True
        except Exception:
            need_csrf = True

    if not (need_csrf and (csrf_hints or entry_url)):
        return st1, ctype1, text1, safe_headers, extra_q, cookie_jar, active_csrf_cfg, used_level

    parsed_api = urlsplit(url)
    base_u = f"{parsed_api.scheme}://{parsed_api.netloc}"
    cand_csrfs: list[dict[str, Any]] = list((csrf_hints or {}).get("endpoints") or [])
    q_keys = dict(parse_qsl(parsed_api.query, keep_blank_values=True))
    if "_csrf" in q_keys and entry_url:
        cand_csrfs.append({"endpoint": entry_url.split("#", 1)[0], "method": "GET", "cookie_name": "XSRF-TOKEN", "query_param": "_csrf"})
    for ck_name in ("XSRF-TOKEN", "csrfToken", "atsx-csrf-token"):
        if ck_name in ((csrf_hints or {}).get("cookies") or []) and entry_url:
            cand_csrfs.append({
                "endpoint": entry_url.split("#", 1)[0],
                "method": "GET",
                "cookie_name": ck_name,
                "header_name": "X-XSRF-TOKEN" if ck_name == "XSRF-TOKEN" else "x-csrf-token",
            })
    if entry_url:
        cand_csrfs.append({"endpoint": entry_url.split("#", 1)[0], "method": "GET", "session_only": True})

    for ccfg in cand_csrfs:
        cj = http.cookiejar.CookieJar()
        ch, cq = _apply_csrf_handshake(ccfg, base_url=base_u, cookie_jar=cj, proxy_url=proxy_url)
        if not ch and not cq and not (ccfg.get("session_only") and len(cj) > 0):
            continue
        st_t, ct_t, tx_t = _http_request_raw(
            _append_query_params(url, cq),
            method=method,
            headers={**safe_headers, **ch},
            body_bytes=body_bytes,
            proxy_url=proxy_url,
            cookie_jar=cj,
        )
        if st_t == 200:
            try:
                it_t, _, _, _ = _extract_list_candidates(parse_json_or_jsonp(tx_t))
                if it_t:
                    return st_t, ct_t, tx_t, {**safe_headers, **ch}, cq, cj, ccfg, "L1"
            except Exception:
                logger.debug("cdp_downgrade best-effort skipped during CSRF probe", exc_info=True)
    return st1, ctype1, text1, safe_headers, extra_q, cookie_jar, active_csrf_cfg, used_level


def _verify_downgrade_page2(
    url: str,
    method: str,
    post_data: Any,
    safe_headers: dict[str, str],
    extra_q: dict[str, str],
    cookie_jar: http.cookiejar.CookieJar | None,
    *,
    items1: list[Any],
    total1: int | None,
    ids1: list[str],
    id_field: str,
    interactive_pag_meta: dict[str, Any] | None,
    proxy_url: str | None,
) -> tuple[bool, bool, list[str], dict[str, Any] | None]:
    """Mutate request for page 2 (heuristic or interactive diff) and verify distinct IDs."""
    url2, body2, pag_meta = _mutate_page2_request(url, method, post_data)
    if not pag_meta and interactive_pag_meta:
        pag_meta = dict(interactive_pag_meta)
        kind = pag_meta.get("kind")
        param = pag_meta.get("param")
        if kind == "query_page" and param:
            u = urlsplit(url)
            pairs = [(k, str(int(pag_meta["page_base"]) + 1) if k == param else v) for k, v in parse_qsl(u.query, keep_blank_values=True)]
            if param not in dict(pairs):
                pairs.append((param, str(int(pag_meta["page_base"]) + 1)))
            url2 = urlunsplit((u.scheme, u.netloc, u.path, urlencode(pairs), ""))
        elif kind == "query_offset" and param:
            u = urlsplit(url)
            pairs = [(k, str(int(pag_meta["step"])) if k == param else v) for k, v in parse_qsl(u.query, keep_blank_values=True)]
            if param not in dict(pairs):
                pairs.append((param, str(int(pag_meta["step"]))))
            url2 = urlunsplit((u.scheme, u.netloc, u.path, urlencode(pairs), ""))
        elif kind in ("body_page", "body_offset") and param and isinstance(pag_meta.get("base_body"), dict):
            b2 = copy.deepcopy(pag_meta["base_body"])
            cur_v: Any = b2
            for part in param.split("."):
                cur_v = cur_v.get(part) if isinstance(cur_v, dict) else 0
            nxt_v = int(pag_meta["page_base"]) + 1 if kind == "body_page" else int(cur_v or 0) + int(pag_meta["step"])
            _set_dotted_key(b2, param, nxt_v)
            url2, body2 = url, json.dumps(b2, ensure_ascii=False)

    page2_verified = False
    single_page_exhausted = False
    ids2: list[str] = []
    if url2:
        st2, _, text2 = _http_request_raw(
            _append_query_params(url2, extra_q),
            method=method,
            headers=safe_headers,
            body_bytes=body2.encode("utf-8") if isinstance(body2, str) else None,
            proxy_url=proxy_url,
            cookie_jar=cookie_jar,
        )
        if st2 == 200:
            try:
                items2, _, _, _ = _extract_list_candidates(parse_json_or_jsonp(text2))
                ids2 = [rid for it in items2 if (rid := extract_item_id(it, id_field))]
                if ids2 and not set(ids2).issubset(set(ids1)):
                    page2_verified = True
                elif not items2 and len(items1) >= 2:
                    page2_verified = True
                    single_page_exhausted = True
            except Exception:
                logger.debug("cdp_downgrade best-effort skipped during page2 verify", exc_info=True)
    elif (total1 is not None and len(items1) >= total1) or len(items1) >= 2:
        page2_verified = True
        if total1 is None or len(items1) >= total1:
            single_page_exhausted = True
    return page2_verified, single_page_exhausted, ids2, pag_meta


def _verify_downgrade_detail_api(
    url: str,
    safe_headers: dict[str, str],
    extra_q: dict[str, str],
    cookie_jar: http.cookiejar.CookieJar | None,
    *,
    items1: list[Any],
    ids1: list[str],
    mapping_hint: dict[str, Any],
    detail_capture: dict[str, Any] | None,
    detail_candidates: list[dict[str, Any]] | None,
    proxy_url: str | None,
) -> dict[str, Any] | None:
    """Verify captured detail API over L0/L1 HTTP when list items omit inline require field."""
    req_key = (mapping_hint.get("require") or {}).get("path", "")
    has_inline_req = bool(_read_dotted(items1[0], req_key)) if req_key else True
    det_pool: list[dict[str, Any]] = []
    if detail_capture:
        det_pool.append(detail_capture)
    for dc_item in (detail_candidates or []):
        if dc_item and dc_item not in det_pool:
            det_pool.append(dc_item)
    if has_inline_req or not det_pool or not ids1:
        return None

    for det_cand in det_pool:
        dc = None
        matched_id = ids1[0]
        for cand_id in ids1[:10]:
            dc = build_detail_config_from_capture(det_cand, cand_id)
            if dc:
                matched_id = cand_id
                break
        if not dc:
            continue
        det_u_parts = urlsplit(str(det_cand.get("url") or url))
        base_url_d = f"{det_u_parts.scheme}://{det_u_parts.netloc}"
        d_url = _append_query_params(f"{base_url_d}{dc['detail_endpoint'].replace('{id}', matched_id)}", extra_q)
        d_method = dc["detail_http_method"]
        d_body = None
        if d_method == "POST":
            dtpl = copy.deepcopy(dc.get("detail_body_template") or {})
            for dk, dv in list(dtpl.items()):
                if dv == "{id}":
                    dtpl[dk] = matched_id
            d_body = json.dumps(dtpl, ensure_ascii=False).encode("utf-8")
        st_d, _, text_d = _http_request_raw(
            d_url,
            method=d_method,
            headers={**_filter_safe_replay_headers(det_cand.get("req_headers")), **safe_headers},
            body_bytes=d_body,
            proxy_url=proxy_url,
            cookie_jar=cookie_jar,
        )
        if st_d == 200:
            try:
                rp, rv = _find_detail_require_path(json.loads(text_d))
                if rp and rv:
                    list_origin = f"{urlsplit(url).scheme}://{urlsplit(url).netloc}"
                    ep_raw = dc["detail_endpoint"]
                    if extra_q:
                        du_ep = urlsplit(ep_raw)
                        kept_dq = [(k, v) for k, v in parse_qsl(du_ep.query, keep_blank_values=True) if k not in extra_q]
                        q_str = "&".join(f"{k}={{id}}" if v == "{id}" else urlencode([(k, v)]) for k, v in kept_dq)
                        ep_raw = du_ep.path + (f"?{q_str}" if q_str else "")
                    ep_store = ep_raw if base_url_d == list_origin else f"{base_url_d}{ep_raw}"
                    mapping_hint["require"] = {"source": "detail", "path": rp, "strip_html": True}
                    return {**dc, "detail_endpoint": ep_store, "require_path": rp}
            except Exception:
                logger.debug("cdp_downgrade best-effort skipped during detail verify", exc_info=True)
    return None


def _assemble_downgrade_site_config(
    url: str,
    method: str,
    post_data: Any,
    safe_headers: dict[str, str],
    extra_q: dict[str, str],
    *,
    items1: list[Any],
    total1: int | None,
    items_path: str | None,
    total_path: str | None,
    id_field: str,
    pag_meta: dict[str, Any] | None,
    page2_verified: bool,
    single_page_exhausted: bool,
    active_csrf_cfg: dict[str, Any] | None,
    detail_cfg_verified: dict[str, Any] | None,
    is_jsonp1: bool,
) -> dict[str, Any] | None:
    """Assemble final reusable site_config dict from verified downgrade results."""
    parsed_u = urlsplit(url)
    base_url = f"{parsed_u.scheme}://{parsed_u.netloc}"
    strip_q_keys = set(extra_q.keys())
    clean_hdrs = {k: v for k, v in safe_headers.items() if k.lower() not in ("x-csrf-token", "x-csrf", "x-xsrf-token")}
    site_cfg: dict[str, Any] | None = None

    if page2_verified and pag_meta:
        if method == "GET" and pag_meta["kind"] in ("query_page", "query_offset"):
            kept = [(k, v) for k, v in parse_qsl(parsed_u.query, keep_blank_values=True) if k != pag_meta["param"] and k not in strip_q_keys]
            ep = parsed_u.path + (f"?{urlencode(kept)}" if kept else "")
            eff_step = int(pag_meta.get("step", len(items1) or 20)) if pag_meta["kind"] == "query_offset" else (len(items1) or int(pag_meta.get("step", 20)))
            site_cfg = {
                "base_url": base_url, "http_method": "GET", "first_page_format": "json", "page_endpoint": ep,
                "page_param": pag_meta["param"] if pag_meta["kind"] == "query_page" else None,
                "page_base": int(pag_meta.get("page_base", 1)),
                "offset_param": pag_meta["param"] if pag_meta["kind"] == "query_offset" else None,
                "offset_step": eff_step, "items_path": items_path or "items", "total_path": total_path or "total",
                "item_id_field": id_field, "details_required": detail_cfg_verified is not None,
                "pagination": {"mode": "offset_auto", "max_pages": 300}, "retry_timeout": 1,
            }
        elif method == "POST" and pag_meta["kind"] in ("body_page", "body_offset", "form_page", "form_offset"):
            kept = [(k, v) for k, v in parse_qsl(parsed_u.query, keep_blank_values=True) if k not in strip_q_keys]
            ep = parsed_u.path + (f"?{urlencode(kept)}" if kept else "")
            is_offset_k = pag_meta["kind"] in ("body_offset", "form_offset")
            is_form_k = pag_meta["kind"] in ("form_page", "form_offset")
            eff_step = int(pag_meta.get("step", len(items1) or 20)) if is_offset_k else (len(items1) or int(pag_meta.get("step", 20)))
            site_cfg = {
                "base_url": base_url, "http_method": "POST", "first_page_format": "json", "page_endpoint": ep,
                "request_headers": clean_hdrs, "request_body_template": pag_meta["base_body"],
                "page_body_key": pag_meta["param"] if not is_offset_k else None,
                "page_base": int(pag_meta.get("page_base", 1)),
                "offset_body_key": pag_meta["param"] if is_offset_k else None,
                "offset_step": eff_step, "items_path": items_path or "items", "total_path": total_path or "total",
                "item_id_field": id_field, "details_required": detail_cfg_verified is not None,
                "pagination": {"mode": "page", "pages": [1]} if single_page_exhausted else {"mode": "offset_auto", "max_pages": 300},
                "retry_timeout": 1,
            }
            if is_form_k:
                site_cfg["body_format"] = "form"
    elif page2_verified and not pag_meta and ((total1 is not None and len(items1) >= total1) or single_page_exhausted):
        kept = [(k, v) for k, v in parse_qsl(parsed_u.query, keep_blank_values=True) if k not in strip_q_keys]
        ep = parsed_u.path + (f"?{urlencode(kept)}" if kept else "")
        site_cfg = {
            "base_url": base_url, "http_method": method, "first_page_format": "json", "page_endpoint": ep,
            "request_headers": clean_hdrs, "items_path": items_path or "items", "total_path": total_path or "total",
            "item_id_field": id_field, "details_required": detail_cfg_verified is not None,
            "pagination": {"mode": "page", "pages": [1]}, "retry_timeout": 1,
        }
        if method == "POST" and post_data:
            try:
                site_cfg["request_body_template"] = json.loads(post_data)
            except Exception:
                logger.debug("cdp_downgrade best-effort skipped parsing request_body_template", exc_info=True)

    if site_cfg:
        if active_csrf_cfg:
            site_cfg["csrf_handshake"] = active_csrf_cfg
        if detail_cfg_verified:
            site_cfg["detail_http_method"] = detail_cfg_verified["detail_http_method"]
            site_cfg["detail_endpoint"] = detail_cfg_verified["detail_endpoint"]
            if detail_cfg_verified.get("detail_body_template"):
                site_cfg["detail_body_template"] = detail_cfg_verified["detail_body_template"]
        if is_jsonp1:
            site_cfg["first_page_format"] = "jsonp"
    return site_cfg


def verify_http_api_downgrade(
    api_info: dict[str, Any],
    *,
    entry_url: str = "",
    interactive_pag_meta: dict[str, Any] | None = None,
    detail_capture: dict[str, Any] | None = None,
    detail_candidates: list[dict[str, Any]] | None = None,
    csrf_hints: dict[str, Any] | None = None,
    proxy_url: str | None = None,
    domain: str = "recruitment",
    exclude_endpoints: list[str] | None = None,
) -> dict[str, Any]:
    """Test whether a captured XHR/Fetch API (GET or POST JSON) can be replayed directly in isolated L0 or L1 CSRF HTTP."""
    url = str(api_info.get("url") or "")
    method = str(api_info.get("method") or "GET").upper()
    post_data = api_info.get("post_data")
    safe_headers = _filter_safe_replay_headers(api_info.get("req_headers"), include_csrf=False)
    if method == "POST" and "content-type" not in {k.lower() for k in safe_headers}:
        safe_headers["Content-Type"] = "application/json"
    body_bytes = post_data.encode("utf-8") if (method == "POST" and isinstance(post_data, str)) else None

    st1, ctype1, text1, safe_headers, extra_q, cookie_jar, active_csrf_cfg, used_level = _bootstrap_downgrade_session(
        url, method, safe_headers, body_bytes, entry_url=entry_url, csrf_hints=csrf_hints, proxy_url=proxy_url
    )
    diag1 = classify_http_response(st1, text1, ctype1)
    base_rec: dict[str, Any] = {
        "level": f"{used_level}_http_replay", "method": method, "url": url,
        "http_status": st1, "body_length": len(text1), "csrf_used": active_csrf_cfg is not None,
    }
    if st1 != 200:
        return {**base_rec, "ok": False, "result": "http_failed", "diagnostic": diag1, "reason": f"纯 HTTP {method} 复放返回 HTTP {st1}（诊断={diag1['category']}），无法降级到 {used_level}。"}
    try:
        j1 = parse_json_or_jsonp(text1)
    except Exception:
        return {**base_rec, "ok": False, "result": "non_json", "reason": f"纯 HTTP {method} 复放返回非 JSON/JSONP 响应（Content-Type={ctype1}），无法降级到 {used_level}。"}

    is_jsonp1 = is_jsonp_text(text1)
    is_enc, enc_key = _is_encrypted_json_envelope(j1)
    items1, total1, items_path, total_path = _extract_list_candidates(j1)
    if not items1 and is_enc:
        return {**base_rec, "ok": False, "result": "encrypted_response", "encrypted_key": enc_key, "response_preview": text1[:180], "reason": f"纯 HTTP {method} 返回 HTTP 200 但响应字段 `{enc_key}` 为前端加密密文（长度 {len(text1)}B），脱离浏览器无法明文解析。"}
    if not items1:
        return {**base_rec, "ok": False, "result": "no_list_items", "response_preview": text1[:180], "reason": f"纯 HTTP {method} 返回 JSON 中未提取到有效职位列表数组。"}

    inf_res = infer_mapping_from_sample(items1[0], items1, domain=domain)
    mapping_hint, inferred_fields, id_field = inf_res["mapping_hint"], inf_res["inferred_fields"], inf_res["id_field"]
    ids1 = [rid for it in items1 if (rid := extract_item_id(it, id_field))]
    if domain == "recruitment" and not ids1:
        fb_inf = infer_mapping_from_sample(items1[0], items1, domain="general")
        mapping_hint, inferred_fields, id_field = fb_inf["mapping_hint"], fb_inf["inferred_fields"], fb_inf["id_field"]
        ids1 = [rid for it in items1 if (rid := extract_item_id(it, id_field))]

    page2_verified, single_page_exhausted, ids2, pag_meta = _verify_downgrade_page2(
        url, method, post_data, safe_headers, extra_q, cookie_jar,
        items1=items1, total1=total1, ids1=ids1, id_field=id_field,
        interactive_pag_meta=interactive_pag_meta, proxy_url=proxy_url,
    )
    detail_cfg_verified = _verify_downgrade_detail_api(
        url, safe_headers, extra_q, cookie_jar,
        items1=items1, ids1=ids1, mapping_hint=mapping_hint,
        detail_capture=detail_capture, detail_candidates=detail_candidates, proxy_url=proxy_url,
    )
    site_cfg = _assemble_downgrade_site_config(
        url, method, post_data, safe_headers, extra_q,
        items1=items1, total1=total1, items_path=items_path, total_path=total_path,
        id_field=id_field, pag_meta=pag_meta, page2_verified=page2_verified,
        single_page_exhausted=single_page_exhausted, active_csrf_cfg=active_csrf_cfg,
        detail_cfg_verified=detail_cfg_verified, is_jsonp1=is_jsonp1,
    )

    return {
        **base_rec,
        "ok": bool(items1) and page2_verified and site_cfg is not None,
        "used_level": used_level, "is_jsonp": is_jsonp1,
        "result": "plaintext_reproduced" if (items1 and page2_verified) else "plaintext_single_page_only",
        "page1_count": len(items1), "page2_count": len(ids2),
        "first_ids": ids1[:5], "second_ids": ids2[:5],
        "unique_2pages_count": len(dict.fromkeys(ids1 + ids2)),
        "page2_verified": page2_verified, "detail_verified": detail_cfg_verified is not None,
        "declared_total": total1, "items_path": items_path, "total_path": total_path,
        "item_id_field": id_field, "inferred_fields": inferred_fields, "sample_item": items1[0],
        "mapping_hint": mapping_hint, "site_config": site_cfg,
        "reason": (
            f"纯 HTTP {used_level} ({method}{' + CSRF' if active_csrf_cfg else ''}{' + 详情接口' if detail_cfg_verified else ''}) 成功复现明文列表与第 2 页不重复翻页（第 1 页 {len(items1)} 条，第 2 页 {len(ids2)} 条，声明总数 {total1}），运行期无需浏览器。"
            if (items1 and page2_verified and site_cfg)
            else f"纯 HTTP {used_level} ({method}) 取回明文 {len(items1)} 条，但未能自动验证第 2 页翻页参数。"
        ),
    }
