"""Validated, transactional import of a stopped platform's local data."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from ..runner.packager import verify_package_manifest
from ..runner.utils import sha256_file
from .pg_schema import TABLE_NAMES, _iso_from_db


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _objects(path: Path, *, optional=False):
    if optional and not path.exists():
        return []
    with path.open(encoding="utf-8") as stream:
        rows = [json.loads(line) for line in stream if line.strip()]
    _require(all(isinstance(row, dict) for row in rows), f"Expected JSON objects in {path.name}")
    return rows


def _validate(state, runs_dir):
    _require(isinstance(state, dict), "Invalid state.json")
    for key in ("sources", "batches", "in_flight", "nodes", "schedules", "agent_invocations"):
        kind = dict if key in ("sources", "batches", "in_flight") else list
        _require(isinstance(state.get(key), kind), f"Invalid or missing {key}")
        values = state[key].values() if kind is dict else state[key]
        _require(all(isinstance(row, dict) for row in values), f"Invalid entries in {key}")
    _require(isinstance(state.get("updated_at"), str), "Missing updated_at")
    datetime.fromisoformat(state["updated_at"])
    _require(not state["in_flight"], "Resolve unfinished batches before migration")
    sources = state["sources"]
    for sid, source in sources.items():
        _require(sid and sid == source.get("source_id") and isinstance(source.get("versions"), dict), "Invalid source")
        _require(
            {"active_version", "active_batch_id", "domain", "name", "version_history"} <= source.keys(),
            "Incomplete source",
        )
        for version, entry in source["versions"].items():
            _require(isinstance(entry, dict) and entry.get("version") == version, "Invalid version")
            _require(entry.get("status") in {"accepted", "candidate"}, "Invalid version status")
            pkg = Path(entry.get("package_dir") or "").resolve()
            _require(pkg.is_relative_to((runs_dir.parent / "packages").resolve()), "Invalid package path")
            _require(sha256_file(pkg / "manifest.json") == entry.get("manifest_sha256"), "Invalid manifest digest")
            _require(verify_package_manifest(pkg)["valid"], "Invalid package")
            manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
            _require(manifest.get("source_id") == sid and manifest.get("flow_version") == version, "Wrong package")
        active = source["active_version"]
        if active is not None:
            _require(source["versions"].get(active, {}).get("status") == "accepted", "Invalid active version")
        batch_id = source["active_batch_id"]
        if batch_id is not None:
            batch = state["batches"].get(batch_id, {})
            version = batch.get("pinned_version") or batch.get("flow_version")
            gate = batch.get("gate_decision") or (batch.get("quality_summary") or {}).get("gate_decision")
            _require(
                batch.get("source_id") == sid and batch.get("mode") == "run"
                and source["versions"].get(version, {}).get("status") == "accepted"
                and (batch.get("exit_code"), gate) in {(0, "allow"), (2, "allow_with_warning")}
                and (batch.get("exit_code") != 2 or (batch.get("quality_summary") or {}).get("unique_records", 0) > 0),
                "Invalid active batch",
            )
    for schedule in state["schedules"]:
        _require(schedule.get("source_id") in sources and schedule.get("cron"), "Invalid schedule")
    for inv in state["agent_invocations"]:
        _require(inv.get("source_id") in sources and inv.get("session_id") and inv.get("at"), "Invalid invocation")
        _require(
            state["batches"].get(inv.get("batch_id"), {}).get("source_id") == inv["source_id"],
            "Invalid invocation batch",
        )

    records = {}
    for run, batch in state["batches"].items():
        sid = batch.get("source_id")
        _require(run and batch.get("run_id") == run and sid in sources, "Invalid batch")
        if batch.get("mode") != "replay":
            _require(batch.get("pinned_version") in sources[sid]["versions"], "Invalid batch version")
        if batch.get("status") in ("failed", "interrupted") and not batch.get("quality_summary"):
            records[run] = []
            continue
        folder = Path(batch.get("batch_dir") or "").resolve()
        _require(folder == runs_dir.resolve() / sid / run and folder.is_relative_to(runs_dir.resolve()), "Invalid batch path")
        path = folder / "clean.jsonl"
        _require(not path.is_symlink(), "Invalid record path")
        failed = batch.get("status") in ("failed", "interrupted")
        if not failed:
            run_path = folder / "run.json"
            _require(not run_path.is_symlink(), "Invalid run path")
            meta = json.loads(run_path.read_text(encoding="utf-8"))
            _require(meta.get("run_id") == run and meta.get("source_id") == sid, "Wrong batch evidence")
        rows = _objects(path, optional=failed)
        _require(len(rows) == (batch.get("quality_summary") or {}).get("clean_records"), "Wrong record count")
        records[run] = rows
    return records


def _sessions(directory):
    result = {}
    for folder in sorted(directory.iterdir()) if directory.exists() else []:
        if not folder.is_dir():
            continue
        meta = json.loads((folder / "session.json").read_text(encoding="utf-8"))
        _require(isinstance(meta, dict) and meta.get("session_id") == folder.name, "Invalid session")
        target_file = folder / "target.json"
        target = json.loads(target_file.read_text(encoding="utf-8"))
        _require(isinstance(target, dict), "Invalid session target")
        result[folder.name] = (
            meta,
            target,
            _objects(folder / "events.jsonl", optional=True),
            len(_objects(folder / "dispatches.jsonl", optional=True)),
            len(_objects(folder / "decisions.jsonl", optional=True)),
        )
    return result


def _batch_index(batches):
    defaults = {
        "batch_label": None,
        "model_calls": 0,
        "site_requests": 0,
        "duration_ms": 0,
        "gate_decision": "",
        "mode": "run",
        "quality_summary": {},
    }
    return {key: {**defaults, "pinned_version": row.get("flow_version"), **row} for key, row in batches.items()}


def _index(state):
    result = {key: {} for key in TABLE_NAMES}
    if not state:
        return result
    result["pdl_batches"] = _batch_index(state["batches"])
    result["pdl_in_flight"] = state["in_flight"]
    for sid, source in state["sources"].items():
        result["pdl_sources"][sid] = {k: v for k, v in source.items() if k != "versions"}
        for ver, info in source["versions"].items():
            result["pdl_source_versions"][(sid, ver)] = info
    for name, field in (("nodes", "node_id"), ("schedules", "schedule_id"), ("agent_invocations", "session_id")):
        items = result["pdl_" + name]
        for i, row in enumerate(state[name]):
            key = row.get(field)
            _require(isinstance(key, str) and key and key not in items, f"Duplicate or missing {field}")
            if name == "schedules" and not row.get("last_error"):
                row = {k: v for k, v in row.items() if k != "last_error"}
            items[key] = {**row, "sort_order": i} if name == "nodes" else row
    for name in ("pdl_source_versions", "pdl_agent_invocations", "pdl_schedules"):
        for key, row in result[name].items():
            result[name][key] = {
                k: _iso_from_db(datetime.fromisoformat(v)) if v and (k == "at" or k.endswith("_at")) else v
                for k, v in row.items()
            }
    return result


def _comparable(state):
    if not state:
        raise ValueError("Missing snapshot")
    index = _index(state)
    for table, defaults in (
        ("pdl_in_flight", {"baseline_batch_id": None}),
        ("pdl_schedules", {"last_run_at": None, "last_exit_code": None, "next_run_at": None}),
    ):
        index[table] = {
            key: {
                k: _iso_from_db(datetime.fromisoformat(v)) if v and k in ("started_at", "finished_at") else v
                for k, v in {**defaults, **row}.items()
            }
            for key, row in index[table].items()
        }
    return index


def snapshots_match(disk, pg_state) -> bool:
    """Compare legacy state with PostgreSQL's normalized, default-filled projection."""
    try:
        return _comparable(disk) == _comparable(pg_state)
    except (ValueError, KeyError, AttributeError, TypeError):
        return False


def _target(pg, conn):
    tables = [
        name
        for name in (*TABLE_NAMES, "pdl_schema_meta")
        if conn.execute("SELECT to_regclass(%s) AS t", (name,)).fetchone()["t"]
    ]
    if not tables:
        return _index(None)
    _require(len(tables) == len(TABLE_NAMES) + 1, "Incomplete destination schema")
    target = _index(pg.load_state_snapshot(_conn=conn))
    for row in conn.execute("SELECT * FROM pdl_clean_records"):
        target["pdl_clean_records"][(row["run_id"], row["record_id"])] = row["record_json"]
    for row in conn.execute("SELECT * FROM pdl_agent_sessions"):
        target["pdl_agent_sessions"][row["session_id"]] = (
            row["meta"],
            row["target"],
            row["ticket_count"],
            row["decision_count"],
        )
    for row in conn.execute("SELECT * FROM pdl_agent_events"):
        target["pdl_agent_events"][(row["session_id"], row["seq"])] = row["payload"]
    return target


def _diff(old, new):
    changes = {
        "add": sorted(new.keys() - old.keys()),
        "delete": sorted(old.keys() - new.keys()),
        "update": sorted(key for key in old.keys() & new.keys() if old[key] != new[key]),
    }
    return {kind: {"count": len(ids), "ids": ids} for kind, ids in changes.items()}


def migrate(pg, state, runs_dir, sessions_dir, *, dry_run, confirm_replace):
    records = _validate(state, runs_dir)
    sessions = _sessions(sessions_dir)
    desired = _index(state)
    for run, rows in records.items():
        sid = state["batches"][run]["source_id"]
        for i, row in enumerate(rows):
            key = (run, str(row.get("record_id") or row.get("job_id") or row.get("news_id") or f"{sid}:{i}"))
            _require(key not in desired["pdl_clean_records"], "Duplicate record id")
            desired["pdl_clean_records"][key] = row
    for sid, (meta, target, events, tickets, decisions) in sessions.items():
        desired["pdl_agent_sessions"][sid] = (meta, target, tickets, decisions)
        for i, event in enumerate(events, 1):
            desired["pdl_agent_events"][(sid, i)] = event

    with pg._lock, pg._connect() as conn:
        if dry_run:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        else:
            pg.init_schema(conn)
            pg._snapshot_revision(conn)
            conn.execute("LOCK TABLE " + ", ".join(TABLE_NAMES) + " IN SHARE ROW EXCLUSIVE MODE")
        current = _target(pg, conn)
        diff = {name: _diff(current[name], desired[name]) for name in TABLE_NAMES}
        destructive = any(change[kind]["count"] for change in diff.values() for kind in ("delete", "update"))
        summary = {name.removeprefix("pdl_").removeprefix("agent_"): len(rows) for name, rows in desired.items()}
        summary.update(diff=diff, dry_run=dry_run, requires_confirmation=destructive)
        if dry_run or current == desired:
            return summary
        _require(not destructive or confirm_replace is True, "Review dry-run and explicitly confirm replacement")
        for key in diff["pdl_source_versions"]["update"]["ids"]:
            old = current["pdl_source_versions"][key]
            new = desired["pdl_source_versions"][key]
            _require(old["manifest_sha256"] == new["manifest_sha256"], "Cannot replace immutable package contents")
        _require(not current["pdl_in_flight"], "Stop platform and resolve in-flight batches first")
        for key in diff["pdl_source_versions"]["delete"]["ids"]:
            conn.execute("DELETE FROM pdl_source_versions WHERE source_id=%s AND version=%s", key)
        for run in diff["pdl_batches"]["delete"]["ids"]:
            conn.execute("DELETE FROM pdl_batches WHERE run_id=%s", (run,))
        if current["pdl_agent_invocations"] != desired["pdl_agent_invocations"]:
            conn.execute("DELETE FROM pdl_agent_invocations")
        pg.save_state_snapshot(state, _conn=conn)
        for run, rows in records.items():
            sid = state["batches"][run]["source_id"]
            pg.ingest_batch_clean_records(run, sid, state["sources"][sid]["domain"], rows, _conn=conn)
        for sid in diff["pdl_agent_sessions"]["delete"]["ids"]:
            conn.execute("DELETE FROM pdl_agent_sessions WHERE session_id=%s", (sid,))
        for sid, (meta, target, events, tickets, decisions) in sessions.items():
            conn.execute("DELETE FROM pdl_agent_events WHERE session_id=%s AND seq>%s", (sid, len(events)))
            pg.sync_session(meta, target, events, ticket_count=tickets, decision_count=decisions, _conn=conn)
        _require(_target(pg, conn) == desired, "Imported rows differ from the validated snapshot; rolled back")
        counts = pg._refresh_table_counts(conn)
    pg._tables = counts
    return summary
