"""Pure-stdlib offline cleaner: mapping, normalization, 4-way missing classification, keyword matching."""

from __future__ import annotations

from html import unescape
import re
from pathlib import Path
from typing import Any

from .utils import extract_item_id, read_dotted_path, read_json, read_jsonl, write_jsonl


def _strip_html_text(text: str) -> str:
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", text)
    s = re.sub(r"<[^>]+>", "", s)
    s = unescape(s)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in s.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


_BRACKET_TITLE_RE = re.compile(r"^【([^】]{2,80})】")
_FIRST_SENTENCE_RE = re.compile(r"^(.{4,38}?[。！？!?；;])")


def _derive_title_from_text(text: str, max_len: int = 40) -> str:
    """Derive a concise headline from flash/bulletin body text (pure stdlib)."""
    s = _strip_html_text(str(text or "")) if "<" in str(text or "") else str(text or "").strip()
    if not s:
        return ""
    m = _BRACKET_TITLE_RE.match(s)
    if m:
        return m.group(1).strip()
    m2 = _FIRST_SENTENCE_RE.match(s)
    if m2:
        return m2.group(1).strip()
    return s[:max_len].strip()


def _is_missing_value(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        return False
    if isinstance(val, str):
        return val.strip() == ""
    if isinstance(val, list):
        return len(val) == 0
    return False


def _normalize_value(val: Any, field_type: str, *, strip_html: bool = False) -> tuple[bool, Any, str | None]:
    """Normalize a non-missing value to the target type. Returns (ok, normalized, err)."""
    if field_type == "string":
        if isinstance(val, (dict, list)):
            return False, None, f"Cannot normalize {type(val).__name__} to string"
        text = str(val).strip()
        if strip_html or ("<" in text and ">" in text and re.search(r"<(?:/?(?:p|div|br|li|ul|ol|span|strong|b|h[1-6])\b)", text, re.I)):
            text = _strip_html_text(text)
        return True, text, None
    if field_type == "string[]":
        if isinstance(val, list):
            items: list[str] = []
            for x in val:
                if x is None:
                    continue
                if isinstance(x, dict):
                    part = str(
                        x.get("cityName")
                        or x.get("city")
                        or x.get("name")
                        or x.get("label")
                        or x.get("provinceName")
                        or x.get("province")
                        or x.get("country")
                        or x.get("address")
                        or ""
                    ).strip()
                else:
                    part = str(x).strip()
                if part and part not in items:
                    items.append(part)
            return True, items, None
        if isinstance(val, str):
            parts = [p.strip() for p in re.split(r"[,，;/、]+", val) if p.strip()]
            return True, parts, None
        return False, None, f"Cannot normalize {type(val).__name__} to string[]"
    if field_type == "int":
        if isinstance(val, bool):
            return False, None, "Boolean cannot be coerced to int"
        try:
            return True, int(val), None
        except (TypeError, ValueError) as exc:
            return False, None, str(exc)
    if field_type == "float":
        if isinstance(val, bool):
            return False, None, "Boolean cannot be coerced to float"
        try:
            return True, float(val), None
        except (TypeError, ValueError) as exc:
            return False, None, str(exc)
    if field_type == "bool":
        if isinstance(val, bool):
            return True, val, None
        return False, None, f"Cannot normalize {val!r} to bool"
    return True, val, None


def _match_keywords(record: dict[str, Any], kw_cfg: dict[str, Any]) -> tuple[list[str], list[dict[str, Any]]]:
    terms = kw_cfg.get("terms") or []
    if not terms:
        return [], []
    fields = kw_cfg.get("fields") or list(record.keys())
    rule_version = kw_cfg.get("rule_version", "kw-v1")
    hit_terms: list[str] = []
    hits: list[dict[str, Any]] = []
    biz_id = record.get("job_id") or record.get("news_id") or record.get("record_id")

    for term_spec in terms:
        if isinstance(term_spec, str):
            kw = term_spec
            pattern = re.escape(kw)
            is_regex = False
        else:
            kw = term_spec["keyword"]
            pattern = term_spec.get("pattern", re.escape(kw))
            is_regex = bool(term_spec.get("regex", False))

        for field in fields:
            val = record.get(field)
            if not isinstance(val, str) or not val:
                continue
            m = re.search(pattern, val, flags=0 if is_regex else re.IGNORECASE)
            if m:
                if kw not in hit_terms:
                    hit_terms.append(kw)
                hits.append(
                    {
                        "id": biz_id,
                        "keyword": kw,
                        "field": field,
                        "fragment": val.strip(),
                        "rule_version": rule_version,
                    }
                )
    return hit_terms, hits


def run_clean(
    package_dir: Path,
    target: dict[str, Any],
    batch_dir: Path,
    raw_source_dir: Path | None = None,
    clean_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Offline clean raw records in batch_dir (or raw_source_dir) into batch_dir/clean.jsonl."""
    src_dir = raw_source_dir or batch_dir
    raw_records = read_jsonl(src_dir / "records.jsonl")
    tasks = read_jsonl(src_dir / "tasks.jsonl")
    task_map = {t["task_id"]: t for t in tasks}

    mapping_path = package_dir / "rules" / "mapping.json"
    mapping_cfg = read_json(mapping_path) if mapping_path.exists() else {}
    kw_path = package_dir / "rules" / "keywords.json"
    kw_cfg = read_json(kw_path) if kw_path.exists() else {}

    # Allow clean_overrides for controlled fault-injection tests (A07, A18a, A18b, A20)
    overrides = clean_overrides or {}
    if "field_map" in overrides:
        mapping_cfg = dict(mapping_cfg)
        mapping_cfg["fields"] = dict(mapping_cfg.get("fields", {}))
        mapping_cfg["fields"].update(overrides["field_map"])
    per_id_field_overrides: dict[str, dict[str, dict[str, Any]]] = overrides.get("per_id_field_overrides", {})
    drop_ids = set(overrides.get("drop_ids", []))
    rename_ids: dict[str, str] = dict(overrides.get("rename_ids", {}))

    rule_version = mapping_cfg.get("rule_version", "map-v1")
    field_rules: dict[str, dict[str, Any]] = mapping_cfg.get("fields", {})
    source_id = target["source_id"]
    target_fields: dict[str, str] = target.get("fields", {})
    key_fields: list[str] = target.get("key", ["source_id", "id"])
    non_source_key = [k for k in key_fields if k != "source_id"]
    primary_id_field = non_source_key[0] if non_source_key else "id"

    # Group raw records by record_id while preserving first-seen order
    grouped: dict[str, dict[str, Any]] = {}
    group_order: list[str] = []
    missing_key_anomalies: list[dict[str, Any]] = []

    for rec in raw_records:
        rec_id = rec.get("record_id")
        if not rec_id:
            missing_key_anomalies.append(
                {
                    "reason": "missing_key",
                    "location": rec.get("location"),
                    "task_id": rec.get("task_id"),
                    "payload": rec.get("payload"),
                }
            )
            continue
        if rec_id not in grouped:
            grouped[rec_id] = {
                "record_id": rec_id,
                "business_id": rec.get("business_id"),
                "list_rows": [],
                "detail_rows": [],
                "raw_refs": [],
            }
            group_order.append(rec_id)
        g = grouped[rec_id]
        if rec.get("kind") == "detail":
            g["detail_rows"].append(rec)
        else:
            g["list_rows"].append(rec)
        loc = rec.get("location")
        if loc and loc not in g["raw_refs"]:
            g["raw_refs"].append(loc)

    clean_rows: list[dict[str, Any]] = []
    all_keyword_hits: list[dict[str, Any]] = []
    anomalies_summary: list[dict[str, Any]] = list(missing_key_anomalies)

    for rec_id in group_order:
        g = grouped[rec_id]
        biz_id = g["business_id"]

        # Controlled fault injection for A18a (clean drops a record)
        if biz_id in drop_ids or rec_id in drop_ids:
            continue

        out_biz_id = rename_ids.get(biz_id, biz_id)
        out_rec_id = f"{source_id}:{out_biz_id}" if out_biz_id != biz_id else rec_id

        list_payload = g["list_rows"][0]["payload"] if g["list_rows"] else {}
        detail_payload = g["detail_rows"][0]["payload"] if g["detail_rows"] else None
        list_loc = g["list_rows"][0]["location"] if g["list_rows"] else None
        detail_loc = g["detail_rows"][0]["location"] if g["detail_rows"] else None

        # Check whether a detail task exists and failed
        detail_task_failed = False
        if detail_payload is None and biz_id:
            for t in tasks:
                if t.get("task_type") == "detail" and str(t.get("input", {}).get("id")) == str(biz_id):
                    if t.get("status") != "completed":
                        detail_task_failed = True
                    break

        record_out: dict[str, Any] = {
            "record_id": out_rec_id,
            "source_id": source_id,
        }
        field_sources: dict[str, Any] = {}
        record_anomalies: list[dict[str, Any]] = []

        for field_name, field_type in target_fields.items():
            # Apply per-id override if present (A07 test case)
            rule = dict(field_rules.get(field_name, {}))
            if biz_id in per_id_field_overrides and field_name in per_id_field_overrides[biz_id]:
                rule.update(per_id_field_overrides[biz_id][field_name])

            if field_name == primary_id_field and out_biz_id != biz_id:
                record_out[field_name] = out_biz_id
                field_sources[field_name] = {"source": "list", "path": rule.get("path", "id"), "raw_ref": list_loc}
                continue

            preferred_source = rule.get("source", "list")
            path = rule.get("path", field_name)
            fallback_source = rule.get("fallback_source")
            fallback_path = rule.get("fallback_path")

            chosen_payload = detail_payload if preferred_source == "detail" else list_payload
            chosen_loc = detail_loc if preferred_source == "detail" else list_loc
            found = False
            raw_val = None

            if chosen_payload is not None:
                if isinstance(rule.get("paths"), list) or (isinstance(path, str) and "+" in path):
                    comp_val = extract_item_id(chosen_payload, rule.get("paths") or path)
                    if comp_val is not None:
                        found, raw_val = True, comp_val
                else:
                    found, raw_val = read_dotted_path(chosen_payload, path)
            elif preferred_source == "detail" and detail_task_failed:
                record_out[field_name] = None
                anom = {
                    "record_id": out_rec_id,
                    "business_id": out_biz_id,
                    "field": field_name,
                    "reason": "detail_missing",
                    "configured_path": path,
                    "raw_ref": list_loc,
                }
                record_anomalies.append(anom)
                anomalies_summary.append(anom)
                continue

            if not found and fallback_source:
                fb_payload = detail_payload if fallback_source == "detail" else list_payload
                fb_loc = detail_loc if fallback_source == "detail" else list_loc
                if fb_payload is not None:
                    found, raw_val = read_dotted_path(fb_payload, fallback_path or path)
                    if found:
                        chosen_payload = fb_payload
                        chosen_loc = fb_loc

            # Generalized fallback chain (e.g. data.title -> data.vip_title -> data.name)
            fb_paths = rule.get("fallback_paths")
            if (not found or _is_missing_value(raw_val)) and isinstance(fb_paths, list) and chosen_payload is not None:
                for fp in fb_paths:
                    fp_s = str(fp or "").strip()
                    if not fp_s:
                        continue
                    f_ok, f_val = read_dotted_path(chosen_payload, fp_s)
                    if f_ok and not _is_missing_value(f_val):
                        found, raw_val, path = True, f_val, fp_s
                        break

            # Optional title derivation from body content (e.g. leading 【...】 or first sentence <= 40 chars)
            derive_src = rule.get("derive_title_from")
            if (not found or _is_missing_value(raw_val)) and derive_src and chosen_payload is not None:
                d_paths = derive_src if isinstance(derive_src, list) else [derive_src]
                for dp in d_paths:
                    dp_s = str(dp or "").strip()
                    if not dp_s:
                        continue
                    d_ok, d_val = read_dotted_path(chosen_payload, dp_s)
                    if d_ok and not _is_missing_value(d_val):
                        derived = _derive_title_from_text(str(d_val), max_len=int(rule.get("max_len") or 40))
                        if derived:
                            found, raw_val, path = True, derived, f"{dp_s} (derived)"
                            break

            if not found:
                # Path did not match in raw payload!
                # Distinguish path_unmatched (other non-empty fields exist in that payload) vs unknown
                has_other_raw_evidence = bool(
                    isinstance(chosen_payload, dict)
                    and any(
                        k != "id" and not _is_missing_value(v)
                        for k, v in chosen_payload.items()
                    )
                )
                reason = "path_unmatched" if has_other_raw_evidence else "source_empty"
                record_out[field_name] = None
                anom = {
                    "record_id": out_rec_id,
                    "business_id": out_biz_id,
                    "field": field_name,
                    "reason": reason,
                    "configured_path": path,
                    "raw_ref": chosen_loc,
                    "available_keys": list(chosen_payload.keys()) if isinstance(chosen_payload, dict) else [],
                }
                record_anomalies.append(anom)
                anomalies_summary.append(anom)
                continue

            if _is_missing_value(raw_val):
                record_out[field_name] = None
                anom = {
                    "record_id": out_rec_id,
                    "business_id": out_biz_id,
                    "field": field_name,
                    "reason": "source_empty",
                    "configured_path": path,
                    "raw_value": raw_val,
                    "raw_ref": chosen_loc,
                }
                record_anomalies.append(anom)
                anomalies_summary.append(anom)
                continue

            ok_norm, norm_val, norm_err = _normalize_value(raw_val, field_type, strip_html=bool(rule.get("strip_html", False)))
            if not ok_norm:
                record_out[field_name] = None
                anom = {
                    "record_id": out_rec_id,
                    "business_id": out_biz_id,
                    "field": field_name,
                    "reason": "transform_failed",
                    "configured_path": path,
                    "raw_value": raw_val,
                    "error": norm_err,
                    "raw_ref": chosen_loc,
                }
                record_anomalies.append(anom)
                anomalies_summary.append(anom)
                continue

            record_out[field_name] = norm_val
            field_sources[field_name] = {
                "source": preferred_source,
                "path": path,
                "raw_value": raw_val,
                "raw_ref": chosen_loc,
            }

        keywords, kw_hits = _match_keywords(record_out, kw_cfg)
        if kw_cfg.get("terms"):
            record_out["keywords"] = keywords
            record_out["keyword_hits"] = kw_hits
            all_keyword_hits.extend(kw_hits)

        record_out["raw_refs"] = g["raw_refs"]
        record_out["field_sources"] = field_sources
        record_out["rule_version"] = rule_version
        record_out["anomalies"] = record_anomalies
        clean_rows.append(record_out)

    write_jsonl(batch_dir / "clean.jsonl", clean_rows)
    return {
        "clean_count": len(clean_rows),
        "keyword_hits": all_keyword_hits,
        "anomalies": anomalies_summary,
        "rule_version": rule_version,
    }
