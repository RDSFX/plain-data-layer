import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from plain_data_layer.platform.pg_migration import snapshots_match
from plain_data_layer.platform.service import PlatformService
from plain_data_layer.platform.store import PlatformStore
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("content", [None, "{", "{}", '{"sources":{}}'])
def test_cli_rejects_unreadable_or_partial_snapshot(tmp_path, content):
    if content is not None:
        (tmp_path / "state.json").write_text(content, encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "scripts/migrate_to_pg.py",
            "--apply",
            "--data-dir",
            str(tmp_path),
            "--dsn",
            "invalid",
        ],
        cwd=ROOT,
        capture_output=True,
        encoding="utf-8",
    )
    assert result.returncode == 1
    assert "Migration failed:" in result.stderr and "ProgrammingError" not in result.stderr


def test_migration_rejects_invalid_references_before_connecting(tmp_path):
    store = PlatformStore(ROOT, data_dir=tmp_path, enable_pg=False)
    state = store.read()
    state["schedules"] = [{"schedule_id": "a", "source_id": "unknown", "cron": "0 9 * * *"}]
    with pytest.raises(ValueError, match="schedule"):
        store.pg.sync_from_disk(state, store.runs_dir, tmp_path / "sessions")


def test_pg_preview_import_replace_and_rollback(tmp_path, pg_store):
    data = tmp_path / "data"
    with FixtureMockServer() as mock:
        pkg = tmp_path / "pkg"
        build_demo_jobs_package(pkg, base_url=mock.base_url)
        svc = PlatformService(ROOT, data_dir=data, enable_pg=False)
        svc.register_package_version(pkg, activate=True, trusted_sample=True)
        run = svc.run_source("demo_jobs")
        svc.replay_batch("demo_jobs", run["run_id"])
        handle = svc.start_batch_handle("demo_jobs")
        svc.store.fail_batch(handle, "interrupted")
    session = data / "sessions" / "sid"
    session.mkdir(parents=True)
    (session / "target.json").write_text("{}", encoding="utf-8")
    (session / "session.json").write_text('{"session_id":"sid"}', encoding="utf-8")
    (session / "events.jsonl").write_text('{"type":"ready"}\n', encoding="utf-8")
    state = svc.store.read()

    def sync(**options):
        return pg_store.sync_from_disk(state, data / "runs", data / "sessions", **options)

    preview = sync()
    assert preview["batches"] == 3
    assert preview["dry_run"] and preview["clean_records"] == 6 and preview["events"] == 1
    assert pg_store.is_empty()
    with (
        patch.object(pg_store, "sync_session", side_effect=RuntimeError("abort")),
        pytest.raises(RuntimeError, match="abort"),
    ):
        sync(dry_run=False)
    assert pg_store.is_empty()
    assert pg_store.load_state_snapshot()["_pg_revision"] == 0
    sync(dry_run=False)
    assert pg_store.load_state_snapshot()["_pg_revision"] == 1
    assert snapshots_match(state, pg_store.load_state_snapshot())
    assert not sync(dry_run=False)["requires_confirmation"]
    assert pg_store.load_state_snapshot()["_pg_revision"] == 1
    first = state["batches"][run["run_id"]]
    second = next(b for b in state["batches"].values() if b["mode"] == "replay")
    first["batch_dir"] = second["batch_dir"]
    with pytest.raises(ValueError, match="Invalid batch path"):
        sync(dry_run=False, confirm_replace=True)
    first["batch_dir"] = run["batch_dir"]
    nodes = state.pop("nodes")
    with pytest.raises(ValueError, match="nodes"):
        sync(dry_run=False, confirm_replace=True)
    state["nodes"] = nodes[1:]
    state["sources"]["demo_jobs"]["name"] = "changed"
    assert not snapshots_match(state, pg_store.load_state_snapshot())
    diff = sync()["diff"]
    assert diff["pdl_sources"]["update"]["ids"] == ["demo_jobs"]
    assert diff["pdl_nodes"]["delete"]["ids"] == [nodes[0]["node_id"]]
    with pytest.raises(ValueError, match="confirm"):
        sync(dry_run=False)
    assert pg_store.load_state_snapshot()["_pg_revision"] == 1
    sync(dry_run=False, confirm_replace=True)
    assert pg_store.load_state_snapshot()["sources"]["demo_jobs"]["name"] == "changed"
    (Path(run["batch_dir"]) / "clean.jsonl").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="record count"):
        sync(dry_run=False, confirm_replace=True)
    with pg_store._connect() as conn:
        assert pg_store._refresh_table_counts(conn)["pdl_clean_records"] == 6
