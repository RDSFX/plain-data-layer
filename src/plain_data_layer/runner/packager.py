"""Flow package assembler: builds self-contained packages with SHA-256 manifest, CLI bin, and zip export."""

from __future__ import annotations

import os
import shutil
import stat
import zipfile
from pathlib import Path
from typing import Any

from .utils import read_json, sha256_file, utc_now_iso, write_json

RUNNER_VERSION = "0.5.0"

BIN_FLOW_SH = """#!/usr/bin/env sh
set -eu
PKG_DIR="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
PYTHONPATH="$PKG_DIR/src" exec python3 -m runner.cli "$@" --package "$PKG_DIR"
"""

BIN_FLOW_CMD = """@echo off
setlocal
set "PKG_DIR=%~dp0.."
set "PYTHONPATH=%PKG_DIR%\\src"
python -m runner.cli %* --package "%PKG_DIR%"
exit /b %ERRORLEVEL%
"""


def _copy_runner_runtime(dest_src_dir: Path) -> None:
    runner_src = Path(__file__).resolve().parent
    dest_runner = dest_src_dir / "runner"
    if dest_runner.exists():
        shutil.rmtree(dest_runner)
    dest_runner.mkdir(parents=True, exist_ok=True)
    for fname in ("__init__.py", "utils.py", "diagnostics.py", "crypto_decrypt.py", "cdp_runtime.py", "pagination_scheduler.py", "collect.py", "clean.py", "inspect.py", "engine.py", "cli.py"):
        shutil.copy2(runner_src / fname, dest_runner / fname)
    # Minimal standalone __init__ without packager import to keep package runtime slim
    (dest_runner / "__init__.py").write_text(
        'from .engine import run, replay\n__all__ = ["run", "replay"]\n',
        encoding="utf-8",
        newline="\n",
    )


def build_package(
    dest_dir: str | Path,
    *,
    target: dict[str, Any],
    site_cfg: dict[str, Any],
    dispatch_cfg: dict[str, Any],
    mapping_cfg: dict[str, Any],
    keywords_cfg: dict[str, Any] | None = None,
    flow_version: str = "v1",
    template_versions: dict[str, str] | None = None,
    required_capabilities: list[str] | None = None,
    fixtures_dir: str | Path | None = None,
    expected_jsonl_path: str | Path | None = None,
    local_config_example: dict[str, Any] | None = None,
    extra_src_files: dict[str, str] | None = None,
    readme_notes: str = "",
) -> dict[str, Any]:
    """Assemble a complete self-contained flow package directory and write manifest.json."""
    pkg = Path(dest_dir).resolve()
    if pkg.exists():
        shutil.rmtree(pkg)
    pkg.mkdir(parents=True, exist_ok=True)

    # 1. target.json & config/
    write_json(pkg / "target.json", target)
    write_json(pkg / "config" / "site.json", site_cfg)
    write_json(pkg / "config" / "dispatch.json", dispatch_cfg)
    write_json(
        pkg / "config" / "local.example.json",
        local_config_example
        or {
            "base_url_override": site_cfg.get("base_url", "http://127.0.0.1:18765"),
            "capabilities": required_capabilities or ["http"],
            "details_parallelism": dispatch_cfg.get("local_fallback", 1),
            "check_expected": True,
        },
    )

    # 2. rules/
    write_json(pkg / "rules" / "mapping.json", mapping_cfg)
    write_json(pkg / "rules" / "keywords.json", keywords_cfg or {"rule_version": "kw-v1", "terms": [], "fields": []})
    write_json(
        pkg / "rules" / "inspect" / "rules.json",
        {
            "version": "inspect-v1",
            "scope": target.get("scope", {}),
            "coverage": target.get("coverage", {}),
            "max_missing": target.get("max_missing", {}),
            "sample_ref": target.get("sample_ref"),
        },
    )

    # 3. src/ (self-contained stdlib runner + collect/clean snapshots)
    _copy_runner_runtime(pkg / "src")
    (pkg / "src" / "collect" / "README.md").parent.mkdir(parents=True, exist_ok=True)
    (pkg / "src" / "collect" / "README.md").write_text(
        f"# Collect snapshot for {target['source_id']} ({flow_version})\n", encoding="utf-8", newline="\n"
    )
    (pkg / "src" / "clean" / "README.md").parent.mkdir(parents=True, exist_ok=True)
    (pkg / "src" / "clean" / "README.md").write_text(
        f"# Clean snapshot for {target['source_id']} ({flow_version})\n", encoding="utf-8", newline="\n"
    )
    if extra_src_files:
        for rel, content in extra_src_files.items():
            f = pkg / "src" / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(content, encoding="utf-8", newline="\n")

    # 4. fixtures/
    (pkg / "fixtures").mkdir(parents=True, exist_ok=True)
    if fixtures_dir and Path(fixtures_dir).exists():
        for item in Path(fixtures_dir).iterdir():
            dst = pkg / "fixtures" / item.name
            if item.is_dir():
                shutil.copytree(item, dst)
            else:
                shutil.copy2(item, dst)
    if expected_jsonl_path and Path(expected_jsonl_path).exists():
        shutil.copy2(expected_jsonl_path, pkg / "fixtures" / "expected.jsonl")

    # 5. bin/, deps.lock, README.md
    bin_dir = pkg / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    sh_path = bin_dir / "flow"
    sh_path.write_text(BIN_FLOW_SH, encoding="utf-8", newline="\n")
    try:
        os.chmod(sh_path, os.stat(sh_path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass
    (bin_dir / "flow.cmd").write_text(BIN_FLOW_CMD, encoding="utf-8", newline="\r\n")

    (pkg / "deps.lock").write_text(
        "# Pure Python standard library runtime (>=3.10). No external packages required for L0/L1 HTTP flows.\n"
        "python>=3.10\n",
        encoding="utf-8",
        newline="\n",
    )
    (pkg / "README.md").write_text(
        f"# Flow Package: {target['source_id']} ({flow_version})\n\n"
        f"- Domain: `{target.get('domain', '')}`\n"
        f"- Target version: `{target.get('target_version', 1)}`\n"
        f"- Required capabilities: `{required_capabilities or ['http']}`\n\n"
        "## Standalone Usage\n\n"
        "```bash\n"
        "./bin/flow run --config config/local.example.json --output ./runs\n"
        "./bin/flow replay --input ./runs/<run_id> --output ./checks\n"
        "```\n\n"
        "Exit codes: `0` allow, `2` quality/assertion failed, `3` execution failed.\n"
        + (f"\n## Notes\n\n{readme_notes}\n" if readme_notes else ""),
        encoding="utf-8",
        newline="\n",
    )

    # 6. Compute SHA-256 checksums for all package files (excluding manifest.json itself)
    checksums: dict[str, str] = {}
    for p in sorted(pkg.rglob("*")):
        if p.is_file() and p.name != "manifest.json":
            rel = p.relative_to(pkg).as_posix()
            checksums[rel] = sha256_file(p)

    manifest = {
        "source_id": target["source_id"],
        "flow_version": flow_version,
        "target_version": target.get("target_version", 1),
        "runner_version": RUNNER_VERSION,
        "created_at": utc_now_iso(),
        "template_versions": template_versions or {},
        "entry": {
            "python_module": "runner.cli",
            "posix": "bin/flow",
            "windows": "bin/flow.cmd",
        },
        "required_capabilities": required_capabilities or ["http"],
        "checksums": checksums,
    }
    write_json(pkg / "manifest.json", manifest)
    return manifest


def verify_package_manifest(package_dir: str | Path) -> dict[str, Any]:
    pkg = Path(package_dir).resolve()
    manifest = read_json(pkg / "manifest.json")
    missing = []
    mismatched = []
    for rel, expected_sha in manifest.get("checksums", {}).items():
        fp = pkg / rel
        if not fp.exists():
            missing.append(rel)
        elif sha256_file(fp) != expected_sha:
            mismatched.append(rel)
    return {
        "valid": not missing and not mismatched,
        "missing": missing,
        "mismatched": mismatched,
        "file_count": len(manifest.get("checksums", {})),
    }


def export_package_zip(package_dir: str | Path, zip_path: str | Path) -> Path:
    pkg = Path(package_dir).resolve()
    out = Path(zip_path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(pkg.rglob("*")):
            if p.is_file():
                zf.write(p, arcname=p.relative_to(pkg).as_posix())
    return out
