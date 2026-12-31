"""Normalize natural language or structured goals into canonical target.json (Section 01, A03)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..runner.utils import read_json


GENERIC_SUBDOMAINS = {
    "www", "apply", "careers", "career", "jobs", "job", "hr", "talent",
    "app", "portal", "campus", "recruit", "recruitment", "zhaopin", "join",
}


def _slugify_source(url: str, domain: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "source").lower()
    if "jobs.example.org" in url:
        return "demo_jobs"
    if "news.example.org" in url:
        return "demo_news"
    labels = [p for p in host.split(".") if p and p not in ("com", "cn", "org", "net", "io", "co", "gov", "edu")]
    meaningful = [p for p in labels if p not in GENERIC_SUBDOMAINS]
    # Also check path for known ATS brand slug (e.g. mokahr.com/apply/shopee/...)
    if not meaningful or (meaningful[0] in ("mokahr", "zhiye", "feishu") and len(meaningful) == 1):
        path_parts = [re.sub(r"[^a-z0-9]+", "", seg.lower()) for seg in parsed.path.split("/") if seg]
        for seg in path_parts:
            if seg and seg not in GENERIC_SUBDOMAINS and not seg.isdigit() and len(seg) >= 2:
                meaningful = [seg]
                break
    prefix = re.sub(r"[^a-z0-9]+", "_", (meaningful[0] if meaningful else labels[0] if labels else "site")).strip("_")
    suffix_map = {"recruitment": "jobs", "news": "news", "market": "market"}
    suffix = suffix_map.get(domain, "data")
    return f"{prefix}_{suffix}"


def _detect_domain(url: str, text: str, structured: dict[str, Any] | None, explicit_domain: str | None) -> str:
    if explicit_domain:
        return explicit_domain
    combined = (url + " " + text + " " + str(structured or {})).lower()
    if any(
        k in combined
        for k in (
            "职位", "岗位", "招聘", "job_id", "jobs", "recruit", "任职要求",
            "社招", "校招", "实习", "career", "zhaopin", "mokahr", "zhiye", "feishu",
        )
    ):
        return "recruitment"
    if any(k in combined for k in ("快讯", "新闻", "news_id", "news", "频道", "资讯")):
        return "news"
    if any(
        k in combined
        for k in (
            "盘口", "异动", "行情", "股票", "股吧", "涨停", "跌停", "财经",
            "基金", "期货", "quote.", "eastmoney", "stock", "kline", "market",
        )
    ):
        return "market"
    return "general"


def normalize_target(
    *,
    url: str,
    goal_text: str = "",
    structured_sample: dict[str, Any] | None = None,
    domain: str | None = None,
    source_id: str | None = None,
    constraints: dict[str, Any] | None = None,
    domains_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Produce canonical target.json + clarification questions from natural language or structured input."""
    constraints = dict(constraints or {})
    dom = _detect_domain(url, goal_text, structured_sample, domain)
    sid = source_id or _slugify_source(url, dom)

    domain_tpl: dict[str, Any] = {}
    if domains_dir:
        df = Path(domains_dir) / f"{dom}.json"
        if df.exists():
            domain_tpl = read_json(df)

    clarifications: list[str] = []
    if dom == "recruitment":
        fields: dict[str, str] = {}
        max_missing: dict[str, float] = {}
        sample = structured_sample or {}
        combined = goal_text + " " + " ".join(sample.keys())

        fields["job_id"] = "string"
        max_missing["job_id"] = 0

        if any(k in combined for k in ("职位名", "岗位", "title", "name")):
            fields["title"] = "string"
            max_missing["title"] = 0
        if any(k in combined for k in ("地点", "城市", "cities", "city", "location")):
            fields["cities"] = "string[]"
            max_missing["cities"] = 0
        if any(k in combined for k in ("任职要求", "要求", "require", "requirement")):
            fields["require"] = "string"
            max_missing["require"] = float(constraints.get("max_missing_require", 0.05))

        # Default core fields if minimal goal
        if len(fields) == 1:
            fields.update({"title": "string", "cities": "string[]", "require": "string"})
            max_missing.update({"title": 0, "cities": 0, "require": float(constraints.get("max_missing_require", 0.05))})

        scope_filter = "在招"
        if "在招" not in goal_text and "全部" not in goal_text and not constraints.get("scope") and structured_sample and not goal_text.strip():
            clarifications.append("仅提供了单条样例记录，请确认采集范围（如全部在招职位或指定频道/页数）。")

        scope = constraints.get("scope") or {"mode": "snapshot", "filter": scope_filter}
        coverage = constraints.get("coverage") or {"basis": "declared_total", "max_gap": 0}
        target = {
            "source_id": sid,
            "target_version": int(constraints.get("target_version", 1)),
            "url": url.strip(),
            "domain": "recruitment",
            "grain": constraints.get("grain") or domain_tpl.get("default_grain", "每个在招职位一条"),
            "key": constraints.get("record_key") or ["source_id", "job_id"],
            "scope": scope,
            "fields": fields,
            "max_missing": max_missing,
            "coverage": coverage,
        }
        if constraints.get("sample_ref"):
            target["sample_ref"] = constraints["sample_ref"]
        if constraints.get("name"):
            target["name"] = str(constraints["name"]).strip()
    elif dom == "news":
        pages_match = re.search(r"(\d+)\s*页", goal_text)
        pages = int(constraints.get("pages") or (pages_match.group(1) if pages_match else 2))
        channel = constraints.get("channel") or "demo"
        target = {
            "source_id": sid,
            "target_version": int(constraints.get("target_version", 1)),
            "url": url.strip(),
            "domain": "news",
            "grain": constraints.get("grain") or domain_tpl.get("default_grain", "指定频道的每条快讯一行"),
            "key": constraints.get("record_key") or ["source_id", "news_id"],
            "scope": constraints.get("scope") or {"mode": "window", "channel": channel, "pages": pages},
            "fields": {"news_id": "string", "title": "string"},
            "max_missing": {"news_id": 0, "title": 0},
            "coverage": {"basis": "pages", "required": pages},
        }
        if constraints.get("retry_invalid_response") is not None:
            target["retry_invalid_response"] = int(constraints["retry_invalid_response"])
    elif dom == "market":
        pages_match = re.search(r"(\d+)\s*页", goal_text)
        pages = int(constraints.get("pages") or (pages_match.group(1) if pages_match else 5))
        target = {
            "source_id": sid,
            "target_version": int(constraints.get("target_version", 1)),
            "url": url.strip(),
            "domain": "market",
            "grain": constraints.get("grain") or domain_tpl.get("default_grain", "每条行情或异动事件一行"),
            "key": constraints.get("record_key") or ["source_id", "item_id"],
            "scope": constraints.get("scope") or {"mode": "window", "pages": pages},
            "fields": {"item_id": "string", "title": "string"},
            "max_missing": {"item_id": 0, "title": 0.05},
            "coverage": {"basis": "pages", "required": pages},
        }
        if constraints.get("name"):
            target["name"] = str(constraints["name"]).strip()
    else:
        target = {
            "source_id": sid,
            "target_version": int(constraints.get("target_version", 1)),
            "url": url.strip(),
            "domain": dom,
            "grain": constraints.get("grain") or domain_tpl.get("default_grain", "每条列表记录一行"),
            "key": constraints.get("record_key") or ["source_id", "item_id"],
            "scope": constraints.get("scope") or {"mode": "snapshot", "filter": "全部"},
            "fields": {"item_id": "string", "title": "string"},
            "max_missing": {"item_id": 0, "title": 0.05},
            "coverage": constraints.get("coverage") or {"basis": "declared_total", "min_ratio": 0.95},
        }
        if constraints.get("name"):
            target["name"] = str(constraints["name"]).strip()

    return {
        "target": target,
        "clarifications": clarifications,
        "raw_input": {
            "url": url,
            "goal_text": goal_text,
            "structured_sample": structured_sample,
            "constraints": constraints,
        },
    }
