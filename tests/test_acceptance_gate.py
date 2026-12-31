import json
import sys
import unittest
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import run_acceptance as gate


@pytest.mark.parametrize(
    ("scenario", "status"),
    [
        ("success", "PASS"),
        ("failure", "FAIL"),
        ("error", "ERROR"),
        ("skip", "SKIPPED"),
        ("stale", "NOT RUN"),
        ("unmapped", "PASS"),
        ("missing", "PASS"),
        ("empty", "NOT RUN"),
    ],
)
def test_acceptance_requires_positive_evidence(tmp_path, monkeypatch, scenario, status):
    class Synthetic(unittest.TestCase):
        def test_method(self):
            if scenario == "failure":
                self.fail()
            if scenario == "error":
                raise RuntimeError()
            if scenario == "skip":
                self.skipTest("unavailable")

    if scenario == "unmapped":
        Synthetic.test_extra = lambda self: None
    if scenario == "empty":
        del Synthetic.test_method

    monkeypatch.setattr(gate, "ROOT", tmp_path)
    monkeypatch.setattr(gate.suite_mod, "AcceptanceA01ToA20Test", Synthetic)
    method = "test_stale" if scenario == "stale" else "test_method"
    mapping = [(key, method) for key, _ in gate.CASE_MAP]
    if scenario == "missing":
        mapping.pop()
    monkeypatch.setattr(gate, "CASE_MAP", mapping)
    assert gate.main() == (0 if scenario == "success" else 1)
    report = json.loads((tmp_path / "data/acceptance_report.json").read_text(encoding="utf-8"))
    assert report["all_passed"] is (scenario == "success")
    assert {case["status"] for case in report["cases"]} == {status}
    assert report["cases"][0]["test_id"].endswith(f".Synthetic.{method}")
