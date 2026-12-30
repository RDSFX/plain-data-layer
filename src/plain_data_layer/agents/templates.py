"""Per-role basic & composite template library with catalog index and regression gating (A12, A13)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from ..runner.utils import read_json, utc_now_iso, write_json
from .config import SPECIALIST_ROLES
from .sandbox import SandboxPermissionError


class TemplateLibrary:
    """Manages agents/{role}/templates/{basic,composite}/<name>/v<N>/ and index.json."""

    def __init__(self, project_root: str | Path) -> None:
        self.root = Path(project_root).resolve()
        self.agents_dir = self.root / "agents"

    def _templates_root(self, role: str) -> Path:
        if role not in SPECIALIST_ROLES:
            raise ValueError(f"Role '{role}' does not have a specialist template library")
        return self.agents_dir / role / "templates"

    def rebuild_index(self, role: str) -> dict[str, Any]:
        troot = self._templates_root(role)
        troot.mkdir(parents=True, exist_ok=True)
        catalog: dict[str, list[dict[str, Any]]] = {"basic": [], "composite": []}

        for kind in ("basic", "composite"):
            kdir = troot / kind
            if not kdir.exists():
                continue
            for name_dir in sorted(p for p in kdir.iterdir() if p.is_dir()):
                versions = []
                for vdir in sorted(p for p in name_dir.iterdir() if p.is_dir() and p.name.startswith("v")):
                    readme = vdir / "README.md"
                    summary = ""
                    if readme.exists():
                        for line in readme.read_text(encoding="utf-8").splitlines():
                            s = line.strip()
                            if s and not s.startswith("#"):
                                summary = s
                                break
                    meta_path = vdir / "meta.json"
                    meta = read_json(meta_path) if meta_path.exists() else {}
                    versions.append(
                        {
                            "version": vdir.name,
                            "path": vdir.relative_to(self.root).as_posix(),
                            "summary": summary or meta.get("summary", ""),
                            "depends_on": meta.get("depends_on", []),
                            "last_test": meta.get("last_test"),
                        }
                    )
                if versions:
                    catalog[kind].append(
                        {
                            "name": name_dir.name,
                            "kind": kind,
                            "latest_version": versions[-1]["version"],
                            "versions": versions,
                        }
                    )

        index_data = {
            "role": role,
            "updated_at": utc_now_iso(),
            "basic": catalog["basic"],
            "composite": catalog["composite"],
        }
        write_json(troot / "index.json", index_data)
        return index_data

    def list_templates(self, role: str, kind: str | None = None, query: str = "") -> dict[str, Any]:
        troot = self._templates_root(role)
        idx_file = troot / "index.json"
        data = read_json(idx_file) if idx_file.exists() else self.rebuild_index(role)
        q = query.strip().lower()

        def _filter(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            if not q:
                return items
            out = []
            for it in items:
                hay = (it["name"] + " " + " ".join(v.get("summary", "") for v in it["versions"])).lower()
                if q in hay:
                    out.append(it)
            return out

        return {
            "role": role,
            "basic": _filter(data.get("basic", [])) if kind in (None, "basic") else [],
            "composite": _filter(data.get("composite", [])) if kind in (None, "composite") else [],
        }

    def run_template_tests(self, template_dir: str | Path) -> dict[str, Any]:
        """Run unit tests inside `<template_dir>/tests/` via Python unittest."""
        tdir = Path(template_dir).resolve()
        tests_dir = tdir / "tests"
        if not tests_dir.exists():
            return {"passed": False, "returncode": 1, "output": f"Missing tests/ directory in {tdir}"}

        env = dict(__import__("os").environ)
        py_paths = [str(tdir), str(self.root / "src"), str(self.root)]
        if env.get("PYTHONPATH"):
            py_paths.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = __import__("os").pathsep.join(py_paths)

        proc = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", str(tests_dir), "-p", "test_*.py", "-v"],
            cwd=str(tdir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=30,
        )
        return {
            "passed": proc.returncode == 0,
            "returncode": proc.returncode,
            "output": (proc.stdout + "\n" + proc.stderr).strip(),
        }

    def admit_template(
        self,
        role: str,
        *,
        kind: str,
        name: str,
        version: str,
        candidate_dir: str | Path,
        depends_on: list[str] | None = None,
        regression_sample_test: str | Path | None = None,
    ) -> dict[str, Any]:
        """Verify candidate template (and optional old-sample regression) and admit as immutable new version (A12, A13)."""
        if role not in SPECIALIST_ROLES:
            raise SandboxPermissionError(f"Role '{role}' cannot admit templates.")
        if kind not in ("basic", "composite"):
            raise ValueError("kind must be 'basic' or 'composite'")
        if not version.startswith("v"):
            raise ValueError("version must start with 'v' (e.g. v1, v2)")

        cand = Path(candidate_dir).resolve()
        for req in ("README.md", "main.py", "tests"):
            if not (cand / req).exists():
                return {"admitted": False, "reason": f"Candidate missing required item: {req}"}

        target_dir = self._templates_root(role) / kind / name / version
        if target_dir.exists():
            raise SandboxPermissionError(
                f"Cannot overwrite existing template version {role}/{kind}/{name}/{version}; publish a new version instead."
            )

        # 1. Run candidate's own tests
        own_test = self.run_template_tests(cand)
        if not own_test["passed"]:
            return {
                "admitted": False,
                "reason": "Candidate unit tests failed; candidate remains in workdir.",
                "own_test": own_test,
            }

        # 2. Run regression against previous version's tests (if updating an existing template)
        regression_results: list[dict[str, Any]] = []
        name_root = self._templates_root(role) / kind / name
        if name_root.exists():
            for old_v in sorted(p for p in name_root.iterdir() if p.is_dir() and p.name.startswith("v")):
                old_tests = old_v / "tests"
                if old_tests.exists():
                    env = dict(__import__("os").environ)
                    env["PYTHONPATH"] = __import__("os").pathsep.join([str(cand), str(self.root / "src"), str(self.root)])
                    proc = subprocess.run(
                        [sys.executable, "-m", "unittest", "discover", "-s", str(old_tests), "-p", "test_*.py", "-v"],
                        cwd=str(cand),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=env,
                        timeout=30,
                    )
                    res = {
                        "against_version": old_v.name,
                        "passed": proc.returncode == 0,
                        "output": (proc.stdout + "\n" + proc.stderr).strip(),
                    }
                    regression_results.append(res)
                    if not res["passed"]:
                        return {
                            "admitted": False,
                            "reason": f"Regression against {name}/{old_v.name} failed; existing version preserved.",
                            "own_test": own_test,
                            "regression": regression_results,
                        }

        if regression_sample_test:
            reg_script = Path(regression_sample_test).resolve()
            env = dict(__import__("os").environ)
            env["PYTHONPATH"] = __import__("os").pathsep.join([str(cand), str(self.root / "src"), str(self.root)])
            proc = subprocess.run(
                [sys.executable, str(reg_script)],
                cwd=str(cand),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=30,
            )
            if proc.returncode != 0:
                return {
                    "admitted": False,
                    "reason": "Old-sample regression script failed; existing version preserved.",
                    "own_test": own_test,
                    "regression_output": (proc.stdout + "\n" + proc.stderr).strip(),
                }

        # 3. Copy into immutable version directory & update index
        shutil.copytree(cand, target_dir)
        write_json(
            target_dir / "meta.json",
            {
                "role": role,
                "kind": kind,
                "name": name,
                "version": version,
                "depends_on": depends_on or [],
                "admitted_at": utc_now_iso(),
                "last_test": {"passed": True, "at": utc_now_iso()},
            },
        )
        self.rebuild_index(role)
        return {
            "admitted": True,
            "template_ref": f"{role}/{kind}/{name}/{version}",
            "path": str(target_dir),
            "own_test": own_test,
            "regression": regression_results,
        }
