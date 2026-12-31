"""M07: strict shared checks at packaging, execution and export."""

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from plain_data_layer.runner.engine import replay, run
from plain_data_layer.runner.packager import export_package_zip, verify_package_manifest
from plain_data_layer.runner.utils import read_json, sha256_file, write_json
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package


@pytest.fixture
def pkg(tmp_path):
    package = tmp_path / "pkg"
    build_demo_jobs_package(package)
    return package


def test_invalid_manifests(pkg):
    path = pkg / "manifest.json"
    original = read_json(path)
    for invalid in (
        {"flow_version": "v1"},
        {**original, "checksums": {}},
        {**original, "source_id": "other"},
        {**original, "flow_version": "../outside"},
        {**original, "target_version": 2},
        {**original, "checksums": []},
    ):
        write_json(path, invalid)
        assert not verify_package_manifest(pkg)["valid"]
    for key in ("../bad", "/bad", "C:/bad", "a//b", "a/./b", "a\\b", "x:stream", "a/../b", "NUL"):
        write_json(path, {**original, "checksums": {**original["checksums"], key: "0" * 64}})
        assert "Unsafe" in verify_package_manifest(pkg)["error"]
    target = pkg / "target.json"
    write_json(target, {**read_json(target), "sample_ref": "../secret.jsonl"})
    original["checksums"]["target.json"] = sha256_file(target)
    write_json(path, original)
    assert not verify_package_manifest(pkg)["valid"]


def test_strict_file_set(pkg):
    path = pkg / "config/site.json"
    extra = pkg / "extra.txt"
    extra.write_text("unexpected", encoding="utf-8")
    assert verify_package_manifest(pkg)["unexpected"] == ["extra.txt"]
    extra.unlink()
    path.unlink()
    assert verify_package_manifest(pkg)["missing"] == ["config/site.json"]
    manifest = read_json(pkg / "manifest.json")
    del manifest["checksums"]["config/site.json"]
    write_json(pkg / "manifest.json", manifest)
    assert verify_package_manifest(pkg)["missing"] == ["config/site.json"]


def test_modified_package_fails_before_output(pkg, tmp_path):
    with pytest.raises(ValueError, match="Unsafe"):
        run(pkg, {}, tmp_path, run_id="../bad")
    output = tmp_path / "out"
    write_json(pkg / "rules/mapping.json", {})
    assert verify_package_manifest(pkg)["mismatched"] == ["rules/mapping.json"]
    with pytest.raises(ValueError, match="Invalid package manifest"):
        run(pkg, {}, output)
    with pytest.raises(ValueError, match="Invalid package manifest"):
        replay(pkg, tmp_path, output)
    with pytest.raises(ValueError, match="Invalid package manifest"):
        export_package_zip(pkg, output)
    assert not output.exists()


def test_symlink_rejected_even_if_hash_matches(pkg, tmp_path):
    target = pkg / "config"
    outside = tmp_path / "outside"
    target.rename(outside)
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(outside), str(target))
    else:
        target.symlink_to(outside, target_is_directory=True)
    assert "Link" in verify_package_manifest(pkg)["error"]


def test_exported_standalone_run_and_offline_replay(pkg, tmp_path):
    dest = tmp_path / "unpacked"
    with zipfile.ZipFile(export_package_zip(pkg, tmp_path / "package.zip")) as archive:
        archive.extractall(dest)

    def cli(*args):
        proc = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                "-B",
                "-S",
                "-m",
                "runner.cli",
                *args,
                "--package",
                dest,
                "--output",
                tmp_path,
            ],
            cwd=dest / "src",
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        return json.loads(proc.stdout)

    server = FixtureMockServer(Path(__file__).parent / "fixtures")
    config = tmp_path / "local.json"
    try:
        write_json(config, {"base_url_override": server.start(), "reset_mock_server": True})
        batch = cli("run", "--config", config)
    finally:
        server.stop()
    check = cli("replay", "--input", batch["batch_dir"])
    assert check["exit_code"] == 0
    assert verify_package_manifest(dest)["valid"]
