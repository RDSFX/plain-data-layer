"""
0-collect/_common/raw_io.py

Shared raw-layer I/O, canonical envelope creation, content hashing,
incremental archive loading/merging, and shared circuit-breaker statuses for `0-collect`.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

_ROOT = str(Path(__file__).resolve().parents[2])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from dataflow.quality import check_attempt  # noqa: E402
from dataflow.snapshots import (allow_raw_history, compute_content_hash, ensure_committed, publish,
                                raw_archive_name, raw_envelopes, read_json, text_sha256)  # noqa: E402

from dataflow.values import TZ_CN, parse_utc_to_cn  # noqa: E402,F401

STOP_STATUSES = frozenset({401, 403, 429, 503})


class DispatchStopped(RuntimeError):
    """Terminal error. Do not deliver to source retry loops."""
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def now_cn() -> datetime:
    return datetime.now(TZ_CN)


def make_envelope(
    *,
    source_id: str,
    item_id: str,
    payload: Any,
    run_id: str,
    collected_at: str,
    meta: dict[str, Any],
    domain: str | None = None,
) -> dict[str, Any]:
    """Build a uniform `0-raw` JSONL envelope conforming to `.config/contracts.md`."""
    env: dict[str, Any] = {
        "id": f"{source_id}:{item_id}",
        "source": source_id,
    }
    if domain:
        env["domain"] = domain
    env.update(
        {
            "run_id": run_id,
            "collected_at": collected_at,
            "content_hash": compute_content_hash(payload),
            "payload": payload,
            "meta": meta,
        }
    )
    return env


def make_news_envelope(
    source_id: str,
    domain: str,
    run_id: str,
    collected_at: str,
    strategy: str,
    endpoint: str,
    item: dict[str, Any],
    page_index: int,
    item_index: int,
    *,
    id_field: str = "id",
) -> dict[str, Any]:
    return make_envelope(
        source_id=source_id,
        item_id=str(item[id_field]),
        payload=item,
        run_id=run_id,
        collected_at=collected_at,
        domain=domain,
        meta={
            "strategy": strategy,
            "endpoint": endpoint,
            "page_index": page_index,
            "item_index": item_index,
        },
    )


def load_existing_envelopes(
    latest_path: Path,
    id_getter: Callable[[dict[str, Any]], str] | None = None,
) -> dict[str, dict[str, Any]]:
    """
    Load previously archived envelopes from `latest.jsonl` keyed by item ID
    (for incremental_merge & stop_on_seen_page early stopping).
    """
    existing: dict[str, dict[str, Any]] = {}
    ensure_committed(latest_path.parent)
    stamp = latest_path.with_name("latest_meta.json")
    if not latest_path.exists() and not stamp.exists():
        return existing
    meta = read_json(stamp) if stamp.exists() else {}
    allow_history = allow_raw_history(meta, meta.get("domain", "news"), legacy=True)
    for env in raw_envelopes(latest_path, meta, allow_history=allow_history):
        if id_getter is not None:
            iid = str(id_getter(env) or "").strip()
        else:
            pl = env.get("payload") or {}
            iid = str(pl.get("id") or "").strip()
            if not iid and ":" in str(env.get("id") or ""):
                iid = str(env["id"]).split(":", 1)[1].strip()
        if iid:
            existing[iid] = env
    return existing


def raw_archive_stamp(raw_dir: Path):
    """File identities detect replacement of either member, including legacy body-only archives."""
    def stamp(name):
        try:
            st = (raw_dir / name).stat()
        except FileNotFoundError:
            return None
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns

    return stamp("latest_meta.json"), stamp("latest.jsonl")


def write_raw_outputs(
    raw_dir: Path,
    run_id: str,
    envelopes: list[dict[str, Any]],
    meta: dict[str, Any],
    *, extra_files: dict[str, Any] | None = None,
    expected_archive=None,
    on_publish: Callable[[], None] | None = None,
) -> tuple[Path, Path, Path]:
    """
    Persist `<run_id>.jsonl`, `latest.jsonl`, and `latest_meta.json` in UTF-8.
    Ensures `collected_count` is always populated in `meta`.
    """
    run_path = raw_dir / raw_archive_name(run_id)
    if meta.get("run_id", run_id) != run_id:
        raise ValueError("Conflicting raw run ID")
    raw_dir.mkdir(parents=True, exist_ok=True)
    latest_path = raw_dir / "latest.jsonl"
    meta_path = raw_dir / "latest_meta.json"

    content = "".join(json.dumps(env, ensure_ascii=False) + "\n" for env in envelopes)
    meta_out = dict(meta, run_id=run_id)
    check_attempt(meta_out)
    count = meta_out.setdefault("collected_count", len(envelopes))
    if type(count) is not int or count != len(envelopes):
        raise ValueError("Raw count does not match the published envelopes")
    changes = {name: json.dumps(payload, ensure_ascii=False) for name, payload in (extra_files or {}).items()}
    if {name.casefold() for name in changes} & {run_path.name.casefold(), latest_path.name, meta_path.name}:
        raise ValueError("Attachment would overwrite a raw snapshot")
    meta_out["file_sha256"] = {latest_path.name: text_sha256(content),
                               **{name: text_sha256(body) for name, body in changes.items()}}
    # Fixed-name optional files must not survive into a later batch that omitted them.
    for name in ("departments.json", "departments_structure.json"):
        if name not in changes and (raw_dir / name).exists():
            changes[name] = None
    # A repeated run ID can replace the archive while older diagnostics still refer to it.
    marker = raw_dir / f"{run_id}.attempt.json"
    if run_path.exists() or marker.exists():
        changes[marker.name] = json.dumps({"attempt_id": meta.get("attempt_id")}, ensure_ascii=False)
    changes.update({run_path.name: content, latest_path.name: content,
                    meta_path.name: json.dumps(meta_out, ensure_ascii=False, indent=2)})

    def confirm_archive():
        if expected_archive is not None and raw_archive_stamp(raw_dir) != expected_archive:
            raise DispatchStopped("Raw archive changed during incremental collection, latest snapshot preserved")

    publish(raw_dir, changes, alias=(run_path.name, latest_path.name),
            before_write=confirm_archive, on_publish=on_publish)
    return run_path, latest_path, meta_path
