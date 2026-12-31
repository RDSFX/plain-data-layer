"""Authority, interruption and recovery checks against JSON and disposable PostgreSQL."""

import json
import os
from http.client import HTTPConnection
from threading import Thread
from pathlib import Path
from unittest.mock import patch

import psycopg
import pytest
from psycopg import sql

from plain_data_layer.platform.server import create_server
from plain_data_layer.platform.service import PlatformService
from plain_data_layer.platform.store import PlatformStore, StorageUnavailable
from plain_data_layer.runner.utils import read_json, write_json
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package

ROOT = Path(__file__).resolve().parents[1]


def test_unavailable_at_start_never_accepts_offline_writes(tmp_path):
    with patch("plain_data_layer.platform.store.PostgresStore.probe", return_value=False):
        store = PlatformStore(ROOT, tmp_path, pg_dsn="not-connected")
        before = store.state_file.read_bytes()
        for key in ("nodes", "sources", "schedules", "batches"):
            with pytest.raises(StorageUnavailable):
                store.mutate(lambda s: s.pop(key))
        assert store.db_status()["read_only"]
        assert store.state_file.read_bytes() == before


def test_json_restarts_mark_only_unfinished_batches(tmp_path):
    store = PlatformStore(ROOT, tmp_path, enable_pg=False)
    handle = {"platform_batch_id": "pb_old", "source_id": "x", "pinned_version": "v1"}
    store.mutate(lambda s: s["in_flight"].update(pb_old=handle))
    for _ in range(2):
        restarted = PlatformStore(ROOT, tmp_path, enable_pg=False)
        state = restarted.read()
        assert not state["in_flight"]
        assert list(state["batches"]) == ["pb_old"]
        assert state["batches"]["pb_old"]["error"] == "InterruptedOnRestart"


def test_legacy_divergence_and_edited_mirror_are_preserved(tmp_path, pg_store):
    dsn, _ = pg_store.effective_dsn()
    store = PlatformStore(ROOT, tmp_path, pg_dsn=dsn)
    original = store.read()
    disk = read_json(store.state_file)
    for legacy in (False, True):
        if legacy:
            disk.pop("_mirror")
            disk.pop("_pg_revision")
        disk["nodes"][0]["name"] = "unmerged"
        write_json(store.state_file, disk)
        for _ in range(2):
            restarted = PlatformStore(ROOT, tmp_path, pg_dsn=dsn)
            assert restarted.db_status()["conflict"]
            assert restarted.read()["nodes"][0]["name"] == "unmerged"
            with pytest.raises(StorageUnavailable):
                restarted.mutate(lambda s: s.update(nodes=[]))
            assert pg_store.load_state_snapshot()["nodes"] == original["nodes"]
            assert read_json(store.state_file) == disk


def test_real_connection_loss_idempotent_reconnect_and_restart(tmp_path, pg_store):
    dsn, _ = pg_store.effective_dsn()
    data = tmp_path / "data"
    svc = PlatformService(ROOT, data, pg_dsn=dsn)
    store = svc.store
    with FixtureMockServer() as mock:
        pkg = tmp_path / "pkg"
        build_demo_jobs_package(pkg, base_url=mock.base_url)
        svc.register_package_version(pkg, trusted_sample=True, activate=True)
        svc.add_schedule("demo_jobs", "0 9 * * *")
        batch = svc.run_source("demo_jobs")
    rid = batch["run_id"]
    assert svc.list_batch_records_paginated(rid)["backend"] == "postgresql"
    pending = svc.start_batch_handle("demo_jobs")
    current = store.read()
    assert current["sources"]["demo_jobs"]["active_batch_id"] == rid
    assert current["in_flight"][pending["platform_batch_id"]] == pending
    before = store.state_file.read_bytes()
    db_name = psycopg.conninfo.conninfo_to_dict(dsn)["dbname"]
    assert db_name.startswith("pdl_test_")
    with psycopg.connect(os.environ["PDL_TEST_PG_DSN"], autocommit=True) as admin:
        db = sql.Identifier(db_name)
        admin.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS false").format(db))
        try:
            with pytest.raises(StorageUnavailable):
                svc.toggle_schedule(current["schedules"][0]["schedule_id"], False)
            assert svc.list_batch_records_paginated(rid)["total"] == 3
            assert svc.list_batch_records_paginated(rid)["backend"] == "json_fallback"
            assert store.configure_database({})["read_only"]
            with pytest.raises(StorageUnavailable):
                svc.start_batch_handle("demo_jobs")
            assert store.state_file.read_bytes() == before
        finally:
            admin.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS true").format(db))
    for _ in range(2):
        assert store.configure_database({})["connected"]
        state = store.read()
        for key in ("sources", "batches", "schedules", "in_flight", "nodes"):
            assert state[key] == current[key]
            assert read_json(store.state_file)[key] == state[key]
        assert store.db_status()["tables"]["pdl_clean_records"] == 3
    restarted = PlatformStore(ROOT, data, pg_dsn=dsn)
    assert not restarted.read()["in_flight"]
    failed = restarted.read()["batches"][pending["run_id"]]
    assert failed["status"] == "failed" and failed["exit_code"] == 3
    assert restarted.read()["sources"]["demo_jobs"]["active_batch_id"] == rid


def test_index_write_failure_rolls_back_then_recovers(tmp_path, pg_store):
    dsn, _ = pg_store.effective_dsn()
    svc = PlatformService(ROOT, tmp_path / "data", pg_dsn=dsn)
    with FixtureMockServer() as mock:
        pkg = tmp_path / "pkg"
        build_demo_jobs_package(pkg, base_url=mock.base_url)
        svc.register_package_version(pkg, trusted_sample=True, activate=True)
        handle = svc.start_batch_handle("demo_jobs")
        with patch.object(svc.store.pg, "ingest_batch_clean_records", side_effect=OSError("write error")):
            with pytest.raises(StorageUnavailable):
                svc.finish_batch_handle(handle)
        before = pg_store.load_state_snapshot()
        assert before["sources"]["demo_jobs"]["active_batch_id"] is None
        assert not before["batches"]
        assert svc.get_db_status()["pending_failures"] == 1
        assert svc.update_db_config({})["connected"]
        state = svc.store.read()
        assert not state["in_flight"]
        assert state["batches"][handle["run_id"]]["status"] == "failed"
        assert svc.list_batch_records_paginated(handle["run_id"])["total"] == 3
        result = svc.run_source("demo_jobs", run_cfg={"reset_mock_server": True})
        assert svc.store.read()["sources"]["demo_jobs"]["active_batch_id"] == result["run_id"]
        assert svc.get_db_status()["tables"]["pdl_clean_records"] == 3


def test_revision_conflict_and_cache_failure_after_commit(tmp_path, pg_store):
    dsn, _ = pg_store.effective_dsn()
    store = PlatformStore(ROOT, tmp_path, pg_dsn=dsn)
    stale = store.read()
    with patch.object(store, "_mirror", side_effect=OSError):
        store.mutate(lambda s: s["nodes"][0].update(name="committed"))
    assert store.db_status()["read_only"]
    assert store.configure_database({})["connected"]
    assert read_json(store.state_file)["nodes"][0]["name"] == "committed"
    with pytest.raises(RuntimeError, match="revision conflict"):
        pg_store.save_state_snapshot(stale, expected_revision=stale["_pg_revision"])
    assert store.read()["nodes"][0]["name"] == "committed"


def test_web_sync_is_preview_only_and_offline_writes_return_503(tmp_path, pg_store):
    dsn, _ = pg_store.effective_dsn()
    server, svc = create_server(ROOT, port=0, data_dir=tmp_path, pg_dsn=dsn)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        client = HTTPConnection(*server.server_address, timeout=5)
        old = pg_store.load_state_snapshot()
        state = read_json(svc.store.state_file)
        state["nodes"] = []
        write_json(svc.store.state_file, state)
        client.request("POST", "/api/db/sync", body=b'{"dry_run":false,"confirm_replace":true}')
        resp = client.getresponse()
        assert resp.status == 200
        summary = json.loads(resp.read().decode("utf-8"))["preview"]
        assert summary["dry_run"] and summary["requires_confirmation"]
        assert pg_store.load_state_snapshot()["nodes"] == old["nodes"]
        assert svc.update_db_config({})["conflict"]
        client.request("POST", "/api/schedules", body=b'{"source_id":"test","cron":"0 9 * * *"}')
        resp = client.getresponse()
        assert resp.status == 503
        assert json.loads(resp.read().decode("utf-8"))["error"] == "storage_unavailable"
        client.close()
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


@pytest.mark.parametrize("lost", ["confirmation", "mirror"])
def test_start_committed_but_handle_not_delivered(tmp_path, pg_store, lost):
    dsn, _ = pg_store.effective_dsn()
    svc = PlatformService(ROOT, tmp_path / "data", pg_dsn=dsn)
    pkg = tmp_path / "pkg"
    build_demo_jobs_package(pkg, base_url="http://localhost")
    svc.register_package_version(pkg, trusted_sample=True, activate=True)
    live = svc.start_batch_handle("demo_jobs")
    save = svc.store.pg.save_state_snapshot

    def commit_and_disconnect(*args, **kwargs):
        save(*args, **kwargs)
        raise ConnectionError()

    failure = (
        patch.object(svc.store.pg, "save_state_snapshot", side_effect=commit_and_disconnect)
        if lost == "confirmation" else patch.object(svc.store, "_mirror", side_effect=OSError)
    )
    with failure, pytest.raises(StorageUnavailable):
        svc.start_batch_handle("demo_jobs")
    assert svc.update_db_config({})["connected"]
    state = svc.store.read()
    assert list(state["in_flight"].values()) == [live]
    failed, = state["batches"].values()
    assert failed["status"] == "failed"
