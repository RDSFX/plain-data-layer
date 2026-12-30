"""
0-collect/panews_news/collect.py

Collects newsflashes from PANews public P1 REST JSON API
(`https://universal-api.panewslab.com/articles?type=NEWS&isShowInList=true`)
and incrementally enriches each item via `/articles/{id}` to obtain
`originalLink`, semantic `tags`, `aiSummaries`, and full `content`.

Features:
- Pure static HTTP P1 JSON API (`take=100` & `skip` pagination, zero browser/cookies)
- Incremental detail cache (uses PostgreSQL `detail_cache` when available,
  gracefully falls back to `.data/0-raw/panews_news/_detail_cache.json`)
- Configurable history & detail budget via `spec.yaml` or CLI flags
  (`--max-pages`, `--lookback-days`, `--detail-budget`, `--no-detail`, `--no-merge`)
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parents[2]
SPEC_PATH = Path(__file__).resolve().parent / "spec.yaml"
RAW_DIR = BASE_DIR / ".data" / "0-raw" / "panews_news"

sys.path.insert(0, str(BASE_DIR / "0-collect" / "_common"))
sys.path.insert(0, str(BASE_DIR / "0-dispatch"))
from dispatch_runtime import RequestTask, collect_plan, subplan  # noqa: E402
from news_plan import NewsPlan, check_news_access, news_parser, news_rejected, run_cli  # noqa: E402
from detail_cache import DetailCache, current_detail, detail_coverage, detail_result, resolve_detail_budget  # noqa: E402
from raw_io import DispatchStopped, compute_content_hash, parse_utc_to_cn  # noqa: E402
from dataflow.values import matches_detail_ids  # noqa: E402


def _detail_version(item: dict[str, Any]) -> str:
    # Without a timestamp, an empty key cannot distinguish different list versions.
    stamp = item.get("updatedAt") or item.get("publishedAt")
    if stamp:
        return str(stamp)
    return compute_content_hash({k: v for k, v in item.items() if k != "_detail"})


def _slim_detail(det: dict[str, Any]) -> dict[str, Any]:
    """Keep the useful extra fields returned by `/articles/{id}`."""
    raw_tags = det.get("tags") or []
    tag_names: list[str] = []
    for t in raw_tags:
        if isinstance(t, dict):
            name = str(((t.get("tag") or {}).get("name")) or t.get("name") or "").strip()
            if name and name not in tag_names:
                tag_names.append(name)
    ai_sums = det.get("aiSummaries") or []
    ai_text = ""
    if ai_sums and isinstance(ai_sums[0], dict):
        ai_text = str(ai_sums[0].get("text") or "").strip()
    return {
        "originalLink": str(det.get("originalLink") or "").strip(),
        "tag_names": tag_names,
        "ai_summary": ai_text,
        "content": str(det.get("content") or "").strip(),
    }


@subplan
def _fetch_one_detail(
    detail_tpl: str,
    item_id: str,
    headers: dict[str, str],
    timeout: int,
    delay_sec: float = 0.0,
) -> tuple[str, dict[str, Any] | None, str | None]:
    url = detail_tpl.format(id=item_id)
    last_err: str | None = None
    for attempt in range(3):
        try:
            resp = yield RequestTask('GET', url, kind="detail", headers=headers, timeout=timeout)
            resp.raise_for_status()
            data = resp.json()
            check_news_access(data)
            if delay_sec > 0:
                time.sleep(delay_sec)
            if isinstance(data, dict):
                if news_rejected(data) or not matches_detail_ids({"id": item_id}, data, ("id",)):
                    return item_id, None, f"detail {item_id}: invalid response"
                return item_id, _slim_detail(data), None
            last_err = f"detail {item_id}: unexpected response type"
        except DispatchStopped:
            raise
        except Exception as exc:
            last_err = f"detail {item_id}: {exc}"
            if attempt < 2:
                time.sleep(0.8 * (attempt + 1))
    return item_id, None, last_err


def _cached_detail(hit, version, item):
    detail = current_detail(hit, version, item, ("id",))
    if detail and not news_rejected(detail):
        return detail


def _published(item):
    return item.get("publishedAt") or item.get("createdAt") or ""


def _enrich(plan, ordered_envs, detail_budget, detail_enabled):
    spec = plan.spec
    source_id = plan.source_id
    archive = plan.archive
    detail_tpl = spec.get("detail_url_template", f"{plan.url}/{{id}}")
    det_cfg = spec.get("detail_enrichment") or {}
    det_on = bool(det_cfg.get("enabled", True) if detail_enabled is None else detail_enabled)
    det_budget = int(det_cfg.get("budget_per_run", 100) if detail_budget is None else detail_budget)
    det_delay_sec = max(0.0, float(det_cfg.get("delay_ms", 400)) / 1000.0)

    # Incremental detail enrichment (newest items prioritized; PG with local_json fallback)
    detail_cache = DetailCache(source_id)
    cached_map = detail_cache.load_all()
    to_fetch: list[tuple[str, str]] = []
    for env in ordered_envs:
        pl = env.get("payload") or {}
        iid = str(pl.get("id") or "").strip()
        vkey = _detail_version(pl)
        if not iid or _cached_detail(cached_map.get(iid), vkey, pl) is not None:
            continue

        # Older archives could contain v1 detail on a v2 list. The list timestamp
        # alone is not evidence, even for an item outside the fresh page window.
        prev = archive.get(iid) or {}
        if prev.get("source") == source_id and prev.get("id") == f"{source_id}:{iid}":
            version = (prev.get("meta") or {}).get("detail_version")
            archived = (prev.get("payload") or {}).get("_detail")
            if _cached_detail((version, archived), vkey, pl) is not None:
                cached_map[iid] = (vkey, archived)
                continue
        to_fetch.append((iid, vkey))

    fetched_rows: list[tuple[str, str, dict[str, Any], str]] = []
    limit = resolve_detail_budget(det_budget, det_on, zero_unlimited=False)
    if limit and to_fetch:
        detail_cache.prioritize_sample(to_fetch, lambda row: row[0])
        try:
            for iid, vkey in to_fetch[:limit]:
                returned, det, err = _fetch_one_detail(detail_tpl, iid, plan.headers, plan.timeout, det_delay_sec)
                result = detail_result(det) if returned == iid else "identity_mismatch"
                if result == "success":
                    cached_map[iid] = (vkey, det)
                    fetched_rows.append((iid, vkey, det, plan.collected_at))
                else:
                    plan.errors.append(err or f"detail {iid}: {result}")
        finally:
            detail_cache.upsert_many(fetched_rows)

    # Revalidate after the bounded refresh. Never publish a stale body as current.
    total_covered = 0
    for env in ordered_envs:
        pl = env.get("payload") or {}
        iid = str(pl.get("id") or "").strip()
        vkey = _detail_version(pl)
        detail = _cached_detail(cached_map.get(iid), vkey, pl)
        meta = env.setdefault("meta", {})
        if detail is not None:
            pl["_detail"] = detail
            meta["detail_version"] = vkey
            total_covered += 1
        else:
            meta.pop("detail_version", None)
            if "_detail" not in pl:
                continue
            del pl["_detail"]
        env["content_hash"] = compute_content_hash(pl)

    return {
        "backend": detail_cache.backend,
        "enabled": det_on,
        "budget_per_run": det_budget,
        "fetched_this_run": len(fetched_rows),
        **detail_coverage(len(ordered_envs), total_covered),
    }


@collect_plan(SPEC_PATH)
def collect(
    run_id: str | None = None,
    max_pages: int | None = None,
    page_size: int | None = None,
    lookback_days: int | None = None,
    tag_id: str | None = None,
    incremental_merge: bool | None = None,
    detail_budget: int | None = None,
    detail_enabled: bool | None = None,
) -> dict[str, Any]:
    plan = NewsPlan(
        SPEC_PATH, RAW_DIR, run_id, max_pages, lookback_days, incremental_merge,
        date_of=lambda item: parse_utc_to_cn(_published(item))[0],
    )
    size = int(plan.spec.get("page_size", 100) if page_size is None else page_size)

    def query(page):
        return {"type": "NEWS", "isShowInList": "true", "take": size, "skip": (page - 1) * size}

    yield from plan.json_pages(
        size, query=query, filters={"tagId": tag_id} if tag_id else {}, allow_array=True,
    )
    ordered = plan.ordered(lambda item: (str(_published(item)), str(item.get("id") or "")))
    stats = _enrich(plan, ordered, detail_budget, detail_enabled)
    return (yield from plan.finish(
        ordered, page_size=size, tag_id_filter=tag_id, api_reported_count=None, detail_enrichment=stats,
    ))


def main() -> None:
    parser = news_parser("Collect PANews newsflashes + incremental detail enrichment",
                         page_size="Override take size (default 100)")
    parser.add_argument("--tag-id", default=None, help="Optional PANews tab/tag ID filter")
    parser.add_argument("--detail-budget", type=int, default=None, help="Max detail fetches this run (0 = disabled)")
    parser.add_argument("--no-detail", dest="detail_enabled", action="store_false", default=None,
                        help="Disable detail enrichment for this run")
    run_cli(parser, collect)


if __name__ == "__main__":
    main()
