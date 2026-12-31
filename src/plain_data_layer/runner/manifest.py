"""Self-contained package checks shared by the platform and exported Runner."""

from __future__ import annotations

import ntpath
import re
import stat
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Any

from .utils import read_json, sha256_file

_REQUIRED = {
    "target.json",
    "rules/mapping.json",
    "rules/keywords.json",
    "rules/inspect/rules.json",
    "config/site.json",
    "config/dispatch.json",
    "config/local.example.json",
    "bin/flow",
    "bin/flow.cmd",
    "deps.lock",
    *(
        f"src/runner/{name}.py"
        for name in (
            "__init__",
            "engine",
            "cli",
            "utils",
            "collect",
            "clean",
            "inspect",
            "diagnostics",
        )
    ),
}


def check_component(name: str) -> None:
    if (
        not isinstance(name, str)
        or not name.strip()
        or name.endswith((".", " "))
        or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
        or (ntpath.isreserved(name) if hasattr(ntpath, "isreserved") else PureWindowsPath(name).is_reserved())
    ):
        raise ValueError(f"Unsafe package path component: {name!r}")


def check_relative(path: str) -> None:
    if not isinstance(path, str):
        raise ValueError("Expected relative path")
    for part in path.split("/"):
        check_component(part)


def _inventory(directory: Path):
    info = directory.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Link in package: {directory.name}")
    if stat.S_ISREG(info.st_mode):
        yield directory
    elif stat.S_ISDIR(info.st_mode):
        for child in directory.iterdir():
            check_component(child.name)
            yield from _inventory(child)
    else:
        raise ValueError(f"Unsupported file: {directory.name}")


def _validate_schema(manifest: dict[str, Any]) -> dict[str, str]:
    if not isinstance(manifest, dict):
        raise ValueError("Expected a manifest object")
    for field in ("source_id", "flow_version"):
        check_component(manifest.get(field))
    for field in ("runner_version", "created_at"):
        if not isinstance(manifest.get(field), str) or not manifest[field].strip():
            raise ValueError(f"Invalid {field}")
    if not re.fullmatch(r"\d+\.\d+\.\d+", manifest["runner_version"]):
        raise ValueError("Invalid runner_version")
    if datetime.fromisoformat(manifest["created_at"].replace("Z", "+00:00")).tzinfo is None:
        raise ValueError("Invalid created_at")
    caps = manifest.get("required_capabilities")
    if not isinstance(caps, list) or not caps or not all(isinstance(c, str) and c.strip() for c in caps):
        raise ValueError("Invalid required_capabilities")
    versions = manifest.get("template_versions")
    if not isinstance(versions, dict) or not all(isinstance(v, str) and v.strip() for v in versions.values()):
        raise ValueError("Invalid template_versions")
    if type(manifest.get("target_version")) is not int or manifest["target_version"] < 1:
        raise ValueError("Invalid target_version")
    if manifest.get("entry") != {"python_module": "runner.cli", "posix": "bin/flow", "windows": "bin/flow.cmd"}:
        raise ValueError("Invalid entry")
    hashes = manifest.get("checksums")
    if not isinstance(hashes, dict) or not hashes:
        raise ValueError("Missing checksums")
    for name, digest in hashes.items():
        check_relative(name)
        if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError(f"Invalid checksum: {name}")
    return hashes


def _verify(package_dir: str | Path) -> tuple[dict[str, Any], dict[str, Any]]:
    pkg = Path(package_dir)
    result = {"valid": False, "missing": [], "mismatched": [], "unexpected": [], "file_count": 0}
    try:
        # Only open files discovered by walking the package, never a path supplied by the manifest.
        files = {file.relative_to(pkg).as_posix(): file for file in _inventory(pkg)}
        if "manifest.json" not in files:
            raise ValueError("Missing manifest.json")
        manifest = read_json(files.pop("manifest.json"))
        hashes = _validate_schema(manifest)
        required = _REQUIRED.copy()
        if manifest["runner_version"] != "0.5.0":
            required.update(
                f"src/runner/{name}.py"
                for name in (
                    "manifest",
                    "cdp_downgrade",
                    "cdp_js_trace",
                    "cdp_mapping",
                    "cdp_runtime",
                    "collect_http",
                    "crypto_decrypt",
                    "pagination_scheduler",
                )
            )
        result.update(
            file_count=len(hashes),
            missing=sorted((required - hashes.keys()) | (hashes.keys() - files.keys())),
            unexpected=sorted(files.keys() - hashes.keys()),
            mismatched=sorted(
                name for name in hashes.keys() & files.keys() if sha256_file(files[name]) != hashes[name]
            ),
        )
        if result["missing"] or result["unexpected"] or result["mismatched"]:
            return result, {}
        target = read_json(files["target.json"])
        if (
            not isinstance(target, dict)
            or target.get("source_id") != manifest["source_id"]
            or target.get("target_version", 1) != manifest["target_version"]
            or target.get("flow_version", manifest["flow_version"]) != manifest["flow_version"]
        ):
            raise ValueError("Package target does not match manifest")
        if target.get("sample_ref"):
            check_relative(target["sample_ref"])
        result["valid"] = True
    except (ValueError, OSError, KeyError) as exc:
        result["error"] = str(exc)
        return result, {}
    return result, manifest


def verify_package_manifest(package_dir: str | Path) -> dict[str, Any]:
    return _verify(package_dir)[0]


def require_valid_package(package_dir: str | Path) -> dict[str, Any]:
    report, manifest = _verify(package_dir)
    if not report["valid"]:
        raise ValueError(f"Invalid package manifest: {report}")
    return manifest
