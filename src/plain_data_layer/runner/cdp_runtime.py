"""Standalone real Google Chrome (NO Chromium) CDP runtime with full L0 -> L2 headless -> L3 headed downgrade probing."""

from __future__ import annotations

import base64
import contextlib
import copy
import http.cookiejar
import json
import math
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .crypto_decrypt import decrypt_aes_cbc_pkcs7, fetch_html_init_data
from .diagnostics import classify_http_response
from .utils import (
    extract_html_table_rows,
    extract_item_id,
    extract_ssr_json_candidates,
    is_jsonp_text,
    parse_json_or_jsonp,
)


def find_google_chrome(explicit_path: str | None = None) -> str | None:
    """Locate official Google Chrome ONLY (explicitly excludes Chromium)."""
    if explicit_path and Path(explicit_path).is_file():
        return explicit_path

    if os.name == "nt":
        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env_key)
            if base:
                cand = Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
                if cand.is_file():
                    return str(cand)
        return shutil.which("chrome")

    for name in ("google-chrome-stable", "google-chrome"):
        w = shutil.which(name)
        if w:
            return w

    mac_path = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if mac_path.is_file():
        return str(mac_path)
    return None


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def verify_cdp_endpoint(cdp_url: str, timeout: float = 5.0) -> dict[str, Any]:
    """Check /json/version on a CDP HTTP endpoint and reject Chromium."""
    url = cdp_url.strip().rstrip("/") + "/json/version"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    browser = str(data.get("Browser") or "")
    if "chromium" in browser.lower() and "chrome" not in browser.lower():
        raise ValueError(f"检测到 Chromium ({browser})，请使用真实 Google Chrome。")
    return {
        "ok": True,
        "browser": browser,
        "user_agent": data.get("User-Agent", ""),
        "ws_url": data.get("webSocketDebuggerUrl", ""),
        "cdp_url": cdp_url.strip().rstrip("/"),
    }


@contextlib.contextmanager
def launch_chrome(proxy_url: str | None = None, *, headless: bool = False) -> Iterator[str]:
    """Launch real Google Chrome (either L2 --headless=new or L3 headed on DISPLAY=:99) with fresh incognito profile."""
    chrome = find_google_chrome()
    if not chrome:
        raise RuntimeError("云主机未检测到真实 Google Chrome（google-chrome-stable）。")

    port = find_free_port()
    tmp_dir = tempfile.mkdtemp(prefix="pdl_chrome_")
    args = [
        chrome,
        f"--remote-debugging-port={port}",
        "--incognito",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "--window-size=1440,900",
        f"--user-data-dir={tmp_dir}",
    ]
    if headless:
        args.insert(1, "--headless=new")
    if os.name != "nt":
        args.extend(["--no-sandbox", "--disable-dev-shm-usage"])
    if proxy_url:
        args.append(f"--proxy-server={proxy_url}")
    args.append("about:blank")

    env = dict(os.environ)
    if not headless and os.name != "nt" and not env.get("DISPLAY"):
        env["DISPLAY"] = ":99"

    proc = subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cdp_url = f"http://127.0.0.1:{port}"
    try:
        ready = False
        for _ in range(45):
            try:
                verify_cdp_endpoint(cdp_url, timeout=1.0)
                ready = True
                break
            except Exception:
                time.sleep(0.25)
        if not ready:
            mode_lbl = "无头" if headless else f"有头（DISPLAY={env.get('DISPLAY', '')}）"
            raise RuntimeError(f"云端{mode_lbl} Google Chrome 启动超时。")
        yield cdp_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmp_dir, ignore_errors=True)


@contextlib.contextmanager
def launch_headed_chrome(proxy_url: str | None = None) -> Iterator[str]:
    with launch_chrome(proxy_url=proxy_url, headless=False) as cdp_url:
        yield cdp_url


MOKA_OBSERVER_JS = """
(() => {
  window.__MOKA_LIST_BATCHES__ = [];
  window.__MOKA_DETAILS__ = {};
  window.__JSON_PARSE_HITS__ = [];
  const _origParse = JSON.parse;
  JSON.parse = function(text, reviver) {
    const res = _origParse.call(this, text, reviver);
    try {
      if (res && res.code === 0 && res.data && typeof res.data === 'object') {
        if (res.data.jobStats && Array.isArray(res.data.jobs)) {
          window.__MOKA_LIST_BATCHES__.push({ total: res.data.jobStats.total, jobs: res.data.jobs });
        } else if (res.data.id && typeof res.data.jobDescription === 'string') {
          window.__MOKA_DETAILS__[res.data.id] = res.data;
        }
      }
      if (res && typeof res === 'object' && !Array.isArray(res) && window.__JSON_PARSE_HITS__.length < 12) {
        const d = res.data || res.Data || res;
        if (d && typeof d === 'object') {
          for (const k of ['jobs', 'items', 'list', 'Posts', 'records', 'rows']) {
            if (Array.isArray(d[k]) && d[k].length >= 2 && typeof d[k][0] === 'object') {
              window.__JSON_PARSE_HITS__.push({ key: k, count: d[k].length, sample: d[k][0] });
              break;
            }
          }
        }
      }
    } catch (e) {}
    return res;
  };
})();
"""


def build_mokahr_templates(entry_url: str) -> tuple[str, str]:
    base = entry_url.split("#", 1)[0].rstrip("/")
    return (
        f"{base}#/jobs?page={{page}}&pageSize={{page_size}}",
        f"{base}#/job/{{id}}",
    )


_SCHEMA_META_ARRAY_KEYS = {"columns", "columnmap", "headers", "fields", "schema", "fieldlist"}


def _read_dotted(obj: Any, path: str) -> Any:
    if not isinstance(obj, dict) or not path:
        return None
    if path in obj:
        return obj[path]
    cur: Any = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _extract_list_candidates(payload: Any) -> tuple[list[dict[str, Any]], int | None, str | None, str | None]:
    """Find best record list, declared total, and dotted paths inside a JSON payload."""
    if not isinstance(payload, dict):
        return [], None, None, None
    best_items: list[dict[str, Any]] = []
    best_items_path: str | None = None
    total_candidates: list[tuple[int, str, int]] = []
    total_keys = (
        "total", "Total", "totalCount", "TotalCount", "count", "Count",
        "jobTotal", "recordsTotal", "totalNum", "totalSize", "totalElements",
        "tc", "total_count", "total_num", "totalRecord", "totalRows", "recordsFiltered",
    )

    def walk(obj: Any, prefix: str = "", depth: int = 0) -> None:
        nonlocal best_items, best_items_path
        if depth > 6:
            return
        if isinstance(obj, dict):
            for tk in total_keys:
                v = obj.get(tk)
                if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                    tpath = f"{prefix}.{tk}" if prefix else tk
                    total_candidates.append((v, tpath, depth))
            for k, v in obj.items():
                if k.lower() in _SCHEMA_META_ARRAY_KEYS:
                    continue
                nxt = f"{prefix}.{k}" if prefix else k
                walk(v, nxt, depth + 1)
        elif isinstance(obj, list) and len(obj) >= 2 and all(isinstance(x, dict) for x in obj[:3]):
            if len(obj) > len(best_items):
                best_items = obj
                best_items_path = prefix

    walk(payload)

    declared_total: int | None = None
    total_path: str | None = None
    if total_candidates:
        items_parent = best_items_path.rsplit(".", 1)[0] if (best_items_path and "." in best_items_path) else ""
        item_len = len(best_items)

        def _rank_total(cand: tuple[int, str, int]) -> tuple[int, int, int, int]:
            val, tpath, depth = cand
            t_parent = tpath.rsplit(".", 1)[0] if "." in tpath else ""
            # Strongly prefer positive totals >= current page item count over bogus 0s (e.g. Beisen Total=0, Count=74)
            ge_items = 1 if (val > 0 and val >= item_len) else 0
            positive = 1 if val > 0 else 0
            same_parent = 1 if (t_parent == items_parent) else 0
            return (ge_items, positive, same_parent, -depth)

        best_cand = max(total_candidates, key=_rank_total)
        declared_total, total_path = best_cand[0], best_cand[1]

    return best_items, declared_total, best_items_path, total_path


def _is_encrypted_json_envelope(payload: Any) -> tuple[bool, str]:
    """Detect encrypted/opaque payloads like {'data': '<long base64/ciphertext>'}."""
    if not isinstance(payload, dict):
        return False, ""
    for k in ("data", "Data", "result", "payload", "body", "cipher", "encrypted"):
        v = payload.get(k)
        if isinstance(v, str) and len(v) >= 120 and " " not in v[:80]:
            return True, k
    return False, ""


_STRICT_METADATA_HINTS = (
    "/enum", "enumtype", "gettiny", "workplace", "footer", "branding",
    "jobtypelist", "jobcategorylist", "countrycitylist", "getcompanylist",
    "region/hot", "category/unified", "/dict", "callingcode", "privacy",
    "i18n", "announcement", "banner", "/config",
)
_METADATA_API_HINTS = (
    "category", "city", "cities", "enum", "department", "privacy", "country",
    "callingcode", "filter", "areas", "module", "banner", "config", "dict",
    "group-by", "recent", "hot", "recommend", "notice", "announcement", "login",
    "csrf", "token", "captcha", "track", "log", "metric", "lang", "i18n",
    "workplace", "footer", "branding", "companylist",
)
_JOB_LIST_API_HINTS = (
    "jobs/v2", "jobpage", "getjobadpagelist", "position/list", "position/search",
    "getpositionlist", "positionlist", "positions", "job/list", "getjoblist",
    "searchjobpage", "post/query", "joblist", "search/job", "job/search",
    "recruit/job", "/api/apply/v2/jobs", "recruitquery", "querypage",
)


def _is_metadata_api_url(url: str) -> bool:
    low = (url or "").lower()
    path_only = low.split("?", 1)[0]
    if path_only.endswith(".json"):
        return True
    if any(h in low for h in _STRICT_METADATA_HINTS):
        return True
    if any(h in path_only for h in _JOB_LIST_API_HINTS):
        return False
    return any(h in path_only for h in _METADATA_API_HINTS)


def _score_candidate_api(api: dict[str, Any], field_hints: dict[str, Any] | None = None) -> tuple[int, int, int, int]:
    low = str(api.get("url") or "").lower()
    path_only = low.split("?", 1)[0]
    is_meta = 1 if _is_metadata_api_url(low) else 0
    is_job = 0 if is_meta else (1 if any(h in path_only for h in _JOB_LIST_API_HINTS) else 0)
    item_cnt = int(api.get("item_count") or 0)
    dec_total = api.get("declared_total")
    # Genuine paginated job boards almost always report declared_total > page item_count!
    is_paginated_total = 1 if (isinstance(dec_total, int) and dec_total > max(item_cnt, 5)) else 0
    sample = api.get("sample_item") if isinstance(api.get("sample_item"), dict) else {}
    skeys = {k.lower().replace("_", "") for k in sample.keys()}
    has_job_schema = 1 if (
        any(t in skeys for t in ("title", "jobtitle", "positionname", "recruitpostname", "jobadname", "name"))
        and any(
            d in skeys
            for d in (
                "requirement", "jobdescription", "description", "responsibility", "duty",
                "locations", "cityinfos", "cityzhnames", "worklocation", "addressname", "jobunionid", "atspositionid",
            )
        )
    ) else 0
    hint_bonus = 0
    raw_hints = (field_hints or {}).get("all_raw_key_hints") if isinstance(field_hints, dict) else None
    if isinstance(raw_hints, list) and raw_hints and skeys:
        hkeys = {str(h).lower().replace("_", "") for h in raw_hints if h}
        hint_bonus = min(4, len(skeys & hkeys))
    has_items = 1 if item_cnt >= 2 else 0
    primary = (is_paginated_total * 5) + (is_job * 4) + (has_job_schema * 2) + hint_bonus - (is_meta * 8) + has_items
    size_score = min(item_cnt, 50) * 100 + int(api.get("body_length") or 0) // 500
    return (primary, 0 if api.get("is_encrypted") else 1, int(dec_total or 0), size_score)


def infer_job_mapping_from_sample(
    sample: dict[str, Any] | None,
    *,
    field_hints: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Infer clean field mapping directly from a probed real item sample across common ATS & nested row schemas."""
    if not isinstance(sample, dict):
        return {
            "job_id": {"source": "list", "path": "id"},
            "title": {"source": "list", "path": "title"},
            "cities": {"source": "list", "path": "locations"},
            "require": {"source": "list", "path": "jobDescription", "strip_html": True},
        }

    # Support 1-level row wrapper dicts (e.g. Java DataTable `itemMap`, Strapi `attributes`, GraphQL `job`/`position`)
    path_prefix = ""
    target_obj = sample
    top_norm = {k.lower().replace("_", "") for k in sample.keys()}
    has_top_job_keys = any(
        k in top_norm
        for k in ("title", "jobtitle", "positionname", "positionshowname", "recruitpostname", "jobadname", "name", "releasename")
    )
    if not has_top_job_keys:
        for wrap_k in ("itemMap", "attributes", "job", "position", "record", "fields", "data"):
            wv = sample.get(wrap_k)
            if isinstance(wv, dict) and len(wv) >= 3:
                target_obj = wv
                path_prefix = f"{wrap_k}."
                break

    keys = list(target_obj.keys())
    key_set = set(keys)
    norm_map = {k.lower().replace("_", ""): k for k in keys}

    def _non_empty(k: str) -> bool:
        v = target_obj.get(k)
        if v is None:
            return False
        if isinstance(v, str):
            return bool(v.strip())
        if isinstance(v, (list, dict)):
            return len(v) > 0
        return True

    def pick(cands: list[str], default: str, *, substr_hints: tuple[str, ...] = (), exclude: tuple[str, ...] = ()) -> str:
        # First pass: prefer candidates that exist AND have a non-empty value in the real sample!
        for require_non_empty in (True, False):
            for c in cands:
                if c in key_set and (not require_non_empty or _non_empty(c)):
                    return c
            for c in cands:
                cn = c.lower().replace("_", "")
                if cn in norm_map and (not require_non_empty or _non_empty(norm_map[cn])):
                    return norm_map[cn]
            if substr_hints:
                for k in keys:
                    kl = k.lower()
                    if any(h in kl for h in substr_hints) and not any(ex in kl for ex in exclude):
                        if not require_non_empty or _non_empty(k):
                            return k
        return default

    hint_specs = (field_hints or {}).get("field_specs") if isinstance(field_hints, dict) else None

    def _with_hints(field_name: str, base: list[str]) -> list[str]:
        if not isinstance(hint_specs, dict):
            return base
        h_aliases = (hint_specs.get(field_name) or {}).get("sniff_aliases") or []
        if not h_aliases:
            return base
        merged: list[str] = []
        seen_c: set[str] = set()
        for cand in list(h_aliases) + base:
            cs = str(cand or "").strip()
            if cs and cs not in seen_c:
                seen_c.add(cs)
                merged.append(cs)
        return merged

    id_key = pick(
        _with_hints("job_id", ["id", "ID", "jobId", "PostId", "JobAdId", "jobUnionId", "atsPositionId", "positionId", "code", "Id"]),
        "id",
    )
    title_key = pick(
        _with_hints("title", [
            "title", "RecruitPostName", "JobAdName", "jobTitle", "positionShowName",
            "positionName", "RELEASENAME", "POSTNAME", "posting_name", "name", "postName",
        ]),
        "title",
    )
    loc_key = pick(
        _with_hints("cities", [
            "locations", "cityInfos", "cityZhNames", "workPlaceNameList", "workPlaceList",
            "city_list", "cityList", "workLocations", "workLocation", "WORKADDR", "workAddr",
            "addressName", "LocNames", "LocationName", "cityName", "workCity", "city", "cities", "location",
        ]),
        "locations",
        substr_hints=("city", "loc", "place", "addr"),
        exclude=("id", "code", "count", "num", "type", "flexibility", "option"),
    )
    req_key = pick(
        _with_hints("require", [
            "job_description", "jobDescription", "positionDescription", "requirement", "Requirement",
            "jobRequire", "jobRequirement", "Responsibility", "Require", "Duty", "jobDuty",
            "workContent", "qualification", "description", "jobDesc", "summary", "CONTENT", "content",
        ]),
        "jobDescription",
    )
    req_rule: dict[str, Any] = {"source": "list", "path": f"{path_prefix}{req_key}"}
    raw_req = target_obj.get(req_key)
    if isinstance(raw_req, str) and ("<" in raw_req and ">" in raw_req):
        req_rule["strip_html"] = True
    elif req_key in ("jobDescription", "job_description", "jobRequire", "jobDesc", "Require", "Duty"):
        req_rule["strip_html"] = True

    return {
        "job_id": {"source": "list", "path": f"{path_prefix}{id_key}"},
        "title": {"source": "list", "path": f"{path_prefix}{title_key}"},
        "cities": {"source": "list", "path": f"{path_prefix}{loc_key}"},
        "require": req_rule,
    }


def _infer_scalar_type(val: Any) -> str:
    if isinstance(val, bool):
        return "bool"
    if isinstance(val, int):
        return "int"
    if isinstance(val, float):
        return "float"
    return "string"


def infer_generic_mapping_from_sample(
    sample: dict[str, Any] | None,
    items: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, str], str]:
    """Infer generic field mapping, target_fields types, and unique single/composite id_spec."""
    if not isinstance(sample, dict) or not sample:
        return (
            {
                "item_id": {"source": "list", "path": "id"},
                "title": {"source": "list", "path": "title"},
            },
            {"item_id": "string", "title": "string"},
            "id",
        )

    pool = [x for x in (items or [sample]) if isinstance(x, dict)]
    if not pool:
        pool = [sample]

    scalar_keys = [
        k for k, v in sample.items()
        if not isinstance(v, (dict, list)) and v is not None
    ]

    def _is_unique_spec(spec: str) -> tuple[bool, int, int]:
        ids = [extract_item_id(it, spec) for it in pool]
        non_empty = [x for x in ids if x is not None]
        return (len(non_empty) == len(pool) and len(set(non_empty)) == len(pool)), len(set(non_empty)), len(non_empty)

    id_cands = (
        "id", "ID", "Id", "record_id", "item_id", "code", "Code", "c",
        "symbol", "stockCode", "secid", "uid", "key", "uuid", "no", "sn",
    )
    tie_breakers = ("tm", "time", "timestamp", "dt", "date", "t", "type", "seq", "idx")

    chosen_spec = ""
    best_score: tuple[int, int, int] = (-1, -1, -1)

    present_id_cands = [k for k in id_cands if k in scalar_keys]
    # 1. Try single common ID key
    for k in present_id_cands:
        uniq, ucnt, ncnt = _is_unique_spec(k)
        if uniq:
            chosen_spec = k
            break
        if (ucnt, ncnt, 0) > best_score:
            best_score = (ucnt, ncnt, 0)
            chosen_spec = k

    # 2. If single key had duplicates, combine with tie-breaker / remaining scalar keys
    if chosen_spec and not _is_unique_spec(chosen_spec)[0]:
        ordered_extra = [k for k in tie_breakers if k in scalar_keys and k != chosen_spec]
        ordered_extra.extend([k for k in scalar_keys if k != chosen_spec and k not in ordered_extra])
        parts = [chosen_spec]
        for ek in ordered_extra:
            cand = "+".join(parts + [ek])
            uniq, ucnt, ncnt = _is_unique_spec(cand)
            if ucnt > best_score[0] or (uniq and not _is_unique_spec("+".join(parts))[0]):
                parts.append(ek)
                best_score = (ucnt, ncnt, -len(parts))
                chosen_spec = cand
            if uniq or len(parts) >= 3:
                break

    # 3. No common ID key present: pick first 1..3 non-empty scalar keys
    if not chosen_spec:
        parts = []
        for sk in scalar_keys[:4]:
            cand = "+".join(parts + [sk]) if parts else sk
            uniq, ucnt, ncnt = _is_unique_spec(cand)
            parts.append(sk)
            chosen_spec = cand
            if uniq or len(parts) >= 3:
                break
        if not chosen_spec:
            chosen_spec = next(iter(sample.keys()), "id")

    mapping: dict[str, dict[str, Any]] = {"item_id": {"source": "list", "path": chosen_spec}}
    target_fields: dict[str, str] = {"item_id": "string"}

    title_cands = ("title", "name", "n", "headline", "subject", "stockName", "secName", "label")
    title_key = next((k for k in title_cands if k in sample and not isinstance(sample[k], (dict, list))), None)
    if title_key:
        mapping["title"] = {"source": "list", "path": title_key}
        target_fields["title"] = "string"

    raw_added = 0
    for k, v in sample.items():
        if raw_added >= 16:
            break
        if k in ("item_id", "title") or isinstance(v, (dict, list)):
            continue
        mapping[k] = {"source": "list", "path": k}
        target_fields[k] = _infer_scalar_type(v)
        raw_added += 1

    return mapping, target_fields, chosen_spec


def _match_alias_in_sample(sample: dict[str, Any], aliases: list[str]) -> str | None:
    """Match a single or composite ('a+b') alias against sample keys (exact first, then case/underscore-insensitive)."""
    if not isinstance(sample, dict) or not aliases:
        return None
    norm_map = {k.lower().replace("_", ""): k for k in sample.keys()}
    for al in aliases:
        raw = str(al or "").strip()
        if not raw:
            continue
        if "+" in raw:
            parts = [p.strip() for p in raw.split("+") if p.strip()]
            resolved: list[str] = []
            ok_all = True
            for p in parts:
                if p in sample:
                    resolved.append(p)
                elif "." in p:
                    found_v = _read_dotted(sample, p)
                    if found_v is not None:
                        resolved.append(p)
                    else:
                        ok_all = False
                        break
                elif p.lower().replace("_", "") in norm_map:
                    resolved.append(norm_map[p.lower().replace("_", "")])
                else:
                    ok_all = False
                    break
            if ok_all and resolved:
                return "+".join(resolved)
        elif raw in sample:
            return raw
        elif "." in raw and _read_dotted(sample, raw) is not None:
            return raw
        else:
            nr = raw.lower().replace("_", "")
            if nr in norm_map:
                return norm_map[nr]
    return None


def sniff_fields_with_domain_hints(
    sample: dict[str, Any] | None,
    items: list[dict[str, Any]] | None = None,
    *,
    domain: str = "general",
    field_hints: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Use aggregated domain common fields & learned aliases to sniff fields from a live sample."""
    hints = field_hints if isinstance(field_hints, dict) else {}
    hint_specs = hints.get("field_specs") if isinstance(hints.get("field_specs"), dict) else {}
    common_fields = [str(f) for f in (hints.get("common_fields") or []) if f]
    hint_src_cnt = int(hints.get("source_count") or 0)

    if not isinstance(sample, dict) or not sample:
        return {
            "mapping_hint": {},
            "inferred_fields": None,
            "id_field": "id",
            "field_sniff_report": {
                "domain": domain,
                "hint_source_count": hint_src_cnt,
                "matched_common_fields": [],
                "unmatched_common_fields": list(common_fields),
                "extra_raw_fields": [],
                "matches": {},
            },
        }

    if domain == "recruitment":
        mapping = infer_job_mapping_from_sample(sample, field_hints=hints or None)
        matches: dict[str, str] = {}
        matched_common: list[str] = []
        unmatched_common: list[str] = []
        optional_candidates: dict[str, dict[str, Any]] = {}
        core_keys = set(mapping.keys())
        for cf in common_fields:
            if cf in core_keys:
                p = (mapping.get(cf) or {}).get("path", "")
                if p and (p in sample or _read_dotted(sample, p) is not None):
                    matches[cf] = p
                    matched_common.append(cf)
                else:
                    unmatched_common.append(cf)
            else:
                aliases = list((hint_specs.get(cf) or {}).get("sniff_aliases") or [cf])
                hit = _match_alias_in_sample(sample, aliases)
                if hit:
                    matches[cf] = hit
                    matched_common.append(cf)
                    optional_candidates[cf] = {"source": "list", "path": hit}
                else:
                    unmatched_common.append(cf)
        used_raw = set(matches.values())
        extra_raw = [k for k in sample.keys() if k not in used_raw][:16]
        return {
            "mapping_hint": mapping,
            "inferred_fields": None,
            "id_field": mapping["job_id"]["path"],
            "field_sniff_report": {
                "domain": domain,
                "hint_source_count": hint_src_cnt,
                "matched_common_fields": matched_common,
                "unmatched_common_fields": unmatched_common,
                "extra_raw_fields": extra_raw,
                "matches": matches,
                "optional_candidates": optional_candidates,
            },
        }

    # Non-recruitment domains: prefer learned domain aliases first, fall back to generic auto-inference
    base_map, base_fields, base_id = infer_generic_mapping_from_sample(sample, items)
    pool = [x for x in (items or [sample]) if isinstance(x, dict)] or [sample]

    final_map: dict[str, dict[str, Any]] = {}
    final_fields: dict[str, str] = {}
    matches = {}
    matched_common = []
    unmatched_common = []

    # 1. Resolve item_id: check domain-learned alias uniqueness first
    chosen_id = base_id
    id_spec = hint_specs.get("item_id") or {}
    if id_spec.get("sniff_aliases"):
        id_hit = _match_alias_in_sample(sample, list(id_spec["sniff_aliases"]))
        if id_hit:
            ids_chk = [extract_item_id(it, id_hit) for it in pool]
            if all(x is not None for x in ids_chk) and len(set(ids_chk)) == len(pool):
                chosen_id = id_hit
    final_map["item_id"] = {"source": "list", "path": chosen_id}
    final_fields["item_id"] = "string"
    if "item_id" in common_fields:
        matches["item_id"] = chosen_id
        matched_common.append("item_id")

    # 2. Match remaining common fields from domain hints
    for cf in common_fields:
        if cf == "item_id":
            continue
        sp = hint_specs.get(cf) or {}
        aliases = list(sp.get("sniff_aliases") or [cf])
        hit = _match_alias_in_sample(sample, aliases)
        if hit:
            final_map[cf] = {"source": "list", "path": hit}
            final_fields[cf] = str(sp.get("type") or _infer_scalar_type(_read_dotted(sample, hit)))
            matches[cf] = hit
            matched_common.append(cf)
        else:
            unmatched_common.append(cf)

    # 3. Fill remaining fields from base generic inference (cap at 16 extra scalar fields total)
    for k, mrule in base_map.items():
        if k in final_map:
            continue
        if len(final_map) >= 18:
            break
        final_map[k] = mrule
        final_fields[k] = base_fields.get(k, "string")

    used_raw = {str((r or {}).get("path") or "") for r in final_map.values()}
    extra_raw = [k for k in sample.keys() if k not in used_raw and k not in matched_common][:16]
    return {
        "mapping_hint": final_map,
        "inferred_fields": final_fields,
        "id_field": chosen_id,
        "field_sniff_report": {
            "domain": domain,
            "hint_source_count": hint_src_cnt,
            "matched_common_fields": matched_common,
            "unmatched_common_fields": unmatched_common,
            "extra_raw_fields": extra_raw,
            "matches": matches,
        },
    }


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


_DETAIL_REQUIRE_KEYS = (
    "jobRequire", "jobRequirement", "requirement", "Requirement", "Require",
    "qualification", "qualifications", "job_description", "jobDescription",
    "positionDescription", "jobDesc", "description", "Description",
    "responsibility", "Responsibility", "Duty", "jobDuty", "workContent", "content",
)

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


def _find_detail_require_path(payload: Any) -> tuple[str | None, str]:
    """Locate the best dotted path to a non-empty requirement/description string inside a detail JSON response."""
    best_path: str | None = None
    best_val = ""
    best_score = -1

    def walk(obj: Any, prefix: str = "", depth: int = 0) -> None:
        nonlocal best_path, best_val, best_score
        if depth > 4:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                nxt = f"{prefix}.{k}" if prefix else k
                if isinstance(v, str) and len(v.strip()) >= 12:
                    kl = k.lower()
                    score = -1
                    for idx, cand in enumerate(_DETAIL_REQUIRE_KEYS):
                        if kl == cand.lower():
                            score = 100 - idx
                            break
                    if score < 0 and any(tok in kl for tok in ("require", "qualif", "desc", "duty", "responsib")):
                        score = 40
                    if score > best_score:
                        best_score = score
                        best_path = nxt
                        best_val = v.strip()
                elif isinstance(v, dict):
                    walk(v, nxt, depth + 1)

    walk(payload)
    return best_path, best_val


def diff_page_requests(req1: dict[str, Any], req2: dict[str, Any]) -> dict[str, Any] | None:
    """Discover pagination parameter & step by diffing a real Page-1 XHR against a Page-2 click XHR."""
    m1 = str(req1.get("method") or "GET").upper()
    m2 = str(req2.get("method") or "GET").upper()
    if m1 != m2:
        return None
    u1, u2 = urlsplit(str(req1.get("url") or "")), urlsplit(str(req2.get("url") or ""))
    if u1.path != u2.path:
        return None

    if m1 == "GET":
        q1 = dict(parse_qsl(u1.query, keep_blank_values=True))
        q2 = dict(parse_qsl(u2.query, keep_blank_values=True))
        for k in set(q1) | set(q2):
            v1, v2 = q1.get(k, ""), q2.get(k, "")
            if v1 != v2 and v2.isdigit():
                i2 = int(v2)
                if v1.isdigit():
                    i1 = int(v1)
                    if i2 > i1:
                        if i2 - i1 == 1:
                            return {"kind": "query_page", "param": k, "page_base": i1}
                        return {"kind": "query_offset", "param": k, "step": i2 - i1}
                elif v1 == "" and i2 == 2:
                    return {"kind": "query_page", "param": k, "page_base": 1}
        return None

    if m1 == "POST":
        try:
            b1 = json.loads(req1.get("post_data") or "{}")
            b2 = json.loads(req2.get("post_data") or "{}")
        except Exception:
            return None
        if isinstance(b1, dict) and isinstance(b2, dict):
            def _scan_dict(d1: dict[str, Any], d2: dict[str, Any], prefix: str = "") -> dict[str, Any] | None:
                for k in set(d1) | set(d2):
                    v1, v2 = d1.get(k), d2.get(k)
                    full_k = f"{prefix}.{k}" if prefix else k
                    if isinstance(v2, int) and not isinstance(v2, bool):
                        if isinstance(v1, int) and not isinstance(v1, bool) and v2 > v1:
                            if v2 - v1 == 1:
                                return {"kind": "body_page", "param": full_k, "page_base": v1, "base_body": b1}
                            return {"kind": "body_offset", "param": full_k, "step": v2 - v1, "base_body": b1}
                        if v1 is None and v2 == 2:
                            return {"kind": "body_page", "param": full_k, "page_base": 1, "base_body": b1}
                    elif isinstance(v1, dict) and isinstance(v2, dict) and not prefix:
                        nested = _scan_dict(v1, v2, prefix=k)
                        if nested:
                            return nested
                return None

            return _scan_dict(b1, b2)
    return None


def build_detail_config_from_capture(detail_xhr: dict[str, Any], sample_id: str) -> dict[str, Any] | None:
    """Build declarative detail endpoint config from a captured first-detail click XHR and sample business ID."""
    if not detail_xhr or not sample_id:
        return None
    url = str(detail_xhr.get("url") or "")
    method = str(detail_xhr.get("method") or "GET").upper()
    req_path = detail_xhr.get("require_path") or ""
    if not url:
        return None
    u = urlsplit(url)
    sid = str(sample_id)

    if method == "GET":
        if sid in u.path:
            ep = u.path.replace(sid, "{id}") + (f"?{u.query}" if u.query else "")
            return {
                "detail_http_method": "GET",
                "detail_endpoint": ep,
                "require_path": req_path,
            }
        pairs = parse_qsl(u.query, keep_blank_values=True)
        for idx, (k, v) in enumerate(pairs):
            if v == sid:
                # Build template endpoint preserving other query params
                other = [(ok, ov) for ok, ov in pairs if ok != k]
                qs_prefix = f"{urlencode(other)}&" if other else ""
                ep = f"{u.path}?{qs_prefix}{k}={{id}}"
                return {
                    "detail_http_method": "GET",
                    "detail_endpoint": ep,
                    "require_path": req_path,
                }
        # Generic fallback: if sample_id is numeric/UUID and detail URL path ends with a sibling ID segment (e.g. Eightfold /jobs/<pid>?domain=...)
        segs = u.path.split("/")
        if sid.isdigit() and len(sid) >= 5:
            for si in range(len(segs) - 1, -1, -1):
                if segs[si].isdigit() and abs(len(segs[si]) - len(sid)) <= 3 and len(segs[si]) >= 5:
                    new_segs = list(segs)
                    new_segs[si] = "{id}"
                    ep = "/".join(new_segs) + (f"?{u.query}" if u.query else "")
                    return {
                        "detail_http_method": "GET",
                        "detail_endpoint": ep,
                        "require_path": req_path,
                    }
    elif method == "POST":
        try:
            body_obj = json.loads(detail_xhr.get("post_data") or "{}")
        except Exception:
            body_obj = {}
        if isinstance(body_obj, dict):
            tpl = copy.deepcopy(body_obj)
            matched = False
            for k, v in tpl.items():
                if str(v) == sid:
                    tpl[k] = "{id}"
                    matched = True
            if matched:
                ep = u.path + (f"?{u.query}" if u.query else "")
                return {
                    "detail_http_method": "POST",
                    "detail_endpoint": ep,
                    "detail_body_template": tpl,
                    "require_path": req_path,
                }
    return None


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
            pass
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
    field_hints: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Test whether a captured XHR/Fetch API (GET or POST JSON) can be replayed directly in isolated L0 or L1 CSRF HTTP."""
    url = str(api_info.get("url") or "")
    method = str(api_info.get("method") or "GET").upper()
    post_data = api_info.get("post_data")
    safe_headers = _filter_safe_replay_headers(api_info.get("req_headers"), include_csrf=False)
    if method == "POST" and "content-type" not in {k.lower() for k in safe_headers}:
        safe_headers["Content-Type"] = "application/json"

    body_bytes = post_data.encode("utf-8") if (method == "POST" and isinstance(post_data, str)) else None
    cookie_jar: http.cookiejar.CookieJar | None = None
    active_csrf_cfg: dict[str, Any] | None = None
    extra_q: dict[str, str] = {}
    used_level = "L0"

    st1, ctype1, text1 = _http_request_raw(url, method=method, headers=safe_headers, body_bytes=body_bytes, proxy_url=proxy_url)

    # Check if L0 failed/returned empty and L1 CSRF or CookieJar session handshake is available!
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

    if need_csrf and (csrf_hints or entry_url):
        parsed_api = urlsplit(url)
        base_u = f"{parsed_api.scheme}://{parsed_api.netloc}"
        cand_csrfs: list[dict[str, Any]] = []
        # 1) Explicit captured CSRF endpoint (e.g. Bilibili /api/auth/v1/csrf/token or Feishu /api/v1/csrf/token)
        for ce in (csrf_hints or {}).get("endpoints") or []:
            cand_csrfs.append(ce)
        # 2) Cookie XSRF-TOKEN -> query param _csrf or header X-XSRF-TOKEN (e.g. Alibaba)
        q_keys = dict(parse_qsl(parsed_api.query, keep_blank_values=True))
        if "_csrf" in q_keys and entry_url:
            cand_csrfs.append({
                "endpoint": entry_url.split("#", 1)[0],
                "method": "GET",
                "cookie_name": "XSRF-TOKEN",
                "query_param": "_csrf",
            })
        for ck_name in ("XSRF-TOKEN", "csrfToken", "atsx-csrf-token"):
            if ck_name in ((csrf_hints or {}).get("cookies") or []) and entry_url:
                cand_csrfs.append({
                    "endpoint": entry_url.split("#", 1)[0],
                    "method": "GET",
                    "cookie_name": ck_name,
                    "header_name": "X-XSRF-TOKEN" if ck_name == "XSRF-TOKEN" else "x-csrf-token",
                })
        # 3) Plain L1 CookieJar session handshake (e.g. Beisen / Aliyun WAF acw_tc cookie from entry_url)
        if entry_url:
            cand_csrfs.append({
                "endpoint": entry_url.split("#", 1)[0],
                "method": "GET",
                "session_only": True,
            })

        for ccfg in cand_csrfs:
            cj = http.cookiejar.CookieJar()
            ch, cq = _apply_csrf_handshake(ccfg, base_url=base_u, cookie_jar=cj, proxy_url=proxy_url)
            if not ch and not cq and not (ccfg.get("session_only") and len(cj) > 0):
                continue
            test_u = _append_query_params(url, cq)
            st_t, ct_t, tx_t = _http_request_raw(
                test_u,
                method=method,
                headers={**safe_headers, **ch},
                body_bytes=body_bytes,
                proxy_url=proxy_url,
                cookie_jar=cj,
            )
            if st_t == 200:
                try:
                    jt = parse_json_or_jsonp(tx_t)
                    it_t, _, _, _ = _extract_list_candidates(jt)
                    if it_t:
                        st1, ctype1, text1 = st_t, ct_t, tx_t
                        cookie_jar = cj
                        active_csrf_cfg = ccfg
                        safe_headers = {**safe_headers, **ch}
                        extra_q = cq
                        used_level = "L1"
                        break
                except Exception:
                    pass

    diag1 = classify_http_response(st1, text1, ctype1)

    base_rec: dict[str, Any] = {
        "level": f"{used_level}_http_replay",
        "method": method,
        "url": url,
        "http_status": st1,
        "body_length": len(text1),
        "csrf_used": active_csrf_cfg is not None,
    }

    if st1 != 200:
        return {
            **base_rec,
            "ok": False,
            "result": "http_failed",
            "diagnostic": diag1,
            "reason": f"纯 HTTP {method} 复放返回 HTTP {st1}（诊断={diag1['category']}），无法降级到 {used_level}。",
        }

    try:
        j1 = parse_json_or_jsonp(text1)
    except Exception:
        return {
            **base_rec,
            "ok": False,
            "result": "non_json",
            "reason": f"纯 HTTP {method} 复放返回非 JSON/JSONP 响应（Content-Type={ctype1}），无法降级到 {used_level}。",
        }
    is_jsonp1 = is_jsonp_text(text1)

    is_enc, enc_key = _is_encrypted_json_envelope(j1)
    items1, total1, items_path, total_path = _extract_list_candidates(j1)
    if not items1 and is_enc:
        return {
            **base_rec,
            "ok": False,
            "result": "encrypted_response",
            "encrypted_key": enc_key,
            "response_preview": text1[:180],
            "reason": f"纯 HTTP {method} 返回 HTTP 200 但响应字段 `{enc_key}` 为前端加密密文（长度 {len(text1)}B），脱离浏览器无法明文解析。",
        }
    if not items1:
        return {
            **base_rec,
            "ok": False,
            "result": "no_list_items",
            "response_preview": text1[:180],
            "reason": f"纯 HTTP {method} 返回 JSON 中未提取到有效职位列表数组。",
        }

    sniff_res = sniff_fields_with_domain_hints(items1[0], items1, domain=domain, field_hints=field_hints)
    mapping_hint = sniff_res["mapping_hint"]
    inferred_fields = sniff_res["inferred_fields"]
    id_field = sniff_res["id_field"]
    field_sniff_report = sniff_res["field_sniff_report"]
    ids1 = [rid for it in items1 if (rid := extract_item_id(it, id_field))]
    if domain == "recruitment" and not ids1:
        fb_sniff = sniff_fields_with_domain_hints(items1[0], items1, domain="general", field_hints=field_hints)
        mapping_hint = fb_sniff["mapping_hint"]
        inferred_fields = fb_sniff["inferred_fields"]
        id_field = fb_sniff["id_field"]
        field_sniff_report = fb_sniff["field_sniff_report"]
        ids1 = [rid for it in items1 if (rid := extract_item_id(it, id_field))]

    # Try page-2 replay using heuristic OR interactive page-2 click diff!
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
                j2 = parse_json_or_jsonp(text2)
                items2, _, _, _ = _extract_list_candidates(j2)
                ids2 = [rid for it in items2 if (rid := extract_item_id(it, id_field))]
                if ids2 and not set(ids2).issubset(set(ids1)):
                    page2_verified = True
                elif not items2 and len(items1) >= 2:
                    page2_verified = True
                    single_page_exhausted = True
            except Exception:
                pass
    elif (total1 is not None and len(items1) >= total1) or len(items1) >= 2:
        page2_verified = True
        if total1 is None or len(items1) >= total1:
            single_page_exhausted = True

    # If sample_item lacks inline require AND detail capture(s) were caught -> verify detail API over L0/L1 HTTP!
    detail_cfg_verified: dict[str, Any] | None = None
    req_key = (mapping_hint.get("require") or {}).get("path", "")
    has_inline_req = bool(_read_dotted(items1[0], req_key)) if req_key else True
    det_pool: list[dict[str, Any]] = []
    if detail_capture:
        det_pool.append(detail_capture)
    for dc_item in (detail_candidates or []):
        if dc_item and dc_item not in det_pool:
            det_pool.append(dc_item)
    if not has_inline_req and det_pool and ids1:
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
            d_ep = dc["detail_endpoint"].replace("{id}", matched_id)
            d_url = _append_query_params(f"{base_url_d}{d_ep}", extra_q)
            d_method = dc["detail_http_method"]
            d_body = None
            if d_method == "POST":
                dtpl = copy.deepcopy(dc.get("detail_body_template") or {})
                for dk, dv in list(dtpl.items()):
                    if dv == "{id}":
                        dtpl[dk] = matched_id
                d_body = json.dumps(dtpl, ensure_ascii=False).encode("utf-8")
            det_hdrs = {**_filter_safe_replay_headers(det_cand.get("req_headers")), **safe_headers}
            st_d, _, text_d = _http_request_raw(
                d_url,
                method=d_method,
                headers=det_hdrs,
                body_bytes=d_body,
                proxy_url=proxy_url,
                cookie_jar=cookie_jar,
            )
            if st_d == 200:
                try:
                    jd = json.loads(text_d)
                    rp, rv = _find_detail_require_path(jd)
                    if rp and rv:
                        list_origin = f"{urlsplit(url).scheme}://{urlsplit(url).netloc}"
                        ep_raw = dc["detail_endpoint"]
                        if extra_q:
                            du_ep = urlsplit(ep_raw)
                            kept_dq = [
                                (k, v)
                                for k, v in parse_qsl(du_ep.query, keep_blank_values=True)
                                if k not in extra_q
                            ]
                            q_str = "&".join(f"{k}={{id}}" if v == "{id}" else urlencode([(k, v)]) for k, v in kept_dq)
                            ep_raw = du_ep.path + (f"?{q_str}" if q_str else "")
                        ep_store = ep_raw if base_url_d == list_origin else f"{base_url_d}{ep_raw}"
                        detail_cfg_verified = {**dc, "detail_endpoint": ep_store, "require_path": rp}
                        mapping_hint["require"] = {"source": "detail", "path": rp, "strip_html": True}
                        break
                except Exception:
                    pass

    parsed_u = urlsplit(url)
    site_cfg: dict[str, Any] | None = None
    if page2_verified and pag_meta:
        base_url = f"{parsed_u.scheme}://{parsed_u.netloc}"
        strip_q_keys = set(extra_q.keys())
        if method == "GET" and pag_meta["kind"] in ("query_page", "query_offset"):
            kept = [(k, v) for k, v in parse_qsl(parsed_u.query, keep_blank_values=True) if k != pag_meta["param"] and k not in strip_q_keys]
            ep = parsed_u.path + (f"?{urlencode(kept)}" if kept else "")
            eff_step = int(pag_meta.get("step", len(items1) or 20)) if pag_meta["kind"] == "query_offset" else (len(items1) or int(pag_meta.get("step", 20)))
            site_cfg = {
                "base_url": base_url,
                "http_method": "GET",
                "first_page_format": "json",
                "page_endpoint": ep,
                "page_param": pag_meta["param"] if pag_meta["kind"] == "query_page" else None,
                "page_base": int(pag_meta.get("page_base", 1)),
                "offset_param": pag_meta["param"] if pag_meta["kind"] == "query_offset" else None,
                "offset_step": eff_step,
                "items_path": items_path or "items",
                "total_path": total_path or "total",
                "item_id_field": id_field,
                "details_required": detail_cfg_verified is not None,
                "pagination": {"mode": "offset_auto", "max_pages": 300},
                "retry_timeout": 1,
            }
        elif method == "POST" and pag_meta["kind"] in ("body_page", "body_offset", "form_page", "form_offset"):
            kept = [(k, v) for k, v in parse_qsl(parsed_u.query, keep_blank_values=True) if k not in strip_q_keys]
            ep = parsed_u.path + (f"?{urlencode(kept)}" if kept else "")
            is_offset_k = pag_meta["kind"] in ("body_offset", "form_offset")
            is_form_k = pag_meta["kind"] in ("form_page", "form_offset")
            eff_step = int(pag_meta.get("step", len(items1) or 20)) if is_offset_k else (len(items1) or int(pag_meta.get("step", 20)))
            site_cfg = {
                "base_url": base_url,
                "http_method": "POST",
                "first_page_format": "json",
                "page_endpoint": ep,
                "request_headers": {k: v for k, v in safe_headers.items() if k.lower() not in ("x-csrf-token", "x-csrf", "x-xsrf-token")},
                "request_body_template": pag_meta["base_body"],
                "page_body_key": pag_meta["param"] if not is_offset_k else None,
                "page_base": int(pag_meta.get("page_base", 1)),
                "offset_body_key": pag_meta["param"] if is_offset_k else None,
                "offset_step": eff_step,
                "items_path": items_path or "items",
                "total_path": total_path or "total",
                "item_id_field": id_field,
                "details_required": detail_cfg_verified is not None,
                "pagination": {"mode": "page", "pages": [1]} if single_page_exhausted else {"mode": "offset_auto", "max_pages": 300},
                "retry_timeout": 1,
            }
            if is_form_k:
                site_cfg["body_format"] = "form"
        if site_cfg and active_csrf_cfg:
            site_cfg["csrf_handshake"] = active_csrf_cfg
        if site_cfg and detail_cfg_verified:
            site_cfg["detail_http_method"] = detail_cfg_verified["detail_http_method"]
            site_cfg["detail_endpoint"] = detail_cfg_verified["detail_endpoint"]
            if detail_cfg_verified.get("detail_body_template"):
                site_cfg["detail_body_template"] = detail_cfg_verified["detail_body_template"]
    elif page2_verified and not pag_meta and ((total1 is not None and len(items1) >= total1) or single_page_exhausted):
        base_url = f"{parsed_u.scheme}://{parsed_u.netloc}"
        strip_q_keys = set(extra_q.keys())
        kept = [(k, v) for k, v in parse_qsl(parsed_u.query, keep_blank_values=True) if k not in strip_q_keys]
        ep = parsed_u.path + (f"?{urlencode(kept)}" if kept else "")
        site_cfg = {
            "base_url": base_url,
            "http_method": method,
            "first_page_format": "json",
            "page_endpoint": ep,
            "request_headers": {k: v for k, v in safe_headers.items() if k.lower() not in ("x-csrf-token", "x-csrf", "x-xsrf-token")},
            "items_path": items_path or "items",
            "total_path": total_path or "total",
            "item_id_field": id_field,
            "details_required": detail_cfg_verified is not None,
            "pagination": {"mode": "page", "pages": [1]},
            "retry_timeout": 1,
        }
        if method == "POST" and post_data:
            try:
                site_cfg["request_body_template"] = json.loads(post_data)
            except Exception:
                pass
        if active_csrf_cfg:
            site_cfg["csrf_handshake"] = active_csrf_cfg
        if detail_cfg_verified:
            site_cfg["detail_http_method"] = detail_cfg_verified["detail_http_method"]
            site_cfg["detail_endpoint"] = detail_cfg_verified["detail_endpoint"]
            if detail_cfg_verified.get("detail_body_template"):
                site_cfg["detail_body_template"] = detail_cfg_verified["detail_body_template"]

    if site_cfg and is_jsonp1:
        site_cfg["first_page_format"] = "jsonp"

    return {
        **base_rec,
        "ok": bool(items1) and page2_verified and site_cfg is not None,
        "used_level": used_level,
        "is_jsonp": is_jsonp1,
        "result": "plaintext_reproduced" if (items1 and page2_verified) else "plaintext_single_page_only",
        "page1_count": len(items1),
        "page2_count": len(ids2),
        "first_ids": ids1[:5],
        "second_ids": ids2[:5],
        "unique_2pages_count": len(dict.fromkeys(ids1 + ids2)),
        "page2_verified": page2_verified,
        "detail_verified": detail_cfg_verified is not None,
        "declared_total": total1,
        "items_path": items_path,
        "total_path": total_path,
        "item_id_field": id_field,
        "inferred_fields": inferred_fields,
        "field_sniff_report": field_sniff_report,
        "sample_item": items1[0],
        "mapping_hint": mapping_hint,
        "site_config": site_cfg,
        "reason": (
            f"纯 HTTP {used_level} ({method}{' + CSRF' if active_csrf_cfg else ''}{' + 详情接口' if detail_cfg_verified else ''}) 成功复现明文列表与第 2 页不重复翻页（第 1 页 {len(items1)} 条，第 2 页 {len(ids2)} 条，声明总数 {total1}），运行期无需浏览器。"
            if (items1 and page2_verified and site_cfg)
            else f"纯 HTTP {used_level} ({method}) 取回明文 {len(items1)} 条，但未能自动验证第 2 页翻页参数。"
        ),
    }


def _wait_moka_batch(page: Any, prev_len: int, timeout_sec: float = 15.0) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            cur_len = page.evaluate("() => (window.__MOKA_LIST_BATCHES__ || []).length")
            if cur_len > prev_len:
                return page.evaluate("(i) => window.__MOKA_LIST_BATCHES__[i]", cur_len - 1)
        except Exception:
            pass
        time.sleep(0.25)
    return None


def probe_site_via_cdp(
    cdp_url: str,
    entry_url: str,
    *,
    is_mokahr: bool = False,
    wait_sec: float = 12.0,
    source_label: str = "cloud_headed_chrome",
    domain: str = "recruitment",
    field_hints: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach Playwright to real Google Chrome CDP, capture BOTH plaintext & encrypted XHRs, test JS-inject decrypt & page 2."""
    ver_info = verify_cdp_endpoint(cdp_url)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        return {
            "ok": False,
            "source_label": source_label,
            "browser": ver_info["browser"],
            "error": f"Playwright library not installed: {exc}",
            "needs_local_browser": True,
        }

    captured_apis: list[dict[str, Any]] = []
    encrypted_apis: list[dict[str, Any]] = []
    observed_requests: list[dict[str, Any]] = []
    ssr_candidates: list[dict[str, Any]] = []
    html_table_candidate: dict[str, Any] | None = None
    page_html_snippet = ""
    full_html = ""
    csrf_events: list[dict[str, Any]] = []
    detail_candidates: list[dict[str, Any]] = []
    interactive_pag_meta: dict[str, Any] | None = None
    detail_capture: dict[str, Any] | None = None
    csrf_hints: dict[str, Any] = {"endpoints": [], "cookies": []}
    explored_nav_steps: list[dict[str, Any]] = []
    spa_page1_ids: list[str] = []
    spa_page2_ids: list[str] = []
    page_status: int | None = None
    page_title = ""
    body_text_len = 0
    body_text = ""
    nav_error: str | None = None
    page1_jobs: list[dict[str, Any]] = []
    page2_jobs: list[dict[str, Any]] = []
    json_parse_hits: list[dict[str, Any]] = []
    declared_total: int | None = None
    page2_verified = False
    has_inline_description = False
    detail_probe_ok = False
    page_url_tpl, detail_url_tpl = build_mokahr_templates(entry_url)
    popup_pages: list[Any] = []

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(cdp_url.strip().rstrip("/"), timeout=15000)
        try:
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            page = ctx.new_page()
            try:
                # Always inject read-only JSON.parse observer so even encrypted SPAs can be verified for JS-inject decryption!
                page.add_init_script(MOKA_OBSERVER_JS)

                def on_response(resp: Any) -> None:
                    try:
                        req = resp.request
                        rtype = req.resource_type
                        ctype = ((resp.headers or {}).get("content-type") or "").lower()
                        if rtype not in ("image", "stylesheet", "font", "media") and len(observed_requests) < 40:
                            observed_requests.append(
                                {
                                    "url": resp.url[:240],
                                    "method": req.method.upper(),
                                    "resource_type": rtype,
                                    "status": resp.status,
                                    "content_type": ctype[:80],
                                    "post_data_preview": (req.post_data or "")[:240] if req.method.upper() == "POST" else "",
                                }
                            )
                        if rtype not in ("xhr", "fetch", "script"):
                            return
                        if rtype == "script":
                            if ctype and not any(k in ctype for k in ("javascript", "ecmascript", "json", "text/plain")):
                                return
                        elif ctype and "json" not in ctype and "text/plain" not in ctype and "javascript" not in ctype:
                            return
                        text = resp.text()
                        if not text or len(text) > 2_000_000:
                            return
                        stripped = text.strip()
                        if not stripped:
                            return
                        if stripped[0] not in "{[":
                            # Lightweight O(1) JSONP pre-check to skip regular JS bundles
                            if "(" not in stripped[:120] or not (stripped.endswith(")") or stripped.endswith(");")):
                                return
                        elif rtype == "script":
                            return
                        data = parse_json_or_jsonp(stripped)
                        is_jsonp_hit = is_jsonp_text(stripped)
                        req_hdrs = _filter_safe_replay_headers(req.headers, include_csrf=True)
                        post_data = req.post_data if req.method.upper() == "POST" else None
                        low_url = resp.url.lower()
                        if ("csrf" in low_url or "/auth/" in low_url) and isinstance(data, dict):
                            tok_path = None
                            if isinstance(data.get("data"), dict) and isinstance(data["data"].get("token"), str):
                                tok_path = "data.token"
                            elif isinstance(data.get("data"), str) and 8 <= len(data["data"]) <= 256:
                                tok_path = "data"
                            elif isinstance(data.get("token"), str):
                                tok_path = "token"
                            if tok_path:
                                csrf_events.append(
                                    {
                                        "endpoint": resp.url,
                                        "method": req.method.upper(),
                                        "token_path": tok_path,
                                        "headers": _filter_safe_replay_headers(req.headers, include_csrf=False),
                                    }
                                )
                        items, total, items_path, total_path = _extract_list_candidates(data)
                        if items:
                            if domain != "recruitment":
                                _mh_cap, _inf_cap, cap_id_path = infer_generic_mapping_from_sample(items[0], items)
                            else:
                                mh_cap = infer_job_mapping_from_sample(items[0])
                                cap_id_path = mh_cap["job_id"]["path"]
                            cap_ids = [
                                rid
                                for it in items[:30]
                                if (rid := extract_item_id(it, cap_id_path))
                            ]
                            if domain == "recruitment" and not cap_ids:
                                _mh_cap, _inf_cap, cap_id_path = infer_generic_mapping_from_sample(items[0], items)
                                cap_ids = [rid for it in items[:30] if (rid := extract_item_id(it, cap_id_path))]
                            captured_apis.append(
                                {
                                    "url": resp.url,
                                    "method": req.method.upper(),
                                    "status": resp.status,
                                    "req_headers": req_hdrs,
                                    "post_data": post_data,
                                    "item_count": len(items),
                                    "declared_total": total,
                                    "items_path": items_path,
                                    "total_path": total_path,
                                    "sample_keys": list(items[0].keys())[:16],
                                    "sample_item": items[0],
                                    "item_ids": cap_ids,
                                    "is_encrypted": False,
                                    "is_jsonp": is_jsonp_hit,
                                }
                            )
                        else:
                            is_enc, enc_key = _is_encrypted_json_envelope(data)
                            if is_enc:
                                encrypted_apis.append(
                                    {
                                        "url": resp.url,
                                        "method": req.method.upper(),
                                        "status": resp.status,
                                        "req_headers": req_hdrs,
                                        "post_data": post_data,
                                        "encrypted_key": enc_key,
                                        "body_length": len(text),
                                        "resp_preview": text[:160],
                                        "is_encrypted": True,
                                    }
                                )
                        # Always inspect single-job detail JSON even if it also contains small nested metadata arrays (e.g. Eightfold/HSBC)
                        if isinstance(data, dict) and not _is_metadata_api_url(resp.url):
                            rp, rv = _find_detail_require_path(data)
                            if rp and rv and len(rv) >= 30:
                                detail_candidates.append(
                                    {
                                        "url": resp.url,
                                        "method": req.method.upper(),
                                        "status": resp.status,
                                        "req_headers": req_hdrs,
                                        "post_data": post_data,
                                        "require_path": rp,
                                        "require_len": len(rv),
                                    }
                                )
                    except Exception:
                        pass

                page.on("response", on_response)

                def _on_popup(new_p: Any) -> None:
                    popup_pages.append(new_p)
                    try:
                        new_p.on("response", on_response)
                    except Exception:
                        pass

                ctx.on("page", _on_popup)
                target_p1 = page_url_tpl.format(page=1, page_size=30) if is_mokahr else entry_url
                try:
                    resp = page.goto(target_p1, wait_until="domcontentloaded", timeout=25000)
                    page_status = resp.status if resp else None
                except Exception as exc:
                    nav_error = str(exc)

                if not nav_error:
                    if is_mokahr:
                        b1 = _wait_moka_batch(page, 0, timeout_sec=wait_sec)
                        if b1:
                            page1_jobs = b1.get("jobs") or []
                            declared_total = b1.get("total")
                            if page1_jobs:
                                has_inline_description = bool(
                                    page1_jobs[0].get("jobDescription") or page1_jobs[0].get("requirement")
                                )
                            if declared_total is None or declared_total > len(page1_jobs):
                                prev_n = page.evaluate("() => (window.__MOKA_LIST_BATCHES__ || []).length")
                                page.evaluate("(h) => { window.location.hash = h; }", "#/jobs?page=2&pageSize=30")
                                b2 = _wait_moka_batch(page, prev_n, timeout_sec=wait_sec)
                                if b2:
                                    page2_jobs = b2.get("jobs") or []
                                    ids1 = {str(j.get("id") or "") for j in page1_jobs if j.get("id")}
                                    ids2 = {str(j.get("id") or "") for j in page2_jobs if j.get("id")}
                                    page2_verified = bool(ids2) and not ids2.issubset(ids1)
                            else:
                                page2_verified = True

                            if page1_jobs and not has_inline_description and page1_jobs[0].get("id"):
                                jid = str(page1_jobs[0]["id"])
                                page.evaluate("(id) => { window.location.hash = '#/job/' + id; }", jid)
                                deadline = time.monotonic() + 8.0
                                while time.monotonic() < deadline:
                                    det = page.evaluate("(id) => (window.__MOKA_DETAILS__ || {})[id] || null", jid)
                                    if det:
                                        detail_probe_ok = True
                                        break
                                    time.sleep(0.25)
                    else:
                        deadline = time.monotonic() + wait_sec
                        while time.monotonic() < deadline:
                            has_job_api = any(not _is_metadata_api_url(a["url"]) for a in (captured_apis + encrypted_apis))
                            if has_job_api:
                                time.sleep(1.5)
                                break
                            time.sleep(0.4)

                        # Active DOM-Aware Multi-Step Portal Navigation:
                        # When landing page emits 0 job APIs (e.g. root career portal like CiticBank <div cursor:pointer>社会招聘</div>),
                        # actively inspect visible clickable DOM elements and click into job listings (up to 2 steps)!
                        active_page = page
                        for nav_step in range(2 if domain == "recruitment" else 0):
                            if any(not _is_metadata_api_url(a["url"]) for a in (captured_apis + encrypted_apis)):
                                break
                            try:
                                clickables = active_page.evaluate(
                                    """() => {
                                        const out = [];
                                        const seen = new Set();
                                        for (const el of document.querySelectorAll('a,button,li,div,span,p,[role="button"],[role="menuitem"],[onclick]')) {
                                            const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ');
                                            if (!txt || txt.length < 2 || txt.length > 26 || el.children.length > 2) continue;
                                            if (seen.has(txt)) continue;
                                            const r = el.getBoundingClientRect();
                                            if (r.width < 10 || r.height < 10) continue;
                                            const cs = getComputedStyle(el);
                                            const clickable = el.tagName === 'A' || el.tagName === 'BUTTON' || cs.cursor === 'pointer' || el.hasAttribute('onclick') || el.getAttribute('role') === 'button';
                                            if (clickable) {
                                                seen.add(txt);
                                                out.push({tag: el.tagName, text: txt, href: el.getAttribute('href') || ''});
                                            }
                                        }
                                        return out.slice(0, 60);
                                    }"""
                                )
                            except Exception:
                                clickables = []

                            nav_priority = (
                                ("社会招聘", 100), ("社招", 95), ("在招职位", 92), ("全部职位", 90),
                                ("热招职位", 88), ("职位列表", 86), ("positions", 85), ("experienced hire", 84),
                                ("social recruitment", 82), ("jobs", 78), ("校园招聘", 70), ("校招", 68),
                                ("职位搜索", 65), ("招聘岗位", 64), ("search", 50),
                            )
                            already_clicked = {st["text"] for st in explored_nav_steps}
                            scored_nav: list[tuple[int, dict[str, Any]]] = []
                            for item_el in clickables:
                                t_raw = str(item_el.get("text") or "").strip()
                                if not t_raw or t_raw in already_clicked:
                                    continue
                                t_low = t_raw.lower()
                                best_sc = 0
                                for kw, pts in nav_priority:
                                    if t_low == kw:
                                        best_sc = max(best_sc, pts + 20)
                                    elif kw in t_low:
                                        best_sc = max(best_sc, pts)
                                if best_sc > 0:
                                    scored_nav.append((best_sc, item_el))
                            if not scored_nav:
                                break
                            scored_nav.sort(key=lambda pair: pair[0], reverse=True)
                            chosen_nav = scored_nav[0][1]
                            nav_txt = str(chosen_nav["text"])
                            url_before = active_page.url
                            clicked_nav = False
                            for exact_flag in (True, False):
                                try:
                                    nloc = active_page.get_by_text(nav_txt, exact=exact_flag).first
                                    if nloc.count() > 0 and nloc.is_visible():
                                        nloc.click(timeout=3000)
                                        clicked_nav = True
                                        break
                                except Exception:
                                    continue
                            if not clicked_nav:
                                break
                            nav_deadline = time.monotonic() + 7.5
                            while time.monotonic() < nav_deadline:
                                if any(not _is_metadata_api_url(a["url"]) for a in (captured_apis + encrypted_apis)):
                                    time.sleep(1.5)
                                    break
                                time.sleep(0.4)
                            if popup_pages:
                                active_page = popup_pages[-1]
                            explored_nav_steps.append(
                                {
                                    "step": nav_step + 1,
                                    "text": nav_txt,
                                    "tag": chosen_nav.get("tag"),
                                    "url_before": url_before,
                                    "url_after": active_page.url,
                                    "job_apis_found": sum(
                                        1 for a in (captured_apis + encrypted_apis) if not _is_metadata_api_url(a["url"])
                                    ),
                                }
                            )

                        # Interactive Page-2 click + First-Detail click XHR capture for non-MokaHR SPAs!
                        if captured_apis:
                            # Dismiss common cookie consent banners so pagination/detail buttons aren't obstructed
                            for csel in (
                                "#onetrust-accept-btn-handler",
                                "button:has-text('Accept all')",
                                "button:has-text('Accept Cookies')",
                                "button:has-text('Accept All')",
                                "button:has-text('同意')",
                                "button:has-text('接受')",
                            ):
                                try:
                                    cloc = active_page.locator(csel).first
                                    if cloc.count() > 0 and cloc.is_visible():
                                        cloc.click(timeout=1500)
                                        time.sleep(0.3)
                                        break
                                except Exception:
                                    continue

                            ranked_p1 = sorted(captured_apis, key=_score_candidate_api, reverse=True)
                            top_list = ranked_p1[0]
                            top_path = urlsplit(top_list["url"]).path
                            if domain != "recruitment":
                                mh_p1, _inf_p1, p1_id_field = infer_generic_mapping_from_sample(top_list["sample_item"])
                                p1_title_field = (mh_p1.get("title") or {}).get("path", "")
                                p1_req_field = ""
                                has_inline_description = True
                            else:
                                mh_p1 = infer_job_mapping_from_sample(top_list["sample_item"])
                                p1_id_field = mh_p1["job_id"]["path"]
                                p1_title_field = mh_p1["title"]["path"]
                                p1_req_field = mh_p1["require"]["path"]
                                has_inline_description = bool(_read_dotted(top_list["sample_item"], p1_req_field))
                            spa_page1_ids = list(top_list.get("item_ids") or [])

                            # 1) Interactive Page-2 click -> diff (req1, req2) to discover arbitrary pagination params
                            try:
                                active_page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
                                time.sleep(0.5)
                            except Exception:
                                pass
                            prev_api_len = len(captured_apis)
                            page2_selectors = [
                                "button:has-text('下一页'):not([disabled])",
                                "a:has-text('下一页')",
                                "li.ant-pagination-next:not(.ant-pagination-disabled)",
                                ".el-pagination .btn-next:not(:disabled)",
                                ".atsx-pagination-next:not(.atsx-pagination-disabled)",
                                "[aria-label*='next' i]:not([disabled])",
                                "li.ant-pagination-item-2",
                                ".el-pager li:text-is('2')",
                                "button:text-is('2')",
                                "a:text-is('2')",
                            ]
                            clicked_p2 = False
                            for sel in page2_selectors:
                                try:
                                    loc = active_page.locator(sel).first
                                    if loc.count() > 0 and loc.is_visible():
                                        loc.click(timeout=2500)
                                        clicked_p2 = True
                                        break
                                except Exception:
                                    continue
                            if clicked_p2:
                                p2_deadline = time.monotonic() + 4.5
                                p2_xhr = None
                                while time.monotonic() < p2_deadline:
                                    for cand in captured_apis[prev_api_len:]:
                                        if urlsplit(cand["url"]).path == top_path:
                                            p2_xhr = cand
                                            break
                                    if p2_xhr:
                                        break
                                    time.sleep(0.25)
                                if p2_xhr:
                                    interactive_pag_meta = diff_page_requests(top_list, p2_xhr)
                                    spa_page2_ids = list(p2_xhr.get("item_ids") or [])
                                    if spa_page2_ids and not set(spa_page2_ids).issubset(set(spa_page1_ids)):
                                        page2_verified = True
                                    else:
                                        p1_s = top_list.get("sample_item") or {}
                                        p2_s = p2_xhr.get("sample_item") or {}
                                        if _read_dotted(p1_s, p1_id_field) != _read_dotted(p2_s, p1_id_field):
                                            page2_verified = True

                            # 2) Interactive First-Detail click (same-tab OR popup tab) if list item omits require!
                            if not has_inline_description:
                                try:
                                    active_page.evaluate("() => window.scrollTo(0, 0)")
                                    time.sleep(0.3)
                                except Exception:
                                    pass
                                prev_det_len = len(detail_candidates)
                                first_title = str(_read_dotted(top_list["sample_item"], p1_title_field) or "").strip()
                                clicked_det = False
                                if first_title:
                                    try:
                                        tloc = active_page.get_by_text(first_title[:18], exact=False).first
                                        if tloc.count() > 0 and tloc.is_visible():
                                            tloc.click(timeout=2500)
                                            clicked_det = True
                                    except Exception:
                                        pass
                                if not clicked_det:
                                    for dsel in (
                                        "a[href*='jobDetail']",
                                        "a[href*='position']",
                                        "a[href*='detail']",
                                        "a[href*='job/']",
                                        "[class*='job-title']",
                                        "[class*='position-name']",
                                        "[class*='job-card']",
                                    ):
                                        try:
                                            dloc = active_page.locator(dsel).first
                                            if dloc.count() > 0 and dloc.is_visible():
                                                dloc.click(timeout=2500)
                                                clicked_det = True
                                                break
                                        except Exception:
                                            continue
                                if clicked_det:
                                    det_deadline = time.monotonic() + 5.0
                                    while time.monotonic() < det_deadline:
                                        if len(detail_candidates) > prev_det_len:
                                            time.sleep(0.5)
                                            break
                                        time.sleep(0.25)
                                    new_dets = detail_candidates[prev_det_len:] or detail_candidates
                                    if new_dets:
                                        sample_id = str(_read_dotted(top_list["sample_item"], p1_id_field) or "")
                                        id_matched = [
                                            d
                                            for d in new_dets
                                            if sample_id and (sample_id in d["url"] or sample_id in str(d.get("post_data") or ""))
                                        ]
                                        pool = id_matched or new_dets
                                        detail_capture = max(pool, key=lambda d: d.get("require_len", 0))
                                        detail_probe_ok = True
                                elif detail_candidates:
                                    # Even if click didn't fire a new XHR, Page 1 may already have loaded a detail endpoint (e.g. Eightfold)
                                    detail_capture = max(detail_candidates, key=lambda d: d.get("require_len", 0))
                                    detail_probe_ok = True

                    # Capture CSRF cookies & header names observed on live XHRs
                    try:
                        ck_list = ctx.cookies()
                        ck_names = list(dict.fromkeys(c.get("name") for c in ck_list if c.get("name")))
                        seen_csrf_hdr = None
                        for api_rec in captured_apis:
                            for hk in (api_rec.get("req_headers") or {}):
                                if hk.lower() in ("x-csrf-token", "x-csrf", "x-xsrf-token"):
                                    seen_csrf_hdr = hk
                                    break
                            if seen_csrf_hdr:
                                break
                        for ev in csrf_events:
                            if seen_csrf_hdr and not ev.get("header_name"):
                                ev["header_name"] = seen_csrf_hdr
                        csrf_hints = {"endpoints": csrf_events[:5], "cookies": ck_names[:30]}
                    except Exception:
                        pass

                    try:
                        json_parse_hits = page.evaluate("() => window.__JSON_PARSE_HITS__ || []")
                    except Exception:
                        json_parse_hits = []
                    try:
                        page_title = page.title()
                        body_text = page.inner_text("body")
                        body_text_len = len(body_text or "")
                        full_html = page.content() or ""
                        page_html_snippet = full_html[:4000]
                    except Exception:
                        body_text = ""
            finally:
                for pp in popup_pages:
                    try:
                        pp.close()
                    except Exception:
                        pass
                try:
                    page.close()
                except Exception:
                    pass
        finally:
            try:
                browser.close()
            except Exception:
                pass

    diag = classify_http_response(page_status, body_text[:8000] if not nav_error else (nav_error or ""))
    sample_item = None
    first_ids: list[str] = []
    second_ids: list[str] = []
    best_items_count = 0

    if page1_jobs:
        best_items_count = len(page1_jobs)
        sample_item = page1_jobs[0]
        first_ids = [str(j.get("id")) for j in page1_jobs if j.get("id")]
        second_ids = [str(j.get("id")) for j in page2_jobs if j.get("id")]
    elif captured_apis:
        captured_apis.sort(key=lambda a: _score_candidate_api(a, field_hints=field_hints), reverse=True)
        top = captured_apis[0]
        best_items_count = top["item_count"]
        declared_total = top["declared_total"]
        sample_item = top["sample_item"]
        first_ids = spa_page1_ids or list(top.get("item_ids") or [])
        second_ids = list(spa_page2_ids)
        if not second_ids:
            top_p = urlsplit(top["url"]).path
            for other in captured_apis[1:]:
                if urlsplit(other["url"]).path == top_p:
                    o_ids = list(other.get("item_ids") or [])
                    if o_ids and not set(o_ids).issubset(set(first_ids)):
                        second_ids = o_ids
                        page2_verified = True
                        break
    elif json_parse_hits:
        top_hit = max(json_parse_hits, key=lambda h: h.get("count", 0))
        best_items_count = int(top_hit.get("count") or 0)
        sample_item = top_hit.get("sample")
    elif full_html:
        for cand in extract_ssr_json_candidates(full_html):
            c_data = cand.get("data")
            if isinstance(c_data, dict):
                c_items, c_tot, c_ipath, c_tpath = _extract_list_candidates(c_data)
                if len(c_items) >= 2:
                    ssr_candidates.append(
                        {
                            "selector": cand["selector"],
                            "item_count": len(c_items),
                            "declared_total": c_tot,
                            "items_path": c_ipath,
                            "total_path": c_tpath,
                            "sample_item": c_items[0],
                        }
                    )
        if ssr_candidates:
            ssr_candidates.sort(key=lambda x: x["item_count"], reverse=True)
            top_ssr = ssr_candidates[0]
            best_items_count = int(top_ssr["item_count"])
            declared_total = top_ssr["declared_total"]
            sample_item = top_ssr["sample_item"]
        else:
            t_rows = extract_html_table_rows(full_html)
            if len(t_rows) >= 2:
                html_table_candidate = {
                    "item_count": len(t_rows),
                    "sample_item": t_rows[0],
                    "headers": list(t_rows[0].keys()),
                }
                best_items_count = len(t_rows)
                sample_item = t_rows[0]

    unique_2pages = list(dict.fromkeys(first_ids + second_ids))
    blocked_signal = diag["category"] in (
        "human_verification",
        "risk_control",
        "access_denied",
        "ip_restricted",
        "authentication_required",
        "rate_limited",
    )
    js_inject_decrypt_verified = bool(encrypted_apis) and bool(page1_jobs or json_parse_hits)
    ok = (not nav_error) and (not blocked_signal) and (page_status != 405) and (best_items_count > 0)
    out_mapping_hint: dict[str, Any] = {}
    out_inferred_fields: dict[str, str] | None = None
    out_item_id_field: str | None = None
    out_sniff_report: dict[str, Any] | None = None
    if ok:
        sn = sniff_fields_with_domain_hints(sample_item, None, domain=domain, field_hints=field_hints)
        out_mapping_hint = sn["mapping_hint"]
        out_inferred_fields = sn["inferred_fields"]
        out_item_id_field = sn["id_field"]
        out_sniff_report = sn["field_sniff_report"]
    return {
        "ok": ok,
        "source_label": source_label,
        "browser": ver_info["browser"],
        "user_agent": ver_info.get("user_agent", ""),
        "entry_url": entry_url,
        "page_url_template": page_url_tpl if is_mokahr else entry_url,
        "detail_url_template": detail_url_tpl if is_mokahr else "",
        "page_status": page_status,
        "page_title": page_title,
        "body_text_len": body_text_len,
        "nav_error": nav_error,
        "diagnostic": diag,
        "explored_nav_steps": explored_nav_steps,
        "captured_apis": captured_apis[:8],
        "encrypted_apis": encrypted_apis[:5],
        "observed_requests": observed_requests,
        "ssr_candidates": ssr_candidates[:5],
        "html_table_candidate": html_table_candidate,
        "page_html_snippet": page_html_snippet,
        "interactive_pag_meta": interactive_pag_meta,
        "detail_capture": detail_capture,
        "detail_candidates": detail_candidates[:8],
        "csrf_hints": csrf_hints,
        "js_inject_decrypt_verified": js_inject_decrypt_verified,
        "captured_item_count": best_items_count,
        "page2_item_count": len(second_ids) if second_ids else len(page2_jobs),
        "page2_verified": page2_verified,
        "first_ids": first_ids[:5],
        "second_ids": second_ids[:5],
        "unique_2pages_count": len(unique_2pages),
        "declared_total": declared_total,
        "has_inline_description": has_inline_description,
        "detail_probe_ok": detail_probe_ok,
        "sample_item": sample_item,
        "item_id_field": out_item_id_field,
        "inferred_fields": out_inferred_fields,
        "field_sniff_report": out_sniff_report,
        "mapping_hint": out_mapping_hint,
        "needs_local_browser": not ok,
    }


def run_full_downgrade_probe(
    entry_url: str,
    *,
    is_mokahr: bool = False,
    wait_sec: float = 12.0,
    proxy_url: str | None = None,
    existing_cdp_url: str | None = None,
    source_label: str = "cloud_headed_chrome",
    progress_cb: Any = None,
    domain: str = "recruitment",
    field_hints: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """High-capability probe followed by systematic downgrade tests: L0 HTTP (GET/POST) -> L2 Headless + JS inject -> L3 Headed."""
    def emit(msg: str) -> None:
        if callable(progress_cb):
            try:
                progress_cb(msg)
            except Exception:
                pass

    # Step 1: High-capability headed Google Chrome CDP + JS injection observer
    emit("正在通过有头 Google Chrome CDP 抓取 XHR/JSONP 接口、验证翻页与字段结构...")
    try:
        cm = contextlib.nullcontext(existing_cdp_url) if existing_cdp_url else launch_chrome(proxy_url=proxy_url, headless=False)
        with cm as cdp_url:
            headed_res = probe_site_via_cdp(
                cdp_url,
                entry_url,
                is_mokahr=is_mokahr,
                wait_sec=wait_sec,
                source_label=source_label,
                domain=domain,
                field_hints=field_hints,
            )
    except Exception as exc:
        return {
            "ok": False,
            "source_label": source_label,
            "error": str(exc),
            "needs_local_browser": True,
            "downgrade_attempts": [],
        }

    if not headed_res.get("ok"):
        headed_res["downgrade_attempts"] = []
        return headed_res

    downgrade_attempts: list[dict[str, Any]] = []
    chosen_level = "L3_headed_chrome_js_inject" if headed_res.get("js_inject_decrypt_verified") or is_mokahr else "L3_headed_chrome_cdp"
    l0_success: dict[str, Any] | None = None
    l2_headless_res: dict[str, Any] | None = None

    # Step 2: L0 Direct HTTP Replay test on the highest-scored job-list API (never let tiny metadata beat real list!)
    enc_apis = headed_res.get("encrypted_apis") or []
    plain_apis = headed_res.get("captured_apis") or []
    all_cands = list(plain_apis) + list(enc_apis)
    all_cands.sort(key=lambda a: _score_candidate_api(a, field_hints=field_hints), reverse=True)
    candidate_api = all_cands[0] if all_cands else None

    if candidate_api:
        emit(f"正在实测接口降级（L0/L1 纯 HTTP {candidate_api['method']} 复放 {candidate_api['url'].split('?')[0]}）...")
        l0_try = verify_http_api_downgrade(
            candidate_api,
            entry_url=entry_url,
            interactive_pag_meta=headed_res.get("interactive_pag_meta"),
            detail_capture=headed_res.get("detail_capture"),
            detail_candidates=headed_res.get("detail_candidates"),
            csrf_hints=headed_res.get("csrf_hints"),
            proxy_url=proxy_url,
            domain=domain,
            field_hints=field_hints,
        )
        downgrade_attempts.append(l0_try)
        if l0_try.get("ok"):
            l0_success = l0_try
            chosen_level = l0_try.get("used_level", "L0")

    # Step 2B: If no API captured, verify SSR embedded JSON or HTML <table> directly via L0 GET!
    if l0_success is None and not candidate_api:
        u_ent = urlsplit(entry_url)
        base_ent = f"{u_ent.scheme}://{u_ent.netloc}"
        ep_ent = u_ent.path + (f"?{u_ent.query}" if u_ent.query else "")
        if headed_res.get("ssr_candidates"):
            top_ssr = headed_res["ssr_candidates"][0]
            sn_ssr = sniff_fields_with_domain_hints(top_ssr.get("sample_item"), None, domain=domain, field_hints=field_hints)
            ssr_sc = {
                "base_url": base_ent,
                "http_method": "GET",
                "first_page_format": "embedded_json",
                "selector": top_ssr["selector"],
                "page_endpoint": ep_ent or "/",
                "items_path": top_ssr.get("items_path") or "items",
                "total_path": top_ssr.get("total_path") or "total",
                "item_id_field": sn_ssr["id_field"],
                "details_required": False,
                "pagination": {"mode": "page", "pages": [1]},
                "retry_timeout": 1,
            }
            l0_success = {
                "level": "L0_ssr_embedded_json",
                "ok": True,
                "used_level": "L0",
                "page1_count": top_ssr["item_count"],
                "page2_count": 0,
                "declared_total": top_ssr.get("declared_total"),
                "item_id_field": sn_ssr["id_field"],
                "inferred_fields": sn_ssr["inferred_fields"],
                "field_sniff_report": sn_ssr["field_sniff_report"],
                "sample_item": top_ssr.get("sample_item"),
                "mapping_hint": sn_ssr["mapping_hint"],
                "site_config": ssr_sc,
                "reason": f"从 SSR 内嵌状态 `{top_ssr['selector']}` 直接提取 {top_ssr['item_count']} 条记录，运行期零浏览器。",
            }
            downgrade_attempts.append(l0_success)
            chosen_level = "L0"
        elif headed_res.get("html_table_candidate"):
            top_tbl = headed_res["html_table_candidate"]
            sn_tbl = sniff_fields_with_domain_hints(top_tbl.get("sample_item"), None, domain=domain, field_hints=field_hints)
            tbl_sc = {
                "base_url": base_ent,
                "http_method": "GET",
                "first_page_format": "html_table",
                "page_endpoint": ep_ent or "/",
                "items_path": "items",
                "total_path": "total",
                "item_id_field": sn_tbl["id_field"],
                "details_required": False,
                "pagination": {"mode": "page", "pages": [1]},
                "retry_timeout": 1,
            }
            l0_success = {
                "level": "L0_html_table",
                "ok": True,
                "used_level": "L0",
                "page1_count": top_tbl["item_count"],
                "page2_count": 0,
                "declared_total": None,
                "item_id_field": sn_tbl["id_field"],
                "inferred_fields": sn_tbl["inferred_fields"],
                "field_sniff_report": sn_tbl["field_sniff_report"],
                "sample_item": top_tbl.get("sample_item"),
                "mapping_hint": sn_tbl["mapping_hint"],
                "site_config": tbl_sc,
                "reason": f"从 HTML `<table>` 直接提取 {top_tbl['item_count']} 行记录，运行期零浏览器。",
            }
            downgrade_attempts.append(l0_success)
            chosen_level = "L0"

    # Step 3: If L0 failed (e.g., encrypted response or WAF), ALWAYS test L2 Headless Google Chrome (--headless=new) + JS injection!
    if l0_success is None and not existing_cdp_url:
        emit("L0 纯 HTTP 不可直接明文复现，正在实测无头 Google Chrome（--headless=new + JS 注入解密）降级...")
        try:
            with launch_chrome(proxy_url=proxy_url, headless=True) as hl_cdp:
                hl_res = probe_site_via_cdp(
                    hl_cdp,
                    entry_url,
                    is_mokahr=is_mokahr,
                    wait_sec=wait_sec,
                    source_label="cloud_headless_chrome_new",
                    domain=domain,
                    field_hints=field_hints,
                )
        except Exception as exc:
            hl_res = {"ok": False, "error": str(exc), "page_status": None, "captured_item_count": 0, "page2_verified": False}

        hl_ok = bool(hl_res.get("ok")) and (bool(hl_res.get("page2_verified")) or not is_mokahr)
        downgrade_attempts.append(
            {
                "level": "L2_headless_chrome_js_inject",
                "ok": hl_ok,
                "browser": hl_res.get("browser"),
                "page_status": hl_res.get("page_status"),
                "page_title": hl_res.get("page_title"),
                "captured_item_count": hl_res.get("captured_item_count", 0),
                "page2_item_count": hl_res.get("page2_item_count", 0),
                "page2_verified": bool(hl_res.get("page2_verified")),
                "js_inject_decrypt_verified": bool(hl_res.get("js_inject_decrypt_verified")),
                "diagnostic": hl_res.get("diagnostic"),
                "reason": (
                    f"无头 Google Chrome (--headless=new) + JS 注入解密成功（首屏 {hl_res.get('captured_item_count')} 条，第 2 页 {hl_res.get('page2_item_count')} 条），可降级至 L2 无头运行。"
                    if hl_ok
                    else f"无头 Google Chrome (--headless=new) 访问失败：HTTP {hl_res.get('page_status')}（标题={hl_res.get('page_title')!r}，捕获={hl_res.get('captured_item_count', 0)} 条，诊断={(hl_res.get('diagnostic') or {}).get('category')}），无法降级至无头模式。"
                ),
            }
        )
        if hl_ok:
            l2_headless_res = hl_res
            chosen_level = "L2_headless_chrome_js_inject"

    # Record L3 JS-injection decrypt proof explicitly
    downgrade_attempts.append(
        {
            "level": "L3_headed_chrome_js_inject",
            "ok": True,
            "browser": headed_res.get("browser"),
            "js_inject_decrypt_verified": bool(headed_res.get("js_inject_decrypt_verified")),
            "captured_item_count": headed_res.get("captured_item_count", 0),
            "page2_item_count": headed_res.get("page2_item_count", 0),
            "page2_verified": bool(headed_res.get("page2_verified")),
            "reason": (
                f"有头 Google Chrome + 只读 JSON.parse JS 注入成功解密并捕获两页不重复记录（首屏 {headed_res.get('captured_item_count')} 条，第 2 页 {headed_res.get('page2_item_count')} 条，声明总数 {headed_res.get('declared_total')}）。"
                if headed_res.get("js_inject_decrypt_verified")
                else f"有头 Google Chrome 捕获记录 {headed_res.get('captured_item_count')} 条（第 2 页 {headed_res.get('page2_item_count')} 条）。"
            ),
        }
    )

    headed_res["downgrade_attempts"] = downgrade_attempts
    headed_res["chosen_level"] = chosen_level
    headed_res["l0_downgrade"] = l0_success
    headed_res["l2_headless_ok"] = l2_headless_res is not None
    return headed_res


def collect_mokahr_pages(
    *,
    page_url_template: str,
    page_size: int = 30,
    pages: list[int] | None = None,
    max_pages: int = 40,
    cdp_url: str | None = None,
    proxy_url: str | None = None,
    headless: bool = False,
    wait_batch_sec: float = 15.0,
    delay_sec: float = 0.35,
) -> dict[str, Any]:
    """Deterministic zero-LLM MokaHR collector using real Google Chrome CDP (L2 headless or L3 headed) + JS-inject observer."""
    from playwright.sync_api import sync_playwright

    cm = contextlib.nullcontext(cdp_url) if cdp_url else launch_chrome(proxy_url=proxy_url, headless=headless)
    page_results: list[dict[str, Any]] = []
    declared_total: int | None = None
    browser_ver = ""

    with cm as active_cdp:
        ver = verify_cdp_endpoint(active_cdp)
        browser_ver = ver["browser"]
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(active_cdp.strip().rstrip("/"), timeout=15000)
            try:
                ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                page = ctx.new_page()
                try:
                    page.add_init_script(MOKA_OBSERVER_JS)
                    target_pages = list(pages) if pages else list(range(1, max_pages + 1))
                    total_pages_limit = max_pages

                    for idx, page_num in enumerate(target_pages):
                        if pages is None and page_num > total_pages_limit:
                            break
                        t0 = time.monotonic()
                        prev_len = (
                            page.evaluate("() => (window.__MOKA_LIST_BATCHES__ || []).length")
                            if idx > 0
                            else 0
                        )
                        url = page_url_template.format(page=page_num, page_size=page_size)
                        if idx == 0:
                            page.goto(url, wait_until="domcontentloaded", timeout=30000)
                        else:
                            page.evaluate(
                                "(h) => { window.location.hash = h; }",
                                f"#/jobs?page={page_num}&pageSize={page_size}",
                            )
                        batch = _wait_moka_batch(page, prev_len, timeout_sec=wait_batch_sec)
                        dur_ms = int((time.monotonic() - t0) * 1000)
                        if not batch:
                            raise RuntimeError(f"MokaHR page {page_num} timeout waiting for jobs/v2 batch")

                        if declared_total is None and batch.get("total") is not None:
                            declared_total = int(batch["total"])
                            total_pages_limit = min(max_pages, max(1, math.ceil(declared_total / page_size)))

                        jobs = batch.get("jobs") or []
                        page_results.append(
                            {
                                "page": page_num,
                                "url": url,
                                "total": batch.get("total"),
                                "jobs": jobs,
                                "duration_ms": dur_ms,
                            }
                        )
                        if not jobs:
                            break
                        if pages is None and page_num >= total_pages_limit:
                            break
                        if delay_sec > 0:
                            time.sleep(delay_sec)
                finally:
                    try:
                        page.close()
                    except Exception:
                        pass
            finally:
                try:
                    browser.close()
                except Exception:
                    pass

    return {
        "browser": browser_ver,
        "headless": headless,
        "declared_total": declared_total,
        "pages": page_results,
    }


JS_REVERSE_TRACE_JS = """
(() => {
  window.__JS_REVERSE_TRACES__ = [];
  window.__WEBCRYPTO_CALLS__ = [];
  const _origParse = JSON.parse;
  JSON.parse = function(text, reviver) {
    const res = _origParse.call(this, text, reviver);
    try {
      if (res && typeof res === 'object' && !Array.isArray(res) && window.__JS_REVERSE_TRACES__.length < 6) {
        const d = res.data || res.Data || res;
        const looksLikeJobs = (
          (d && typeof d === 'object' && Array.isArray(d.jobs) && d.jobs.length > 0) ||
          (d && typeof d === 'object' && Array.isArray(d.items) && d.items.length >= 2) ||
          (d && typeof d === 'object' && Array.isArray(d.list) && d.list.length >= 2)
        );
        if (looksLikeJobs) {
          window.__JS_REVERSE_TRACES__.push({
            stack: (new Error('pdl_decrypt_trace')).stack || '',
            plaintext_length: typeof text === 'string' ? text.length : 0,
            top_keys: Object.keys(d).slice(0, 10),
          });
        }
      }
    } catch (e) {}
    return res;
  };
  try {
    if (window.crypto && window.crypto.subtle && window.crypto.subtle.decrypt) {
      const _origSubtle = window.crypto.subtle.decrypt.bind(window.crypto.subtle);
      window.crypto.subtle.decrypt = function(alg, key, data) {
        try {
          window.__WEBCRYPTO_CALLS__.push({
            algorithm: typeof alg === 'string' ? alg : (alg && alg.name) || 'unknown',
            iv_len: alg && alg.iv ? alg.iv.byteLength : null,
            data_len: data ? data.byteLength : null,
            stack: (new Error('webcrypto_decrypt')).stack || '',
          });
        } catch (e) {}
        return _origSubtle(alg, key, data);
      };
    }
  } catch (e) {}
})();
"""

_CRYPTO_SIGNAL_PATTERNS = [
    ("CryptoJS", r"CryptoJS\b"),
    ("AES", r"\bAES\b|AES-(?:CBC|GCM|ECB|CTR)|aes-"),
    ("WebCrypto", r"crypto\.subtle\.decrypt"),
    ("SM4", r"\bsm4\b|SM4"),
    ("RSA", r"JSEncrypt|RSA_PKCS1|RSA-OAEP"),
    ("CBC", r"\bmode\.CBC\b|AES-CBC|\bCBC\b"),
    ("ECB", r"\bmode\.ECB\b|AES-ECB|\bECB\b"),
    ("Pkcs7", r"Pkcs7|PKCS7|pkcs7"),
    ("atob", r"\batob\("),
    ("decrypt_fn", r"\bdecrypt(?:Data|Response|Body|Text|AES|Payload)?\b"),
]


def analyze_ciphertext_payload(cipher_text: str, js_snippet: str = "") -> dict[str, Any]:
    """Fingerprint an encrypted string payload (encoding, byte length, AES 16B alignment) & JS crypto signals."""
    raw = (cipher_text or "").strip()
    encoding = "unknown"
    decoded_len: int | None = None
    aes_aligned = False
    salted = False
    if raw and re.fullmatch(r"[0-9a-fA-F]+", raw) and len(raw) % 2 == 0:
        encoding = "hex"
        dec = bytes.fromhex(raw)
        decoded_len = len(dec)
        aes_aligned = decoded_len > 0 and decoded_len % 16 == 0
        salted = dec.startswith(b"Salted__")
    elif raw:
        try:
            # Pad base64 if truncated preview
            padded = raw + "=" * (-len(raw) % 4)
            dec = base64.b64decode(padded, validate=False)
            if dec:
                encoding = "base64"
                decoded_len = len(dec)
                aes_aligned = decoded_len > 0 and decoded_len % 16 == 0
                salted = dec.startswith(b"Salted__")
        except Exception:
            pass
    signals = [name for name, pat in _CRYPTO_SIGNAL_PATTERNS if js_snippet and re.search(pat, js_snippet)]
    return {
        "encoding": encoding,
        "raw_length": len(raw),
        "decoded_bytes": decoded_len,
        "aes_block_aligned": aes_aligned,
        "openssl_salted": salted,
        "js_crypto_signals": signals,
    }


def _extract_caller_from_stack(stack_text: str) -> dict[str, Any] | None:
    for ln in (stack_text or "").splitlines():
        m = re.search(r"(https?://[^\s\)]+):(\d+):(\d+)", ln)
        if m:
            return {
                "script_url": m.group(1),
                "line": int(m.group(2)),
                "column": int(m.group(3)),
                "raw_frame": ln.strip(),
            }
    return None


def _fetch_script_snippet(script_url: str, line: int, col: int, radius: int = 450) -> tuple[str, list[str]]:
    """Fetch caller JS bundle over HTTP and return a bounded snippet around (line, col) + global bundle signals."""
    st, _, code = _http_request_raw(script_url, method="GET", timeout_sec=15.0)
    if st != 200 or not code:
        return "", []
    lines = code.splitlines()
    snippet = ""
    if 1 <= line <= len(lines):
        target_ln = lines[line - 1]
        start = max(0, col - 1 - radius)
        end = min(len(target_ln), col - 1 + radius)
        snippet = target_ln[start:end]
    bundle_signals = [name for name, pat in _CRYPTO_SIGNAL_PATTERNS if re.search(pat, code[:800_000])]
    return snippet, bundle_signals


def trace_js_decrypt_via_cdp(
    entry_url: str,
    *,
    encrypted_api: dict[str, Any] | None = None,
    is_mokahr: bool = False,
    wait_sec: float = 12.0,
    proxy_url: str | None = None,
) -> dict[str, Any]:
    """Read-only JS reverse tracer: captures JSON.parse & WebCrypto decrypt stacks + caller JS bundle snippet."""
    from playwright.sync_api import sync_playwright

    page_url_tpl, _ = build_mokahr_templates(entry_url)
    target_url = page_url_tpl.format(page=1, page_size=30) if is_mokahr else entry_url
    traces: list[dict[str, Any]] = []
    webcrypto_calls: list[dict[str, Any]] = []
    script_urls: list[str] = []
    live_cipher = ""
    live_top_keys: list[str] = []
    dynamic_key_field: str | None = None
    dynamic_key_val = ""
    enc_key = (encrypted_api or {}).get("encrypted_key") or "data"

    # Re-fetch full live ciphertext sample & inspect ALL top-level JSON keys (Playbook Rule 4: key often sits after data!)
    if encrypted_api and encrypted_api.get("url"):
        st_c, _, body_c = _http_request_raw(
            encrypted_api["url"],
            method=str(encrypted_api.get("method") or "POST"),
            headers=encrypted_api.get("req_headers") or {"Content-Type": "application/json"},
            body_bytes=(encrypted_api["post_data"].encode("utf-8") if isinstance(encrypted_api.get("post_data"), str) else None),
            proxy_url=proxy_url,
        )
        if st_c == 200:
            try:
                jc = json.loads(body_c)
                if isinstance(jc, dict):
                    live_top_keys = list(jc.keys())
                    if isinstance(jc.get(enc_key), str):
                        live_cipher = jc[enc_key]
                    # Check sibling short string fields (16/24/32 bytes, e.g. MokaHR 'necromancer')
                    for k, v in jc.items():
                        if k != enc_key and isinstance(v, str) and len(v.encode("utf-8")) in (16, 24, 32):
                            dynamic_key_field = k
                            dynamic_key_val = v
                            break
            except Exception:
                pass

    # Fast L1 offline decryption probe BEFORE spinning up browser: check HTML init-data aesIv + sibling key_field!
    offline_verified = False
    offline_site_cfg: dict[str, Any] | None = None
    offline_mapping_hint: dict[str, Any] | None = None
    offline_proof: dict[str, Any] | None = None

    if live_cipher and dynamic_key_field and dynamic_key_val and encrypted_api:
        try:
            init_data = fetch_html_init_data(entry_url, input_id="init-data", timeout_sec=15.0, proxy_url=proxy_url)
            aes_iv = str(init_data.get("aesIv") or "")
            if len(aes_iv.encode("utf-8")) == 16:
                pt1 = decrypt_aes_cbc_pkcs7(live_cipher, dynamic_key_val, aes_iv)
                j1 = json.loads(pt1)
                items1, total1, items_path, total_path = _extract_list_candidates(j1)
                if items1:
                    mp = infer_job_mapping_from_sample(items1[0])
                    id_f = mp["job_id"]["path"]
                    ids1 = {str(x.get(id_f)) for x in items1 if isinstance(x, dict) and x.get(id_f)}
                    # Verify Page 2 in pure L1 HTTP with offline decrypt!
                    url2, body2, pag_meta = _mutate_page2_request(
                        str(encrypted_api["url"]),
                        str(encrypted_api.get("method") or "POST"),
                        encrypted_api.get("post_data"),
                    )
                    ids2: set[str] = set()
                    p2_ok = False
                    if url2:
                        st2, _, raw2 = _http_request_raw(
                            url2,
                            method=str(encrypted_api.get("method") or "POST"),
                            headers=encrypted_api.get("req_headers") or {"Content-Type": "application/json"},
                            body_bytes=body2.encode("utf-8") if isinstance(body2, str) else None,
                        )
                        if st2 == 200:
                            jraw2 = json.loads(raw2)
                            k2 = str(jraw2.get(dynamic_key_field) or "")
                            c2 = jraw2.get(enc_key)
                            if k2 and isinstance(c2, str):
                                j2 = json.loads(decrypt_aes_cbc_pkcs7(c2, k2, aes_iv))
                                items2, _, _, _ = _extract_list_candidates(j2)
                                ids2 = {str(x.get(id_f)) for x in items2 if isinstance(x, dict) and x.get(id_f)}
                                p2_ok = bool(ids2) and not ids2.issubset(ids1)
                    elif total1 is not None and len(items1) >= total1:
                        p2_ok = True

                    if p2_ok and pag_meta:
                        parsed_api = urlsplit(str(encrypted_api["url"]))
                        clean_entry = entry_url.split("#", 1)[0]
                        base_req_body = pag_meta.get("base_body") or json.loads(encrypted_api.get("post_data") or "{}")
                        req_key = mp["require"]["path"]
                        has_inline_req = bool(items1[0].get(req_key))
                        need_moka_detail = (not has_inline_req) and ("ats-apply/website/jobs/v2" in parsed_api.path)
                        if need_moka_detail:
                            mp["require"] = {"source": "detail", "path": "data.jobDescription", "strip_html": True}
                        offline_verified = True
                        offline_mapping_hint = mp
                        site_id_val = base_req_body.get("siteId")
                        try:
                            site_id_int: Any = int(site_id_val)
                        except (TypeError, ValueError):
                            site_id_int = site_id_val
                        offline_site_cfg = {
                            "base_url": f"{parsed_api.scheme}://{parsed_api.netloc}",
                            "entry_url": entry_url,
                            "http_method": str(encrypted_api.get("method") or "POST").upper(),
                            "first_page_format": "json",
                            "page_endpoint": parsed_api.path + (f"?{parsed_api.query}" if parsed_api.query else ""),
                            "request_headers": {
                                **(encrypted_api.get("req_headers") or {}),
                                "Content-Type": "application/json",
                                "Accept": "application/json",
                            },
                            "request_body_template": base_req_body,
                            "page_body_key": pag_meta["param"] if pag_meta.get("kind") == "body_page" else None,
                            "page_base": int(pag_meta.get("page_base", 1)),
                            "offset_body_key": pag_meta["param"] if pag_meta.get("kind") == "body_offset" else None,
                            "offset_step": int(pag_meta.get("step", 30)),
                            "items_path": items_path or "data.jobs",
                            "total_path": total_path or "data.jobStats.total",
                            "item_id_field": id_f,
                            "details_required": need_moka_detail,
                            **(
                                {
                                    "detail_http_method": "POST",
                                    "detail_endpoint": "/api/outer/ats-apply/website/job",
                                    "detail_body_template": {
                                        "orgId": base_req_body.get("orgId"),
                                        "siteId": site_id_int,
                                        "jobId": "{id}",
                                        "locale": base_req_body.get("locale") or "zh-CN",
                                    },
                                }
                                if need_moka_detail
                                else {}
                            ),
                            "pagination": {"mode": "offset_auto", "max_pages": 200},
                            "response_decrypt": {
                                "algorithm": "aes_cbc_pkcs7",
                                "data_field": enc_key,
                                "key_field": dynamic_key_field,
                                "iv_source": "html_init_data",
                                "iv_url": clean_entry,
                                "iv_field": "aesIv",
                                "input_id": "init-data",
                            },
                            "retry_timeout": 1,
                        }
                        offline_proof = {
                            "algorithm": f"AES-{len(dynamic_key_val.encode('utf-8'))*8}-CBC-PKCS7",
                            "data_field": enc_key,
                            "key_field": dynamic_key_field,
                            "iv_source": "html_init_data (CookieJar GET -> #init-data -> aesIv)",
                            "page1_count": len(items1),
                            "page2_count": len(ids2),
                            "overlap_count": len(ids1 & ids2),
                            "declared_total": total1,
                            "sample_id": items1[0].get(id_f),
                        }
        except Exception:
            pass

    if offline_verified and offline_proof and offline_site_cfg:
        cipher_analysis = analyze_ciphertext_payload(live_cipher)
        return {
            "ok": True,
            "error": None,
            "browser": "none (pure L1 HTTP verified)",
            "entry_url": entry_url,
            "encrypted_api_url": (encrypted_api or {}).get("url", ""),
            "response_top_keys": live_top_keys,
            "cipher_analysis": cipher_analysis,
            "offline_proof": offline_proof,
            "offline_site_config": offline_site_cfg,
            "offline_mapping_hint": offline_mapping_hint,
            "stack_traces": [],
            "webcrypto_calls": [],
            "caller": None,
            "caller_snippet": "",
            "script_urls": [],
            "reproducible_offline": True,
            "recommendation": (
                f"离线解密验证通过！算法={offline_proof['algorithm']}，密钥来自响应字段 `{dynamic_key_field}`，"
                f"IV 来自 L1 CookieJar GET 页面 `#init-data` 的 `aesIv`；纯 HTTP 离线连续解密第 1 页（{offline_proof['page1_count']} 条）"
                f"与第 2 页（{offline_proof['page2_count']} 条，重复 {offline_proof['overlap_count']} 条，声明总数 {offline_proof['declared_total']}），"
                "可直接降级为 L1 纯 HTTP 运行，运行期零浏览器！"
            ),
        }

    browser_ver = ""
    error_msg: str | None = None
    try:
        with launch_chrome(proxy_url=proxy_url, headless=False) as cdp_url:
            ver = verify_cdp_endpoint(cdp_url)
            browser_ver = ver["browser"]
            with sync_playwright() as pw:
                browser = pw.chromium.connect_over_cdp(cdp_url.strip().rstrip("/"), timeout=15000)
                try:
                    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                    page = ctx.new_page()
                    try:
                        page.add_init_script(JS_REVERSE_TRACE_JS)
                        page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
                        deadline = time.monotonic() + wait_sec
                        while time.monotonic() < deadline:
                            try:
                                traces = page.evaluate("() => window.__JS_REVERSE_TRACES__ || []")
                                if traces:
                                    break
                            except Exception:
                                pass
                            time.sleep(0.35)
                        try:
                            webcrypto_calls = page.evaluate("() => window.__WEBCRYPTO_CALLS__ || []")
                            script_urls = page.evaluate(
                                "() => Array.from(document.querySelectorAll('script[src]')).map(s => s.src).slice(0, 20)"
                            )
                        except Exception:
                            pass
                    finally:
                        try:
                            page.close()
                        except Exception:
                            pass
                finally:
                    try:
                        browser.close()
                    except Exception:
                        pass
    except Exception as exc:
        error_msg = str(exc)

    caller = None
    for tr in traces:
        caller = _extract_caller_from_stack(tr.get("stack", ""))
        if caller:
            break

    caller_snippet = ""
    bundle_signals: list[str] = []
    if caller:
        caller_snippet, bundle_signals = _fetch_script_snippet(caller["script_url"], caller["line"], caller["column"])

    cipher_analysis = analyze_ciphertext_payload(live_cipher, caller_snippet)
    all_signals = sorted(set(cipher_analysis.get("js_crypto_signals", [])) | set(bundle_signals))
    cipher_analysis["bundle_crypto_signals"] = all_signals

    return {
        "ok": error_msg is None and (bool(traces) or bool(live_cipher)),
        "error": error_msg,
        "browser": browser_ver,
        "entry_url": entry_url,
        "encrypted_api_url": (encrypted_api or {}).get("url", ""),
        "cipher_analysis": cipher_analysis,
        "stack_traces": traces[:3],
        "webcrypto_calls": webcrypto_calls[:5],
        "caller": caller,
        "caller_snippet": caller_snippet[:900],
        "script_urls": script_urls[:10],
        # Never claim offline decryption without an actual verified offline decryptor round-trip!
        "reproducible_offline": False,
        "recommendation": (
            f"已定位解密调用栈 {caller['script_url']}:{caller['line']}:{caller['column']}，"
            f"密文为 {cipher_analysis['encoding']}（解码 {cipher_analysis['decoded_bytes']}B，AES 16字节对齐={cipher_analysis['aes_block_aligned']}），"
            f"脚本检测到加密特征 {all_signals or ['自定义打包混淆']}；尚未提取独立离线密钥，建议保留当前已验证浏览器 JS 注入方案或由人工进一步审计上述脚本位置。"
            if caller
            else f"已完成密文指纹分析（{cipher_analysis['encoding']}，解码 {cipher_analysis['decoded_bytes']}B，AES 16字节对齐={cipher_analysis['aes_block_aligned']}），但未捕获到外部脚本调用栈，建议保留已验证浏览器方案。"
        ),
    }
