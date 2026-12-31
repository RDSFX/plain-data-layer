"""Pure-stdlib JSON candidate scoring, job/generic mapping inference, and detail endpoint diffing."""

from __future__ import annotations

import copy
import json
import logging
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from .utils import extract_item_id

logger = logging.getLogger(__name__)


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
    if isinstance(payload, list):
        dict_items = [x for x in payload if isinstance(x, dict)]
        return (dict_items, len(dict_items), "items", "total") if dict_items else ([], None, None, None)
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


def _score_candidate_api(api: dict[str, Any]) -> tuple[int, int, int, int]:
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
    has_items = 1 if item_cnt >= 2 else 0
    primary = (is_paginated_total * 5) + (is_job * 4) + (has_job_schema * 2) - (is_meta * 8) + has_items
    size_score = min(item_cnt, 50) * 100 + int(api.get("body_length") or 0) // 500
    return (primary, 0 if api.get("is_encrypted") else 1, int(dec_total or 0), size_score)


def infer_job_mapping_from_sample(
    sample: dict[str, Any] | None,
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

    def _with_hints(_field_name: str, base: list[str]) -> list[str]:
        return base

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

    # Detect nested wrapper dicts (e.g. Jin10 `data.title` / `data.content`, Strapi `attributes.*`)
    wrap_keys = ("data", "attributes", "item", "article", "content")
    title_cands = ("title", "vip_title", "headline", "name", "n", "subject", "stockName", "secName", "label")
    body_cands = ("content", "text", "summary", "description", "body")

    def _val_non_empty(v: Any) -> bool:
        if v is None:
            return False
        if isinstance(v, str):
            return bool(v.strip())
        if isinstance(v, (list, dict)):
            return len(v) > 0
        return True

    title_path: str | None = None
    body_path: str | None = None

    top_title = next((k for k in title_cands if k in sample and not isinstance(sample[k], (dict, list))), None)
    top_body = next((k for k in body_cands if k in sample and not isinstance(sample[k], (dict, list))), None)
    if top_title:
        title_path = top_title
    if top_body:
        body_path = top_body

    nested_wrappers: list[tuple[str, dict[str, Any]]] = [
        (wk, sample[wk]) for wk in wrap_keys if isinstance(sample.get(wk), dict) and sample[wk]
    ]
    if not title_path:
        for wk, wv in nested_wrappers:
            nt = next((k for k in title_cands if k in wv and not isinstance(wv[k], (dict, list))), None)
            if nt:
                title_path = f"{wk}.{nt}"
                break
    if not body_path:
        for wk, wv in nested_wrappers:
            nb = next((k for k in body_cands if k in wv and not isinstance(wv[k], (dict, list))), None)
            if nb:
                body_path = f"{wk}.{nb}"
                break

    if title_path:
        t_rule: dict[str, Any] = {"source": "list", "path": title_path}
        any_title_empty = any(not _val_non_empty(_read_dotted(it, title_path)) for it in pool)
        if body_path and (any_title_empty or not _val_non_empty(_read_dotted(sample, title_path))):
            t_rule["derive_title_from"] = body_path
        mapping["title"] = t_rule
        target_fields["title"] = "string"
    elif body_path:
        mapping["title"] = {"source": "list", "path": body_path, "derive_title_from": body_path}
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

    # Also expand 1-level nested wrapper scalar fields (e.g. data.content -> content, data.source -> source)
    for wk, wv in nested_wrappers:
        for nk, nv in wv.items():
            if raw_added >= 16:
                break
            if isinstance(nv, (dict, list)) or nk in mapping or nk in ("item_id", "title"):
                continue
            if not _val_non_empty(nv) and not any(_val_non_empty(_read_dotted(it, f"{wk}.{nk}")) for it in pool):
                continue
            f_rule: dict[str, Any] = {"source": "list", "path": f"{wk}.{nk}"}
            if nk in ("content", "description", "summary", "text", "body"):
                f_rule["strip_html"] = True
            mapping[nk] = f_rule
            target_fields[nk] = _infer_scalar_type(nv)
            raw_added += 1

    return mapping, target_fields, chosen_spec


def infer_mapping_from_sample(
    sample: dict[str, Any] | None,
    items: list[dict[str, Any]] | None = None,
    *,
    domain: str = "general",
) -> dict[str, Any]:
    """Direct single-sample structural field inference (no cross-source persistence or sniffing)."""
    if not isinstance(sample, dict) or not sample:
        return {
            "mapping_hint": {},
            "inferred_fields": None,
            "id_field": "id",
        }
    if domain == "recruitment":
        mapping = infer_job_mapping_from_sample(sample)
        return {
            "mapping_hint": mapping,
            "inferred_fields": None,
            "id_field": mapping["job_id"]["path"],
        }
    mapping, target_fields, id_field = infer_generic_mapping_from_sample(sample, items)
    return {
        "mapping_hint": mapping,
        "inferred_fields": target_fields,
        "id_field": id_field,
    }

_DETAIL_REQUIRE_KEYS = (
    "jobRequire", "jobRequirement", "requirement", "Requirement", "Require",
    "qualification", "qualifications", "job_description", "jobDescription",
    "positionDescription", "jobDesc", "description", "Description",
    "responsibility", "Responsibility", "Duty", "jobDuty", "workContent", "content",
)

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
