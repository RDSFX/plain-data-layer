"""
0-collect/_common/detail_cache.py

Reusable PostgreSQL-backed incremental detail cache for 0-collect.
Shared across multi-stage list+detail sources (`meituan_jobs`, `pingan_jobs`,
`tencent_jobs`, `hsbc_jobs`, `citicbank_jobs`, `generic_http_collector`,
`mokahr_collector`, and any future source).

Keyed by `(source_id, item_id)` with `version_key` (e.g. `refreshTime`,
`updatedDate`, or `LastUpdateTime`):
- Single `load_all()` read per run, partitioning items into:
  - `uncached`: never cached (new coverage gain)
  - `stale`: cached, but `version_key` changed (pending until refreshed)
  - `fresh`: cached and `version_key` matches (instant cache hit, zero budget)
- Coverage-first default priority (`uncached` -> `stale`) so frequently refreshed
  top-ranked items never starve thousands of uncached items.
- Built-in consecutive hard-block (`403 / 429 / 503`) & connection-error circuit
  breaker that exits immediately (zero wasted sleep) while flushing all details
  fetched prior to tripping.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable, Sequence

import requests
from pg_store import get_conn, init_schema
from raw_io import DispatchStopped
from dataflow.values import matches_detail_ids

BASE_DIR = Path(__file__).resolve().parents[2]
HARD_BLOCK_STATUSES = frozenset({403, 429, 503})
DEFAULT_PRIORITY: tuple[str, ...] = ("uncached", "stale")
DEFAULT_BREAKER_THRESHOLD = 3


def _is_hard_block_exception(exc: Exception) -> tuple[bool, str]:
    if isinstance(exc, requests.HTTPError):
        resp = getattr(exc, "response", None)
        code = getattr(resp, "status_code", None)
        if code in HARD_BLOCK_STATUSES:
            return True, f"hard block HTTP {code}"
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return True, f"connection failure: {exc}"
    return False, str(exc)


def resolve_detail_budget(budget: int, enabled: bool, *, zero_unlimited: bool) -> int | None:
    """Translate source-specific CLI conventions to a slice limit (0 disabled, None unlimited)."""
    if not enabled:
        return 0
    return budget if budget > 0 else (None if zero_unlimited else 0)


def _present(value: Any) -> bool:
    if isinstance(value, dict):
        return any(map(_present, value.values()))
    if isinstance(value, list):
        return any(map(_present, value))
    return bool(value.strip()) if isinstance(value, str) else value is not None


def detail_result(detail: Any, item=None, identity_keys=()) -> str:
    """Apply the same validity rule to new responses, archived copies and legacy cache hits."""
    if detail is None:
        return "not_found"
    if not isinstance(detail, dict) or detail.get("error") or detail.get("success") is False:
        return "invalid"
    if identity_keys:
        if not matches_detail_ids(item, detail, identity_keys):
            return "identity_mismatch"
        # IDs and success flags alone do not supply detail content.
        detail = {k: v for k, v in detail.items() if k not in identity_keys and k not in ("success", "error")}
    return "success" if _present(detail) else "invalid"


def current_detail(
    hit: tuple[str, dict[str, Any]] | None, version: str, item=None, identity_keys=(),
) -> dict[str, Any] | None:
    """A deferred or failed refresh must never expose a previous version."""
    if hit is not None and hit[0] == version and detail_result(hit[1], item, identity_keys) == "success":
        return hit[1]
    return None


def detail_coverage(total: int, covered: int) -> dict[str, int]:
    """Only matching versions count as covered, including successful refreshes."""
    return {"total_covered": covered, "remaining_uncached": max(0, total - covered)}


class DetailCache:
    """
    PostgreSQL-first incremental detail cache with automatic local JSON fallback
    (`.data/0-raw/<source_id>/_detail_cache.json`) when PostgreSQL is offline.
    """

    def __init__(self, source_id: str, local_fallback: bool = True) -> None:
        self.source_id = source_id
        self.local_path = BASE_DIR / ".data" / "0-raw" / source_id / "_detail_cache.json"
        self.backend = "postgresql"
        try:
            init_schema()
        except Exception:
            if not local_fallback:
                raise
            self.backend = "local_json"

    def load_all(self) -> dict[str, tuple[str, dict[str, Any]]]:
        """Return `{item_id: (version_key, detail_dict)}` for this source."""
        if self.backend == "postgresql":
            try:
                out: dict[str, tuple[str, dict[str, Any]]] = {}
                with get_conn() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            SELECT item_id, version_key, detail_json
                            FROM detail_cache
                            WHERE source_id = %s
                            """,
                            (self.source_id,),
                        )
                        for item_id, version_key, detail_obj in cur.fetchall():
                            if isinstance(detail_obj, str):
                                detail_obj = json.loads(detail_obj)
                            out[str(item_id)] = (str(version_key or ""), detail_obj)
                return out
            except Exception:
                self.backend = "local_json"

        out = {}
        if self.local_path.exists():
            try:
                raw_obj = json.loads(self.local_path.read_text(encoding="utf-8"))
                for iid, entry in raw_obj.items():
                    if isinstance(entry, dict) and isinstance(entry.get("detail"), dict):
                        out[str(iid)] = (str(entry.get("v") or ""), entry["detail"])
            except Exception:
                pass
        return out

    def upsert_many(self, rows: list[tuple[str, str, dict[str, Any], str]]) -> int:
        """
        Upsert `(item_id, version_key, detail_dict, fetched_at_iso)` rows into PG
        (or local JSON cache if PG is offline).
        """
        if not rows:
            return 0
        if self.backend == "postgresql":
            try:
                params = [
                    (self.source_id, str(item_id), str(vkey or ""), json.dumps(obj, ensure_ascii=False), fetched_at)
                    for item_id, vkey, obj, fetched_at in rows
                ]
                with get_conn() as conn:
                    with conn.cursor() as cur:
                        cur.executemany(
                            """
                            INSERT INTO detail_cache (source_id, item_id, version_key, detail_json, fetched_at)
                            VALUES (%s, %s, %s, %s::jsonb, %s)
                            ON CONFLICT (source_id, item_id) DO UPDATE SET
                                version_key = EXCLUDED.version_key,
                                detail_json = EXCLUDED.detail_json,
                                fetched_at = EXCLUDED.fetched_at
                            """,
                            params,
                        )
                return len(params)
            except Exception:
                self.backend = "local_json"

        existing = self.load_all()
        for item_id, vkey, obj, _fetched_at in rows:
            existing[str(item_id)] = (str(vkey or ""), obj)
        self.local_path.parent.mkdir(parents=True, exist_ok=True)
        serializable = {iid: {"v": vk, "detail": det} for iid, (vk, det) in existing.items()}
        self.local_path.write_text(json.dumps(serializable, ensure_ascii=False), encoding="utf-8")
        return len(rows)

    def prioritize_sample(self, queue: list, get_id: Callable) -> None:
        """Use one normal budget slot for a missing or stale pinned QA record."""
        sample_path = BASE_DIR / "0-collect" / self.source_id / "sample.json"
        if not queue or not sample_path.is_file():
            return
        sample_id = json.loads(sample_path.read_text(encoding="utf-8")).get("sample_id")
        if sample_id:
            for idx, item in enumerate(queue):
                if f"{self.source_id}:{get_id(item)}" == sample_id:
                    queue.insert(0, queue.pop(idx))
                    break

    def enrich_items(
        self,
        list_items: list[dict[str, Any]],
        get_id: Callable[[dict[str, Any]], str],
        get_version: Callable[[dict[str, Any]], str],
        fetch_detail: Callable[[dict[str, Any]], dict[str, Any] | None],
        collected_at: str,
        budget_per_run: int = 50,
        delay_sec: float = 0.15,
        enabled: bool = True,
        prioritize_uncached: bool = True,
        priority: Sequence[str] | None = None,
        breaker_threshold: int = DEFAULT_BREAKER_THRESHOLD,
        identity_keys: Sequence[str] = (),
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any], list[str]]:
        """
        Incrementally enrich `list_items` using the PostgreSQL detail cache.

        Returns:
          - detail_by_id: `{item_id: detail_dict}` for all covered items
          - stats: backward-compatible metrics + bucket/breaker diagnostics
          - errors: list of error strings from failed detail fetches
        """
        cached_map = self.load_all()

        # Preserve first occurrence and stable order within each priority bucket.
        queue = {}
        errors: list[str] = []
        detail_by_id: dict[str, dict[str, Any]] = {}
        fresh_count = 0
        for item in list_items:
            iid = get_id(item)
            if not iid:
                continue
            if identity_keys and not str(item.get(identity_keys[0]) or "").strip():
                errors.append(f"detail {iid}: missing {identity_keys[0]}")
                continue
            hit = cached_map.get(iid)
            detail = current_detail(hit, get_version(item), item, identity_keys)
            if detail is not None:
                detail_by_id[iid] = detail
                fresh_count += 1
            else:
                queue.setdefault(iid, ("stale" if hit else "uncached", item))

        effective_priority = []
        to_fetch = list(queue.values())
        uncached = sum(bucket == "uncached" for bucket, _ in to_fetch)
        if priority is not None or prioritize_uncached:
            preferred = [p for p in priority or () if p in DEFAULT_PRIORITY]
            effective_priority = list(dict.fromkeys([*preferred, *DEFAULT_PRIORITY]))
            to_fetch.sort(key=lambda pair: pair[0] != effective_priority[0])

        limit = resolve_detail_budget(budget_per_run, enabled, zero_unlimited=True)
        if limit != 0:
            self.prioritize_sample(to_fetch, lambda row: get_id(row[1]))

        fetched_rows: list[tuple[str, str, dict[str, Any], str]] = []
        fetched = dict.fromkeys(DEFAULT_PRIORITY, 0)
        attempts = 0
        consecutive_hard = 0
        breaker_tripped = False
        skipped_after_trip = 0
        eff_threshold = max(0, int(breaker_threshold or 0))

        if limit != 0 and to_fetch:
            batch = to_fetch[:limit]
            for idx, (bucket, item) in enumerate(batch):
                iid = get_id(item)
                vkey = get_version(item)
                attempts += 1
                try:
                    det = fetch_detail(item)
                    result = detail_result(det, item, identity_keys)
                    if result == "success":
                        detail_by_id[iid] = det
                        fetched_rows.append((iid, vkey, det, collected_at))
                        fetched[bucket] += 1
                        consecutive_hard = 0
                        if len(fetched_rows) >= 50:
                            self.upsert_many(fetched_rows)
                            fetched_rows.clear()
                    else:
                        errors.append(f"detail {iid}: {result}")
                except DispatchStopped:
                    if fetched_rows:
                        self.upsert_many(fetched_rows)
                    raise
                except Exception as exc:
                    is_hard, err_msg = _is_hard_block_exception(exc)
                    errors.append(f"detail {iid}: {err_msg}")
                    if is_hard and eff_threshold > 0:
                        consecutive_hard += 1
                        if consecutive_hard >= eff_threshold:
                            breaker_tripped = True
                            skipped_after_trip = len(batch) - (idx + 1)
                            errors.append(
                                f"detail circuit breaker open after {eff_threshold} consecutive hard errors; "
                                f"{skipped_after_trip} detail(s) deferred to next run"
                            )
                            break

                if delay_sec > 0 and idx + 1 < len(batch):
                    time.sleep(delay_sec)

            if fetched_rows:
                self.upsert_many(fetched_rows)

        fetched_count = sum(fetched.values())
        stats = {
            "backend": self.backend,
            "budget_per_run": budget_per_run,
            "fetched_this_run": fetched_count,
            **detail_coverage(len(list_items), len(detail_by_id)),
            "priority": effective_priority or ["list_order"],
            "pool_uncached": uncached,
            "pool_stale": len(queue) - uncached,
            "pool_fresh_hit": fresh_count,
            "fetched_uncached": fetched["uncached"],
            "fetched_stale": fetched["stale"],
            "coverage_gain": fetched_count,
            "attempts_this_run": attempts,
            "budget_left": max(0, limit - attempts) if limit is not None else None,
            "circuit_breaker": {
                "consecutive_error_threshold": eff_threshold,
                "tripped": breaker_tripped,
                "skipped_after_trip": skipped_after_trip,
            },
        }
        return detail_by_id, stats, errors
