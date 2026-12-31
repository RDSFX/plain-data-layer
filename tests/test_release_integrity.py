"""Regression coverage for release gates, immutable versions and failure cleanup."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from plain_data_layer.platform.server import create_server
from plain_data_layer.platform.service import PlatformService
from plain_data_layer.runner.utils import sha256_file
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package

ROOT = Path(__file__).resolve().parents[1]


def test_candidate_cannot_publish_even_via_rest(tmp_path):
    pkg = tmp_path / "package"
    with FixtureMockServer() as mock:
        build_demo_jobs_package(pkg, base_url=mock.base_url)
        srv, svc = create_server(ROOT, host="127.0.0.1", port=0, data_dir=tmp_path / "data", enable_pg=False)
        with srv:
            for report in [None, {"passed": False}, {"passed": True, "package_checksum": "wrong"}]:
                src = svc.register_package_version(pkg, activate=True, dual_verify_report=report)
                assert src["active_version"] is None and src["versions"]["v1"]["status"] == "candidate"
            thread = Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                req = Request(f"http://127.0.0.1:{srv.server_port}/api/sources/demo_jobs/run", b'{"version":"v1"}')
                with pytest.raises(HTTPError) as exc:
                    urlopen(req, timeout=5)
                assert exc.value.code == 400
            finally:
                srv.shutdown()
                thread.join()
            trial = svc.run_source("demo_jobs", version="v1", mode="trial")
            assert trial["mode"] == "trial" and trial["exit_code"] == 0
            replay = svc.replay_batch("demo_jobs", trial["run_id"], version="v1")
            assert replay["mode"] == "replay"
            assert svc.store.read()["sources"]["demo_jobs"]["active_batch_id"] is None


def test_register_is_atomic_and_immutable(tmp_path):
    svc = PlatformService(ROOT, tmp_path / "data", enable_pg=False)
    first, second = tmp_path / "first", tmp_path / "second"
    build_demo_jobs_package(first, base_url="http://localhost")
    build_demo_jobs_package(second, base_url="http://localhost", require_path="other")
    with ThreadPoolExecutor(2) as pool:
        registrations = list(pool.map(lambda p: svc.register_package_version(p, activate=True, trusted_sample=True),
                                      [first, first]))
    assert len(registrations[-1]["version_history"]) == 1
    handle = svc.start_batch_handle("demo_jobs")
    with pytest.raises(ValueError, match="different contents"):
        svc.register_package_version(second)
    with patch("plain_data_layer.platform.service_execution.shutil.copytree", side_effect=OSError):
        with pytest.raises(OSError):
            svc.register_package_version(first)
    assert sha256_file(Path(handle["package_dir"]) / "manifest.json") == handle["manifest_sha256"]
    assert list(Path(handle["package_dir"]).parent.iterdir()) == [Path(handle["package_dir"])]


def test_late_completion_after_switch_and_rollback(tmp_path):
    svc = PlatformService(ROOT, tmp_path / "data", enable_pg=False)
    with FixtureMockServer() as mock:
        for version in ("v1", "v2"):
            build_demo_jobs_package(tmp_path / version, base_url=mock.base_url, flow_version=version)
            svc.register_package_version(tmp_path / version, trusted_sample=True, activate=version == "v1")
        old = svc.start_batch_handle("demo_jobs")
        svc.switch_version("demo_jobs", "v2")
        same_version = svc.start_batch_handle("demo_jobs")
        current = svc.run_source("demo_jobs")
        concurrent = svc.finish_batch_handle(same_version, run_cfg={"reset_mock_server": True})
        assert concurrent["exit_code"] == 0
        assert svc.store.read()["sources"]["demo_jobs"]["active_batch_id"] == current["run_id"]
        svc.switch_version("demo_jobs", "v1")
        late = svc.finish_batch_handle(old, run_cfg={"reset_mock_server": True})
        assert late["exit_code"] == 0 and late["flow_version"] == "v1"
        state = svc.store.read()
        assert state["sources"]["demo_jobs"]["active_batch_id"] == current["run_id"]
        assert late["run_id"] in state["batches"] and not state["in_flight"]


def test_runner_exception_records_terminal_failure(tmp_path):
    svc = PlatformService(ROOT, tmp_path / "data", enable_pg=False)
    pkg = tmp_path / "package"
    build_demo_jobs_package(pkg, base_url="http://localhost")
    svc.register_package_version(pkg, trusted_sample=True, activate=True)
    with patch("plain_data_layer.platform.service.run", side_effect=RuntimeError("fixture")):
        with pytest.raises(RuntimeError, match="fixture"):
            svc.run_source("demo_jobs")
    state = svc.store.read()
    assert not state["in_flight"] and state["sources"]["demo_jobs"]["active_batch_id"] is None
    failed, = state["batches"].values()
    assert failed["exit_code"] == 3 and failed["pinned_version"] == "v1"


def test_registered_manifest_cannot_change_under_handle(tmp_path):
    svc = PlatformService(ROOT, tmp_path / "data", enable_pg=False)
    pkg = tmp_path / "package"
    build_demo_jobs_package(pkg, base_url="http://localhost")
    svc.register_package_version(pkg, trusted_sample=True, activate=True)
    handle = svc.start_batch_handle("demo_jobs")
    manifest = Path(handle["package_dir"]) / "manifest.json"
    manifest.write_text(manifest.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with patch("plain_data_layer.platform.service.run") as runner:
        with pytest.raises(ValueError, match="changed package"):
            svc.finish_batch_handle(handle)
        runner.assert_not_called()
    assert not svc.store.read()["in_flight"]
