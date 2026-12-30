"""Comprehensive automated acceptance test suite covering A01 through A20 (B1-B5)."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.agents.config import AGENT_ROLES, SPECIALIST_ROLES, validate_llm_config
from plain_data_layer.agents.prompts import PromptManager
from plain_data_layer.agents.runtime import CollaborativeOrchestrator
from plain_data_layer.agents.sandbox import Sandbox, SandboxPermissionError
from plain_data_layer.agents.target import normalize_target
from plain_data_layer.agents.templates import TemplateLibrary
from plain_data_layer.platform.server import create_server
from plain_data_layer.platform.service import PlatformService
from plain_data_layer.runner.collect import TaskLedger, parse_list_response, seed_tasks
from plain_data_layer.runner.engine import replay, run
from plain_data_layer.runner.packager import build_package, verify_package_manifest
from plain_data_layer.runner.utils import read_json, read_jsonl
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package, build_demo_news_package

FIXTURES_ROOT = ROOT / "docs" / "design" / "Agent协作采集_B阶段开发交接包_v0.5" / "fixtures"
HANDOFF_AGENTS = ROOT / "docs" / "design" / "Agent协作采集_B阶段开发交接包_v0.5" / "agents"


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class AcceptanceA01ToA20Test(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pdl_test_")
        self.tmp = Path(self._tmp.name)
        self.data_dir = self.tmp / "data"
        self.service = PlatformService(ROOT, data_dir=self.data_dir)
        self.orch = CollaborativeOrchestrator(self.service)
        self.srv = FixtureMockServer(FIXTURES_ROOT)
        self.base_url = self.srv.start()

    def tearDown(self) -> None:
        self.srv.stop()
        self._tmp.cleanup()

    def _build_jobs_pkg(self, name: str = "jobs_v1", **kwargs) -> Path:
        pkg = self.tmp / name
        build_demo_jobs_package(pkg, base_url=self.base_url, fixtures_root=FIXTURES_ROOT, **kwargs)
        return pkg

    def _build_news_pkg(self, name: str = "news_v1", **kwargs) -> Path:
        pkg = self.tmp / name
        build_demo_news_package(pkg, base_url=self.base_url, fixtures_root=FIXTURES_ROOT, **kwargs)
        return pkg

    # ==================== B1: A01, A02 ====================
    def test_A01_dual_entry_without_model_or_controller(self) -> None:
        pkg = self._build_jobs_pkg()
        self.assertTrue(verify_package_manifest(pkg)["valid"])

        report = self.service.dual_entry_verify(
            pkg,
            {
                "base_url_override": self.base_url,
                "capabilities": ["http"],
                "reset_mock_server": True,
                "details_parallelism": 2,
                "check_expected": True,
            },
            repeat=1,
        )
        self.assertTrue(report["passed"], report)
        self.assertTrue(report["zero_model_calls"])
        self.assertTrue(report["consistent_across_entries"])
        self.assertEqual(report["unique_records"], 3)

        # Verify exact assertions.json match
        assertions = read_json(FIXTURES_ROOT / "jobs" / "assertions.json")
        self.service.register_package_version(pkg, activate=True)
        b = self.service.run_source(
            "demo_jobs",
            run_cfg={"base_url_override": self.base_url, "reset_mock_server": True, "details_parallelism": 2},
        )
        bdir = Path(b["batch_dir"])
        q = read_json(bdir / "quality.json")
        clean = read_jsonl(bdir / "clean.jsonl")
        self.assertEqual(q["exit_code"], assertions["exit_code"])
        self.assertEqual(q["raw_list_rows"], assertions["raw_list_rows"])
        self.assertEqual(q["duplicate_list_rows"], assertions["duplicate_list_rows"])
        self.assertEqual(q["unique_records"], assertions["unique_jobs"])
        self.assertEqual(q["logical_tasks"], assertions["logical_tasks"])
        self.assertEqual(q["attempts"], assertions["attempts"])
        self.assertEqual(q["successes"], assertions["successes"])
        self.assertEqual(q["recovered_timeouts"], assertions["recovered_timeouts"])
        self.assertEqual(q["gap"], assertions["gap"])
        self.assertEqual(sorted(q["edges"]), sorted(assertions["edges"]))
        j02 = next(r for r in clean if r["job_id"] == "J02")
        self.assertEqual(j02["raw_refs"], assertions["evidence_J02"])
        self.assertEqual(q["keyword_hits"][0]["id"], "J02")
        self.assertEqual(q["keyword_hits"][0]["keyword"], "SQL")
        self.assertEqual(q["keyword_hits"][0]["fragment"], "熟悉 SQL")

    def test_A02_repeatable_non_overwriting_dual_entry(self) -> None:
        pkg = self._build_jobs_pkg()
        report = self.service.dual_entry_verify(
            pkg,
            {
                "base_url_override": self.base_url,
                "capabilities": ["http"],
                "reset_mock_server": True,
                "details_parallelism": 2,
                "check_expected": True,
            },
            repeat=2,
        )
        self.assertTrue(report["passed"], report)
        self.assertTrue(report["unique_run_dirs"])
        self.assertEqual(len(report["platform_run_ids"]), 2)
        self.assertEqual(len(report["cli_run_ids"]), 2)
        self.assertTrue(report["consistent_across_entries"])

    # ==================== B2: A03, A04, A11, A12, A13, A16 ====================
    def test_A03_target_equivalence_and_llm_config_validation(self) -> None:
        nl = normalize_target(
            url="https://jobs.example.org/open",
            goal_text="采集该公司全部在招职位，每个岗位一条，需要职位名、工作地点和任职要求。",
            constraints={"max_missing_require": 0.05},
            domains_dir=ROOT / "config" / "domains",
        )["target"]
        st = normalize_target(
            url="https://jobs.example.org/open",
            goal_text="全部在招职位",
            structured_sample={"job_id": "J01", "title": "数据工程师", "cities": ["上海"], "require": "掌握 Python"},
            constraints={"max_missing_require": 0.05},
            domains_dir=ROOT / "config" / "domains",
        )["target"]
        self.assertEqual(nl, st)

        # Delete required field for a specific role -> names role & field; published package unaffected
        valid_cfg = {
            "agents": {
                r: {"base_url": "https://api.example.com/v1", "api_key": "sk-test-12345678", "model": "gpt-4.1"}
                for r in AGENT_ROLES
            }
        }
        self.assertTrue(validate_llm_config(valid_cfg)["valid"])
        valid_cfg["agents"]["probe"]["api_key"] = ""
        valid_cfg["agents"]["clean"]["model"] = ""
        res = validate_llm_config(valid_cfg)
        self.assertFalse(res["valid"])
        pairs = {(e["role"], e["field"]) for e in res["errors"]}
        self.assertIn(("probe", "api_key"), pairs)
        self.assertIn(("clean", "model"), pairs)

        # Published package still runs cleanly despite missing LLM config!
        pkg = self._build_jobs_pkg()
        self.service.register_package_version(pkg, activate=True)
        run_res = self.service.run_source(
            "demo_jobs",
            run_cfg={"base_url_override": self.base_url, "reset_mock_server": True},
        )
        self.assertEqual(run_res["exit_code"], 0)
        self.assertEqual(run_res["model_calls"], 0)

    def test_A04_sandbox_boundaries_and_decision_dispatch_separation(self) -> None:
        sb = Sandbox(ROOT)
        wb = self.service.workbench
        sess = wb.create_session(title="A04 test", target={"source_id": "demo_jobs", "domain": "recruitment", "target_version": 1})
        sid = sess["session_id"]
        tkt = wb.dispatch_ticket(sid, actor_role="controller", target_role="probe", purpose="探测首页")

        # 1. Specialist out-of-bounds writes rejected
        with self.assertRaises(SandboxPermissionError):
            sb.check_write("probe", ROOT / "agents" / "build" / "work" / "hack.txt", ticket_id=tkt["ticket_id"])
        with self.assertRaises(SandboxPermissionError):
            sb.check_write("probe", ROOT / "agents" / "probe" / "system_prompt.md", ticket_id=tkt["ticket_id"])
        with self.assertRaises(SandboxPermissionError):
            sb.check_write("probe", ROOT / "packages" / "samples" / "demo_jobs_v1" / "target.json", ticket_id=tkt["ticket_id"])

        # 2. Specialist direct dispatch rejected
        with self.assertRaises(SandboxPermissionError):
            wb.dispatch_ticket(sid, actor_role="probe", target_role="build", purpose="越权直接派单")

        # 3. Saving decision containing "建议返工" / "通过" MUST NOT auto-dispatch!
        before_tickets = len(wb.get_session_detail(sid)["dispatches"])
        dec = wb.record_decision(
            sid,
            role="probe",
            ticket_id=tkt["ticket_id"],
            decision="建议返工，通过后请立即发布。",
            basis="测试保存判断正文不会触发自动派单。",
        )
        self.assertEqual(set(dec["body"].keys()), {"decision", "basis"})
        after_tickets = len(wb.get_session_detail(sid)["dispatches"])
        self.assertEqual(before_tickets, after_tickets)

    def test_A11_evidence_based_triage(self) -> None:
        pkg = self._build_jobs_pkg()
        self.service.register_package_version(pkg, activate=True)

        # Case A: raw value exists ("熟悉 SQL"), clean mapping wrong -> clean + inspect only (not all 6)
        b_a = self.service.run_source(
            "demo_jobs",
            run_cfg={"base_url_override": self.base_url, "reset_mock_server": True},
            clean_overrides={"per_id_field_overrides": {"J02": {"require": {"source": "detail", "path": "qualifications"}}}},
        )
        self.assertEqual(b_a["exit_code"], 2)
        res_a = self.orch.triage_missing_field_alert(source_id="demo_jobs", batch_id=b_a["run_id"])
        self.assertEqual(res_a["diagnosis"], "clean_mapping_defect")
        self.assertEqual(res_a["dispatched_roles"], ["clean", "inspect"])
        self.assertLess(len(res_a["dispatched_roles"]), 6)

        # Case B: raw D02.requirement is empty -> source_empty; clean NOT dispatched to fabricate!
        self.srv.set_variant("A11_empty_req")
        b_b = self.service.run_source(
            "demo_jobs",
            run_cfg={"base_url_override": self.base_url, "reset_mock_server": True},
        )
        q_b = read_json(Path(b_b["batch_dir"]) / "quality.json")
        self.assertEqual(b_b["exit_code"], 2)
        self.assertEqual(q_b["source_missing"], ["J02.requirement"])
        res_b = self.orch.triage_missing_field_alert(source_id="demo_jobs", batch_id=b_b["run_id"])
        self.assertEqual(res_b["diagnosis"], "source_empty")
        self.assertNotIn("clean", res_b["dispatched_roles"])

    def test_A12_and_A13_template_reuse_and_regression_isolation(self) -> None:
        # Use an isolated copy of project root so repo templates stay clean
        iso_root = self.tmp / "iso_repo"
        shutil.copytree(ROOT / "agents", iso_root / "agents")
        lib = TemplateLibrary(iso_root)

        # A12: Admit a new basic template for Site A
        cand_v1 = iso_root / "agents" / "probe" / "work" / "tkt_a12" / "cand_v1"
        (cand_v1 / "tests").mkdir(parents=True)
        (cand_v1 / "README.md").write_text("# json_pick (v1)\n\n按配置字段名提取记录列表。\n", encoding="utf-8")
        (cand_v1 / "main.py").write_text(
            "def pick_items(payload, key):\n    return [row[key] for row in payload.get('items', [])]\n",
            encoding="utf-8",
        )
        (cand_v1 / "tests" / "test_main.py").write_text(
            "import unittest\nfrom main import pick_items\n"
            "class T(unittest.TestCase):\n"
            "  def test_site_a(self):\n"
            "    self.assertEqual(pick_items({'items': [{'id': 'A1'}]}, 'id'), ['A1'])\n",
            encoding="utf-8",
        )
        admit1 = lib.admit_template("probe", kind="basic", name="json_pick", version="v1", candidate_dir=cand_v1)
        self.assertTrue(admit1["admitted"], admit1)

        # Fresh session with ZERO history discovers template via catalog and reuses on Site B with param change only
        found = lib.list_templates("probe", kind="basic", query="json_pick")
        self.assertEqual(len(found["basic"]), 1)
        self.assertEqual(found["basic"][0]["latest_version"], "v1")
        mod_v1 = _load_module(iso_root / found["basic"][0]["versions"][0]["path"] / "main.py", "json_pick_v1")
        self.assertEqual(mod_v1.pick_items({"items": [{"code": "B1"}, {"code": "B2"}]}, "code"), ["B1", "B2"])

        # A13: Candidate v2 breaks v1 old-sample regression -> rejected, v1 still works!
        cand_bad = iso_root / "agents" / "probe" / "work" / "tkt_a13_bad" / "cand_v2"
        (cand_bad / "tests").mkdir(parents=True)
        (cand_bad / "README.md").write_text("# json_pick (v2 broken)\n\nBroken version.\n", encoding="utf-8")
        (cand_bad / "main.py").write_text(
            "def pick_items(payload, key):\n    return []  # breaks old behavior\n",
            encoding="utf-8",
        )
        (cand_bad / "tests" / "test_main.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n  def test_self(self): self.assertTrue(True)\n",
            encoding="utf-8",
        )
        admit_bad = lib.admit_template("probe", kind="basic", name="json_pick", version="v2", candidate_dir=cand_bad)
        self.assertFalse(admit_bad["admitted"])
        self.assertFalse((iso_root / "agents" / "probe" / "templates" / "basic" / "json_pick" / "v2").exists())
        # Old v1 unaffected
        self.assertEqual(mod_v1.pick_items({"items": [{"id": "A1"}]}, "id"), ["A1"])

        # Overwriting v1 directly is forbidden
        with self.assertRaises(SandboxPermissionError):
            lib.admit_template("probe", kind="basic", name="json_pick", version="v1", candidate_dir=cand_v1)

        # Valid v2 passes regression -> admitted as v2 alongside v1; already delivered package keeps v1 copy
        cand_good = iso_root / "agents" / "probe" / "work" / "tkt_a13_good" / "cand_v2"
        (cand_good / "tests").mkdir(parents=True)
        (cand_good / "README.md").write_text("# json_pick (v2)\n\n向后兼容增强版。\n", encoding="utf-8")
        (cand_good / "main.py").write_text(
            "def pick_items(payload, key, container='items'):\n    return [row[key] for row in payload.get(container, [])]\n",
            encoding="utf-8",
        )
        (cand_good / "tests" / "test_main.py").write_text(
            "import unittest\nfrom main import pick_items\n"
            "class T(unittest.TestCase):\n"
            "  def test_v2(self):\n"
            "    self.assertEqual(pick_items({'rows': [{'k': 'X'}]}, 'k', 'rows'), ['X'])\n",
            encoding="utf-8",
        )
        admit_good = lib.admit_template("probe", kind="basic", name="json_pick", version="v2", candidate_dir=cand_good)
        self.assertTrue(admit_good["admitted"], admit_good)
        self.assertTrue((iso_root / "agents" / "probe" / "templates" / "basic" / "json_pick" / "v1").exists())
        self.assertTrue((iso_root / "agents" / "probe" / "templates" / "basic" / "json_pick" / "v2").exists())

    def test_A16_prompt_version_pinning_and_designer_authority(self) -> None:
        iso_root = self.tmp / "iso_prompts"
        pm = PromptManager(iso_root)
        pm.bootstrap_from_handoff(HANDOFF_AGENTS)
        iso_svc = PlatformService(iso_root, data_dir=self.tmp / "iso_data")
        wb = iso_svc.workbench
        sess = wb.create_session(title="A16", target={"source_id": "demo_jobs", "domain": "recruitment", "target_version": 1})
        sid = sess["session_id"]

        # Dispatch all 6 specialist roles on v1
        tickets = {}
        for role in SPECIALIST_ROLES:
            tickets[role] = wb.dispatch_ticket(sid, actor_role="controller", target_role=role, purpose=f"测试 {role}")
            self.assertEqual(tickets[role]["prompt_version"], "v1")

        # Specialist or controller attempting to edit prompt is rejected
        with self.assertRaises(SandboxPermissionError):
            pm.save_and_enable_prompt("probe", "# tampered", actor_role="probe")
        with self.assertRaises(SandboxPermissionError):
            pm.save_and_enable_prompt("probe", "# tampered", actor_role="controller")

        # Designer saves & enables v2
        old_text = pm.get_active_prompt("probe")["content"]
        v2_info = pm.save_and_enable_prompt("probe", old_text + "\n\n# Designer v2 note\n", actor_role="designer", enable=True)
        self.assertEqual(v2_info["active_version"], "v2")

        # In-flight ticket stays pinned to v1; new ticket uses v2!
        ver_old, text_old = wb.get_ticket_prompt("probe", tickets["probe"]["ticket_id"])
        self.assertEqual(ver_old, "v1")
        self.assertNotIn("Designer v2 note", text_old)

        new_tkt = wb.dispatch_ticket(sid, actor_role="controller", target_role="probe", purpose="新版工单")
        ver_new, text_new = wb.get_ticket_prompt("probe", new_tkt["ticket_id"])
        self.assertEqual(ver_new, "v2")
        self.assertIn("Designer v2 note", text_new)

    # ==================== B3: A05, A06, A14, A15, A17 ====================
    def test_A05_page_vs_cursor_and_duplicate_cursor_stop(self) -> None:
        # 1. Independent page mode runs concurrently
        target = read_json(FIXTURES_ROOT / "jobs" / "target.json")
        page_pkg = self.tmp / "jobs_page_mode"
        build_package(
            page_pkg,
            target=target,
            site_cfg={
                "base_url": self.base_url,
                "first_page_format": "json",
                "page_endpoint": "/api/pages",
                "page_param": "page",
                "detail_endpoint": "/api/detail/{id}",
                "items_path": "items",
                "total_path": "total",
                "item_id_field": "id",
                "details_required": True,
                "detail_task_prefix": "D",
                "pagination": {"mode": "page", "pages": [1, 2]},
                "retry_timeout": 1,
            },
            dispatch_cfg={"list_mode": "parallel", "list_parallelism": 2, "details_parallelism": 2, "local_fallback": 1},
            mapping_cfg={
                "rule_version": "m1",
                "fields": {
                    "job_id": {"source": "list", "path": "id"},
                    "title": {"source": "list", "path": "name"},
                    "cities": {"source": "list", "path": "city"},
                    "require": {"source": "detail", "path": "requirement"},
                },
            },
            keywords_cfg={"rule_version": "k1", "terms": ["SQL"], "fields": ["require"]},
            expected_jsonl_path=FIXTURES_ROOT / "jobs" / "expected.jsonl",
        )
        r_page = run(
            page_pkg,
            {"base_url_override": self.base_url, "nodes": ["n1", "n2"], "list_parallelism": 2, "reset_mock_server": True},
            self.tmp / "out_page",
        )
        self.assertEqual(r_page["exit_code"], 0)
        self.assertEqual(r_page["actual_dispatch"]["list_parallelism"], 2)

        # 2. Cursor mode with duplicate cursor (A05 variant) -> bounded stop, exit_code == 3
        self.srv.set_variant("A05_dup_cursor")
        cursor_pkg = self._build_jobs_pkg("jobs_cursor_a05")
        r_dup = run(
            cursor_pkg,
            {"base_url_override": self.base_url, "reset_mock_server": True},
            self.tmp / "out_dup",
        )
        q_dup = read_json(Path(r_dup["batch_dir"]) / "quality.json")
        self.assertEqual(r_dup["exit_code"], 3)
        self.assertIn("游标重复", q_dup["reasons"][0])

    def test_A06_concurrency_missing_id_rejected_and_timeout_retry(self) -> None:
        mod = _load_module(ROOT / "agents/schedule/templates/composite/compare_dispatch/v1/main.py", "compare_dispatch_a06")
        trials = read_json(FIXTURES_ROOT / "jobs" / "dispatch_trials.json")["runs"]
        sel = mod.select_dispatch(trials)
        self.assertEqual(sel["selected"]["details_parallelism"], 2)
        ev4 = next(e for e in sel["evaluations"] if e["details_parallelism"] == 4)
        self.assertFalse(ev4["eligible"])
        self.assertEqual(ev4["missing_detail"], ["J03"])

        # Real execution of D02 timeout retry -> 2 attempts preserved, J02 stored once
        pkg = self._build_jobs_pkg("jobs_a06")
        r = run(pkg, {"base_url_override": self.base_url, "details_parallelism": 2, "reset_mock_server": True}, self.tmp / "out_a06")
        bdir = Path(r["batch_dir"])
        attempts = [a for a in read_jsonl(bdir / "attempts.jsonl") if a["task_id"] == "D02"]
        clean = [c for c in read_jsonl(bdir / "clean.jsonl") if c["job_id"] == "J02"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0]["status"], "timeout")
        self.assertEqual(attempts[1]["status"], "ok")
        self.assertEqual(len(clean), 1)

    def test_A14_probe_degradation_L0_and_detail_L3_only(self) -> None:
        wb = self.service.workbench
        sess = wb.create_session(title="A14", target={"source_id": "demo_jobs", "domain": "recruitment", "target_version": 1})
        sid = sess["session_id"]

        # 1. Normal: detects false page=2, selects L0 without browser
        t1 = wb.dispatch_ticket(sid, actor_role="controller", target_role="probe", purpose="A14 L0")
        r1 = self.orch.run_probe_ticket(sid, t1, base_url=self.base_url)
        self.assertTrue(r1["plan"]["false_page2_detected"])
        self.assertEqual(r1["plan"]["runtime_levels"], {"list": "L0", "detail": "L0"})
        self.assertEqual(r1["plan"]["required_capabilities"], ["http"])

        # 2. Detail requires headed CDP: list stays L0, ONLY detail upgrades to L3 (or reports limitation if unavailable)
        self.srv.set_variant("A14_headed_detail")
        t2 = wb.dispatch_ticket(sid, actor_role="controller", target_role="probe", purpose="A14 L3 available")
        r2 = self.orch.run_probe_ticket(sid, t2, base_url=self.base_url, has_headed_cdp=True)
        self.assertEqual(r2["plan"]["runtime_levels"], {"list": "L0", "detail": "L3"})
        self.assertEqual(r2["plan"]["required_capabilities"], ["http", "headed_cdp"])

        t3 = wb.dispatch_ticket(sid, actor_role="controller", target_role="probe", purpose="A14 L3 unavailable")
        r3 = self.orch.run_probe_ticket(sid, t3, base_url=self.base_url, has_headed_cdp=False)
        self.assertEqual(r3["plan"]["runtime_levels"]["list"], "L0")
        self.assertTrue(len(r3["plan"]["unresolved_limitations"]) > 0)

        # Also verify capability pre-flight check fails BEFORE sending requests when headed_cdp missing
        pkg_l3 = self._build_jobs_pkg("jobs_l3", required_capabilities=["http", "headed_cdp"])
        res_fail = run(pkg_l3, {"base_url_override": self.base_url, "capabilities": ["http"]}, self.tmp / "out_l3_fail")
        self.assertEqual(res_fail["exit_code"], 3)
        self.assertEqual(res_fail["site_requests"], 0)

    def test_A15_composite_reuse_and_duplicate_first_page_guard(self) -> None:
        mod = _load_module(ROOT / "agents/probe/templates/composite/jobs_cursor/v1/main.py", "jobs_cursor_a15")
        r_site2 = mod.probe_jobs_cursor(
            {
                "start_url": self.base_url + "/site2/open",
                "selector": "script#positions",
                "list_url": self.base_url + "/site2/api/list",
                "cursor_param": "token",
                "items_path": "data.records",
                "id_field": "code",
                "has_next_path": "data.more",
                "next_path": "data.next_token",
            }
        )
        self.assertTrue(r_site2["ok"])
        self.assertTrue(r_site2["ready_for_build"])
        self.assertEqual(r_site2["unique_ids"], ["S01", "S02", "S03"])

        # Switch Site 2 to duplicate first page -> probe flags issue & blocks build
        self.srv.set_variant("A15_site2_dup")
        r_dup = mod.probe_jobs_cursor(
            {
                "start_url": self.base_url + "/site2/open",
                "selector": "script#positions",
                "list_url": self.base_url + "/site2/api/list",
                "cursor_param": "token",
                "items_path": "data.records",
                "id_field": "code",
                "has_next_path": "data.more",
                "next_path": "data.next_token",
            }
        )
        self.assertFalse(r_dup["ok"])
        self.assertEqual(r_dup["issue"], "duplicate_first_page")
        self.assertFalse(r_dup["ready_for_build"])

    def test_A17_idempotent_expand_and_multi_parent_D02(self) -> None:
        site_cfg = {
            "first_page_format": "embedded_json",
            "selector": "script#jobs",
            "details_required": True,
            "pagination": {"mode": "cursor"},
        }
        target = read_json(FIXTURES_ROOT / "jobs" / "target.json")
        led = TaskLedger()
        l1_seed = seed_tasks(site_cfg, target)[0]
        t_l1, _ = led.register_task("L1", "list", l1_seed["input"], page_index=1)
        l1_raw = (FIXTURES_ROOT / "jobs" / "raw" / "L1.html").read_text(encoding="utf-8")
        l2_raw = (FIXTURES_ROOT / "jobs" / "raw" / "L2.json").read_text(encoding="utf-8")
        p1 = parse_list_response(t_l1, l1_raw, site_cfg, 200)
        visited: set[str] = set()
        e1 = led.expand_list_result(t_l1, "L1:attempt1", p1, site_cfg, target, visited)
        # Replay L1 success event!
        e1_replay = led.expand_list_result(t_l1, "L1:attempt1", p1, site_cfg, target, visited)
        self.assertTrue(e1_replay["skipped_duplicate_expand"])

        t_l2 = e1["next_task"]
        p2 = parse_list_response(t_l2, l2_raw, site_cfg, 200)
        led.expand_list_result(t_l2, "L2:attempt1", p2, site_cfg, target, visited)

        self.assertEqual(len(led.tasks), 5)
        self.assertEqual(led.tasks["D02"]["parents"], ["L1", "L2"])
        self.assertEqual(led.tasks["D02"]["discovery_refs"], ["L1:row2", "L2:row1"])

    # ==================== B4: A07, A08, A18, A19, A20 ====================
    def test_A07_and_A20_wrong_mapping_and_offline_replay_recovery(self) -> None:
        pkg_bad = self._build_jobs_pkg("jobs_a07_bad")
        r_bad = run(
            pkg_bad,
            {"base_url_override": self.base_url, "reset_mock_server": True},
            self.tmp / "out_a07",
            clean_overrides={"per_id_field_overrides": {"J02": {"require": {"source": "detail", "path": "qualifications"}}}},
        )
        q_bad = read_json(Path(r_bad["batch_dir"]) / "quality.json")
        self.assertEqual(r_bad["exit_code"], 2)
        self.assertEqual(q_bad["clean_missing"], ["J02.require"])
        self.assertEqual(q_bad["field_stats"]["require"]["missing_fraction"], "1/3")

        # Record server official request count before offline replay (A07 & A20)
        reqs_before = self.srv.official_request_count
        pkg_fixed = self._build_jobs_pkg("jobs_a20_fixed", flow_version="v2", require_path="requirement")
        r_rep = replay(pkg_fixed, r_bad["batch_dir"], self.tmp / "out_a07")
        q_rep = read_json(Path(r_rep["batch_dir"]) / "quality.json")
        c_rep = read_jsonl(Path(r_rep["batch_dir"]) / "clean.jsonl")
        j02 = next(x for x in c_rep if x["job_id"] == "J02")

        self.assertEqual(r_rep["exit_code"], 0)
        self.assertEqual(r_rep["site_requests"], 0)
        self.assertEqual(self.srv.official_request_count, reqs_before)  # Zero HTTP hits on mock server!
        self.assertEqual(j02["require"], "熟悉 SQL")
        self.assertEqual(j02["keywords"], ["SQL"])
        self.assertNotEqual(r_rep["run_id"], r_bad["run_id"])
        self.assertTrue((Path(r_bad["batch_dir"]) / "quality.json").exists())  # Old evidence preserved!

        # Revised candidate package passes dual-entry verification (A20)
        dv = self.service.dual_entry_verify(
            pkg_fixed,
            {"base_url_override": self.base_url, "capabilities": ["http"], "reset_mock_server": True},
            repeat=1,
        )
        self.assertTrue(dv["passed"], dv)

    def test_A08_and_A19_news_window_sliding_and_malformed_page2(self) -> None:
        pkg = self._build_news_pkg()
        self.service.register_package_version(pkg, activate=True)
        expected_list = read_json(FIXTURES_ROOT / "news" / "assertions.json")

        for idx, batch_name in enumerate(["N01", "N02", "N03"]):
            self.srv.set_news_batch(batch_name)
            res = self.service.run_source(
                "demo_news",
                run_cfg={"base_url_override": self.base_url},
                batch_label=batch_name,
            )
            q = read_json(Path(res["batch_dir"]) / "quality.json")
            exp = expected_list[idx]
            self.assertEqual(q["exit_code"], exp["exit_code"], batch_name)
            self.assertEqual(q["completed_pages"], exp["completed_pages"], batch_name)
            self.assertIsNone(q["global_coverage"], batch_name)
            self.assertEqual(q["baseline"], exp["baseline"], batch_name)
            self.assertEqual(q["changes"], exp["changes"], batch_name)
            if "ids" in exp:
                self.assertEqual(q["ids"], exp["ids"], batch_name)
            if "logical_tasks" in exp:
                self.assertEqual(q["logical_tasks"], exp["logical_tasks"], batch_name)
                self.assertEqual(q["attempts"], exp["attempts"], batch_name)
                self.assertEqual(q["invalid_responses"], exp["invalid_responses"], batch_name)

            # Check active batch pointer matches expected active label!
            st = self.service.store.read()
            active_run_id = st["sources"]["demo_news"]["active_batch_id"]
            active_label = st["batches"][active_run_id]["batch_label"]
            self.assertEqual(active_label, exp["active"], batch_name)

    def test_A18a_and_A18b_raw_vs_clean_alignment(self) -> None:
        pkg = self._build_jobs_pkg("jobs_a18")

        # A18a: clean drops J03 -> exit 2, missing=["J03"], required_denominator=3
        r_a = run(
            pkg,
            {"base_url_override": self.base_url, "reset_mock_server": True},
            self.tmp / "out_a18a",
            clean_overrides={"drop_ids": ["J03"]},
        )
        q_a = read_json(Path(r_a["batch_dir"]) / "quality.json")
        self.assertEqual(r_a["exit_code"], 2)
        self.assertEqual(q_a["missing"], ["J03"])
        self.assertEqual(q_a["required_denominator"], 3)

        # A18b: clean renames J03 -> J04 (total still 3!) -> exit 2, missing=["J03"], extra=["J04"]
        r_b = run(
            pkg,
            {"base_url_override": self.base_url, "reset_mock_server": True},
            self.tmp / "out_a18b",
            clean_overrides={"rename_ids": {"J03": "J04"}},
        )
        q_b = read_json(Path(r_b["batch_dir"]) / "quality.json")
        self.assertEqual(r_b["exit_code"], 2)
        self.assertEqual(q_b["missing"], ["J03"])
        self.assertEqual(q_b["extra"], ["J04"])

    # ==================== B5: A09, A10 & End-to-End Collaborative Intake + HTTP Server ====================
    def test_A09_and_A10_manual_revision_and_version_switch_rollback(self) -> None:
        # Full B5 intake creates v1 via collaborative orchestrator + dual-entry verification
        intake = self.orch.run_intake_pipeline(
            url="https://jobs.example.org/open",
            goal_text="采集该公司全部在招职位，每个岗位一条，需要职位名、工作地点和任职要求。",
            base_url_override=self.base_url,
            constraints={"max_missing_require": 0.05, "terms": ["SQL"]},
            expected_jsonl_path=FIXTURES_ROOT / "jobs" / "expected.jsonl",
            fixtures_dir=FIXTURES_ROOT / "jobs",
            flow_version="v1",
            use_llm=False,
            activate=True,
        )
        self.assertTrue(intake["dual_verify"]["passed"])
        self.assertEqual(self.service.store.read()["sources"]["demo_jobs"]["active_version"], "v1")

        # A09: Simulate upstream/field breakage in daily run -> alert exit 2, ZERO automatic Agent invocations!
        b_fail = self.service.run_source(
            "demo_jobs",
            run_cfg={"base_url_override": self.base_url, "reset_mock_server": True},
            clean_overrides={"per_id_field_overrides": {"J02": {"require": {"source": "detail", "path": "qualifications"}}}},
        )
        self.assertEqual(b_fail["exit_code"], 2)
        self.assertEqual(len(self.service.store.read()["agent_invocations"]), 0)

        # Human initiates revision -> linked to old batch; register unaccepted candidate v2 -> v1 remains active!
        rev_sess = self.service.initiate_manual_revision(
            source_id="demo_jobs",
            batch_id=b_fail["run_id"],
            issue="J02 任职要求缺失，排查并修订",
        )
        self.assertEqual(rev_sess["linked_batch_id"], b_fail["run_id"])
        self.assertEqual(len(self.service.store.read()["agent_invocations"]), 1)

        pkg_v2_cand = self._build_jobs_pkg("jobs_v2_cand", flow_version="v2")
        self.service.register_package_version(pkg_v2_cand, activate=False, dual_verify_report={"passed": False})
        self.assertEqual(self.service.store.read()["sources"]["demo_jobs"]["active_version"], "v1")
        with self.assertRaises(ValueError):
            self.service.switch_version("demo_jobs", "v2")  # Unaccepted candidate cannot be activated!

        # A10: Accept v2, start an in-flight batch on v1, switch active to v2 -> in-flight stays v1, new runs v2, rollback to v1!
        dv2 = self.service.dual_entry_verify(
            pkg_v2_cand,
            {"base_url_override": self.base_url, "capabilities": ["http"], "reset_mock_server": True},
            repeat=1,
        )
        self.assertTrue(dv2["passed"])
        self.service.register_package_version(pkg_v2_cand, activate=False, dual_verify_report=dv2)

        in_flight_v1 = self.service.start_batch_handle("demo_jobs")
        self.assertEqual(in_flight_v1["pinned_version"], "v1")

        sw = self.service.switch_version("demo_jobs", "v2", note="升级至验收通过的 v2")
        self.assertEqual(sw["active_version"], "v2")
        self.assertEqual(len(sw["in_flight_unaffected"]), 1)

        # Finish in-flight batch -> MUST still have run v1!
        b_inflight = self.service.finish_batch_handle(
            in_flight_v1, run_cfg={"base_url_override": self.base_url, "reset_mock_server": True}
        )
        self.assertEqual(b_inflight["flow_version"], "v1")
        self.assertEqual(b_inflight["pinned_version"], "v1")

        # New batch runs v2
        b_v2 = self.service.run_source("demo_jobs", run_cfg={"base_url_override": self.base_url, "reset_mock_server": True})
        self.assertEqual(b_v2["flow_version"], "v2")

        # Rollback to v1 -> next batch runs v1
        self.service.switch_version("demo_jobs", "v1", note="回退至 v1")
        b_v1_again = self.service.run_source("demo_jobs", run_cfg={"base_url_override": self.base_url, "reset_mock_server": True})
        self.assertEqual(b_v1_again["flow_version"], "v1")

        # Export zip works
        zpath = self.service.export_version("demo_jobs", "v1")
        self.assertTrue(zpath.exists() and zpath.stat().st_size > 1000)

        # Provenance lookup jumps cleanly to L1, L2, D02 attempts & raw snippets
        prov = self.service.get_record_provenance(b_v1_again["run_id"], "demo_jobs:J02")
        self.assertEqual(prov["record"]["raw_refs"], ["L1:row2", "L2:row1", "D02:attempt2"])
        self.assertTrue(any(a["status"] == "timeout" for a in prov["attempts"]))

    def test_platform_http_api_and_ui_smoke(self) -> None:
        srv, svc = create_server(ROOT, host="127.0.0.1", port=0, data_dir=self.tmp / "http_data", default_mock_base_url=self.base_url)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"
            html = urllib.request.urlopen(base + "/", timeout=5).read().decode("utf-8")
            self.assertIn("plain-data-layer", html)

            st = json.loads(urllib.request.urlopen(base + "/api/state", timeout=5).read().decode("utf-8"))
            self.assertIn("domains", st)

            # POST /api/agent/intake
            req = urllib.request.Request(
                base + "/api/agent/intake",
                data=json.dumps(
                    {
                        "url": "https://jobs.example.org/open",
                        "goal_text": "采集该公司全部在招职位，每个岗位一条，需要职位名、工作地点和任职要求。",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            intake = json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8"))
            self.assertTrue(intake["dual_verify"]["passed"])

            # POST /api/sources/demo_jobs/run
            req_run = urllib.request.Request(
                base + "/api/sources/demo_jobs/run",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            run_out = json.loads(urllib.request.urlopen(req_run, timeout=15).read().decode("utf-8"))
            self.assertEqual(run_out["exit_code"], 0)

            # GET /api/aggregate/recruitment
            agg = json.loads(urllib.request.urlopen(base + "/api/aggregate/recruitment", timeout=5).read().decode("utf-8"))
            self.assertEqual(agg["total_records"], 3)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
