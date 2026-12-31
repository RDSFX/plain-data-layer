"""Execute the A01-A20 acceptance suite and generate a structured evidence report."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from plain_data_layer.runner.utils import utc_now_iso, write_json
import test_acceptance_a01_a20 as suite_mod

CASE_MAP = [
    ("A01", "test_A01_dual_entry_without_model_or_controller"),
    ("A02", "test_A02_repeatable_non_overwriting_dual_entry"),
    ("A03", "test_A03_target_equivalence_and_llm_config_validation"),
    ("A04", "test_A04_sandbox_boundaries_and_decision_dispatch_separation"),
    ("A05", "test_A05_page_vs_cursor_and_duplicate_cursor_stop"),
    ("A06", "test_A06_concurrency_missing_id_rejected_and_timeout_retry"),
    ("A07", "test_A07_and_A20_wrong_mapping_and_offline_replay_recovery"),
    ("A08", "test_A08_and_A19_news_window_sliding_and_malformed_page2"),
    ("A09", "test_A09_and_A10_manual_revision_and_version_switch_rollback"),
    ("A10", "test_A09_and_A10_manual_revision_and_version_switch_rollback"),
    ("A11", "test_A11_evidence_based_triage"),
    ("A12", "test_A12_and_A13_template_reuse_and_regression_isolation"),
    ("A13", "test_A12_and_A13_template_reuse_and_regression_isolation"),
    ("A14", "test_A14_probe_degradation_L0_and_detail_L3_only"),
    ("A15", "test_A15_composite_reuse_and_duplicate_first_page_guard"),
    ("A16", "test_A16_prompt_version_pinning_and_designer_authority"),
    ("A17", "test_A17_idempotent_expand_and_multi_parent_D02"),
    ("A18", "test_A18a_and_A18b_raw_vs_clean_alignment"),
    ("A19", "test_A08_and_A19_news_window_sliding_and_malformed_page2"),
    ("A20", "test_A07_and_A20_wrong_mapping_and_offline_replay_recovery"),
    ("API_SMOKE", "test_platform_http_api_and_ui_smoke"),
]


REQUIRED_CASES = {f"A{i:02}" for i in range(1, 21)} | {"API_SMOKE"}


class EvidenceResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.outcomes: dict[str, str] = {}

    def addSuccess(self, test):
        super().addSuccess(test)
        self.outcomes[test.id()] = "PASS"

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.outcomes[test.id()] = "FAIL"

    def addError(self, test, err):
        super().addError(test, err)
        self.outcomes[test.id()] = "ERROR"

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.outcomes[test.id()] = "SKIPPED"

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            self.outcomes[test.id()] = "FAIL" if issubclass(err[0], test.failureException) else "ERROR"


def main() -> int:
    test_class = suite_mod.AcceptanceA01ToA20Test
    suite = unittest.TestLoader().loadTestsFromTestCase(test_class)
    result = unittest.TextTestRunner(verbosity=2, resultclass=EvidenceResult).run(suite)

    cases = []
    for case_id, method in CASE_MAP:
        test_id = f"{test_class.__module__}.{test_class.__qualname__}.{method}"
        cases.append({
            "case": case_id,
            "test_method": method,
            "test_id": test_id,
            "status": result.outcomes.get(test_id, "NOT RUN"),
        })

    expected_ids = {case["test_id"] for case in cases}
    passed = sum(case["status"] == "PASS" for case in cases)
    missing = REQUIRED_CASES - {case["case"] for case in cases}
    all_passed = (
        result.wasSuccessful()
        and not missing
        and passed == len(cases) == len(REQUIRED_CASES)
        and result.testsRun == len(expected_ids)
        and expected_ids == result.outcomes.keys()
        and not result.skipped
        and not result.expectedFailures
    )
    summary = {
        "all_passed": all_passed,
        "total_tests_run": result.testsRun,
        "passed_cases": passed,
        "total_cases": len(cases),
        "missing_cases": sorted(missing),
        "unmapped_tests": sorted(result.outcomes.keys() - expected_ids),
    }
    report = {
        "generated_at": utc_now_iso(),
        **summary,
        "failures": len(result.failures),
        "errors": len(result.errors),
        "skipped": len(result.skipped),
        "cases": cases,
    }
    out_file = ROOT / "data" / "acceptance_report.json"
    write_json(out_file, report)
    print(f"\nAcceptance report written to: {out_file}")
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())
