"""Tests for high-agency prompts, repair & template_curator roles, anomalies.json, local_scheduler, blueprint fast-path, and ReAct tool loop."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.agents.blueprint import classify_probe_blueprint, compile_blueprint_artifacts
from plain_data_layer.agents.config import (
    AGENT_ROLES,
    CORE_AGENT_ROLES,
    LOCAL_DETERMINISTIC_ROLES,
    OPTIONAL_AGENT_ROLES,
    SPECIALIST_ROLES,
    validate_llm_config,
)
from plain_data_layer.agents.local_scheduler import decide_dispatch_strategy
from plain_data_layer.agents.prompts import PromptManager
from plain_data_layer.agents.runtime import CollaborativeOrchestrator
from plain_data_layer.agents.sandbox import Sandbox, SandboxPermissionError
from plain_data_layer.agents.templates import TemplateLibrary
from plain_data_layer.agents.tool_loop import run_agent_tool_loop
from plain_data_layer.platform.server import create_server
from plain_data_layer.platform.service import PlatformService
from plain_data_layer.runner.utils import read_json, read_jsonl, write_json
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package

FIXTURES_ROOT = ROOT / "docs" / "design" / "Agent协作采集_B阶段开发交接包_v0.5" / "fixtures"


class TestAgentAgencyAndRepair(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pdl_agency_")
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

    def test_roles_prompts_and_sandbox_extensions(self) -> None:
        self.assertEqual(len(CORE_AGENT_ROLES), 7)
        self.assertIn("repair", OPTIONAL_AGENT_ROLES)
        self.assertIn("template_curator", OPTIONAL_AGENT_ROLES)
        self.assertIn("repair", SPECIALIST_ROLES)
        self.assertIn("template_curator", SPECIALIST_ROLES)
        self.assertEqual(set(LOCAL_DETERMINISTIC_ROLES), {"schedule", "execute"})

        # Optional roles omitted -> still valid; execution_mode exposed
        cfg = {
            "agents": {
                r: {"base_url": "https://api.example.com/v1", "api_key": "sk-test-12345678", "model": "gpt-4.1"}
                for r in CORE_AGENT_ROLES
            }
        }
        val = validate_llm_config(cfg)
        self.assertTrue(val["valid"])
        self.assertEqual(val["roles"]["schedule"]["execution_mode"], "local")
        self.assertEqual(val["roles"]["execute"]["execution_mode"], "local")
        self.assertEqual(val["roles"]["probe"]["execution_mode"], "llm")
        self.assertTrue(val["roles"]["repair"]["optional"])
        self.assertTrue(val["roles"]["template_curator"]["optional"])

        # All 10 prompts readable, active version matches system_prompt.md, shared guide exists
        pm = PromptManager(ROOT)
        shared_guide = ROOT / "agents" / "_shared" / "template_dev_guide.md"
        self.assertTrue(shared_guide.exists())
        for role in AGENT_ROLES:
            p = pm.get_active_prompt(role)
            disk = (ROOT / "agents" / role / "system_prompt.md").read_text(encoding="utf-8")
            self.assertEqual(p["content"], disk, role)
            # Old boilerplate removed from rewritten prompts
            self.assertNotIn("通用约定", p["content"], role)
            self.assertNotIn("模板开发指引", p["content"], role)

        # Sandbox allows shared guide read for specialists & cross-role NEW template write for template_curator only
        sb = Sandbox(ROOT)
        self.assertEqual(sb.check_read("probe", shared_guide), shared_guide.resolve())
        self.assertEqual(sb.check_read("repair", shared_guide), shared_guide.resolve())

        new_tpl_path = ROOT / "agents" / "probe" / "templates" / "basic" / "__test_never_created__" / "v1" / "main.py"
        self.assertEqual(sb.check_write("template_curator", new_tpl_path), new_tpl_path.resolve())
        with self.assertRaises(SandboxPermissionError):
            sb.check_write("repair", new_tpl_path)
        with self.assertRaises(SandboxPermissionError):
            sb.check_write("template_curator", ROOT / "agents" / "probe" / "system_prompt.md")
        existing_tpl = ROOT / "agents" / "probe" / "templates" / "basic" / "http_get" / "v1" / "main.py"
        with self.assertRaises(SandboxPermissionError):
            sb.check_write("template_curator", existing_tpl)

    def test_local_scheduler_and_blueprint_fast_path(self) -> None:
        # Cursor stays serial even with 3 nodes
        d_cursor = decide_dispatch_strategy(
            {"pagination": {"mode": "cursor"}, "details_required": True},
            nodes=[{"node_id": "n1", "enabled": True}, {"node_id": "n2", "enabled": True}],
        )
        self.assertEqual(d_cursor["list_mode"], "serial")
        self.assertEqual(d_cursor["list_parallelism"], 1)
        self.assertEqual(d_cursor["execution_mode"], "local")

        # Independent pages with >=2 nodes enable bounded parallelism
        d_par = decide_dispatch_strategy(
            {"pagination": {"mode": "page"}, "details_required": False},
            nodes=[{"node_id": "n1", "enabled": True}, {"node_id": "n2", "enabled": True}, {"node_id": "n3", "enabled": True}],
            independent_pages=True,
        )
        self.assertEqual(d_par["list_mode"], "parallel")
        self.assertEqual(d_par["list_parallelism"], 3)

        # Trial runs reject incomplete candidates
        trials = read_json(FIXTURES_ROOT / "jobs" / "dispatch_trials.json")["runs"]
        d_trial = decide_dispatch_strategy({"pagination": {"mode": "cursor"}}, trial_runs=trials)
        self.assertEqual(d_trial["details_parallelism"], 2)

        # Blueprint classifier: supported vs manual_review
        bp_ok = classify_probe_blueprint(
            {"ready_for_build": True, "ats_detected": "feishu_hire", "site_config": {"pagination": {"mode": "offset_auto"}}}
        )
        self.assertTrue(bp_ok["supported"])
        bp_manual = classify_probe_blueprint({"ready_for_build": False, "ats_detected": "unknown_spa"})
        self.assertFalse(bp_manual["supported"])
        self.assertEqual(bp_manual["blueprint_id"], "manual_review")

        compiled = compile_blueprint_artifacts(
            {"source_id": "feishu_demo", "scope": {"mode": "snapshot"}},
            {"ready_for_build": True, "ats_detected": "feishu_hire", "site_config": {"pagination": {"mode": "offset_auto"}, "csrf_handshake": {"endpoint": "/csrf"}}},
            nodes=[{"node_id": "n1", "enabled": True}, {"node_id": "n2", "enabled": True}],
        )
        self.assertTrue(compiled["fast_path"])
        # CSRF list MUST stay serial!
        self.assertEqual(compiled["dispatch_cfg"]["list_mode"], "serial")

    def test_anomalies_bundle_and_repair_triage_ABCD_and_dedup(self) -> None:
        pkg = self._build_jobs_pkg()
        self.service.register_package_version(pkg, activate=True)

        # Case A: clean mapping wrong (qualifications instead of requirement) -> offline replay fixes it with 0 HTTP requests
        b_a = self.service.run_source(
            "demo_jobs",
            run_cfg={"base_url_override": self.base_url, "reset_mock_server": True},
            clean_overrides={"per_id_field_overrides": {"J02": {"require": {"source": "detail", "path": "qualifications"}}}},
        )
        anom_a = read_json(Path(b_a["batch_dir"]) / "anomalies.json")
        self.assertTrue(anom_a["needs_review"])
        self.assertEqual(anom_a["exit_code"], 2)
        self.assertTrue(len(anom_a["anomaly_signature"]) == 16)
        self.assertEqual(anom_a["field_anomalies"][0]["field"], "require")
        self.assertEqual(anom_a["field_anomalies"][0]["anomalous_samples"][0]["business_id"], "J02")
        self.assertEqual(anom_a["field_anomalies"][0]["anomalous_samples"][0]["raw_detail_payload"]["requirement"], "熟悉 SQL")
        self.assertTrue(len(anom_a["field_anomalies"][0]["normal_samples"]) >= 1)

        reqs_before = self.srv.official_request_count
        rep_a = self.orch.run_repair_triage(source_id="demo_jobs", batch_id=b_a["run_id"])
        self.assertEqual(rep_a["report"]["category"], "A")
        self.assertEqual(rep_a["report"]["disposition"], "fixed")
        self.assertEqual(rep_a["report"]["after_metrics"]["exit_code"], 0)
        self.assertEqual(rep_a["report"]["after_metrics"]["site_requests"], 0)
        self.assertEqual(self.srv.official_request_count, reqs_before)
        # Active version NOT mutated automatically
        self.assertEqual(self.service.store.read()["sources"]["demo_jobs"]["active_version"], "v1")

        # Case C: source genuinely empty -> MUST NOT fabricate; proposes threshold
        self.srv.set_variant("A11_empty_req")
        b_c = self.service.run_source("demo_jobs", run_cfg={"base_url_override": self.base_url, "reset_mock_server": True})
        rep_c = self.orch.run_repair_triage(source_id="demo_jobs", batch_id=b_c["run_id"])
        self.assertEqual(rep_c["report"]["category"], "C")
        self.assertEqual(rep_c["report"]["disposition"], "escalated")
        self.assertIn("require", rep_c["report"]["suggested_max_missing"])

        # Case B: duplicate cursor exit_code 3 -> escalated to probe/build
        self.srv.set_variant("A05_dup_cursor")
        b_b = self.service.run_source("demo_jobs", run_cfg={"base_url_override": self.base_url, "reset_mock_server": True})
        rep_b = self.orch.run_repair_triage(source_id="demo_jobs", batch_id=b_b["run_id"])
        self.assertEqual(rep_b["report"]["category"], "B")
        self.assertEqual(rep_b["report"]["disposition"], "escalated")

        # Signature dedup: already accepted_source_limit skips repair cleanly
        b_c_sig = read_json(Path(b_c["batch_dir"]) / "anomalies.json")["anomaly_signature"]
        self.orch._append_repair_log(
            "demo_jobs",
            {"reviewed_at": "2026-12-31T00:00:00Z", "anomaly_signature": b_c_sig, "category": "C", "disposition": "accepted_source_limit"},
        )
        rep_skip = self.orch.run_repair_triage(source_id="demo_jobs", batch_id=b_c["run_id"])
        self.assertEqual(rep_skip["report"]["disposition"], "skipped")

    def test_react_tool_loop_sandbox_and_handoff_rejection(self) -> None:
        wb = self.service.workbench
        sess = wb.create_session(title="tool loop test", target={"source_id": "demo_jobs", "domain": "recruitment", "target_version": 1})
        sid = sess["session_id"]
        tkt = wb.dispatch_ticket(sid, actor_role="controller", target_role="repair", purpose="测试 ReAct 工具闭环")
        out_dir = Path(tkt["out_dir"])

        # Fake LLM script:
        # step 1: tries unauthorized read on system_prompt -> Sandbox denies
        # step 2: calls finish_task ok BEFORE writing repair_report.json -> handoff_checker rejects
        # step 3: writes repair_report.json
        # step 4: calls finish_task ok -> accepted!
        step_idx = {"n": 0}
        report_json = json.dumps(
            {"category": "D", "disposition": "transient_noise", "summary": "偶发超时已恢复"},
            ensure_ascii=False,
        )

        def fake_llm(messages, tools):
            step_idx["n"] += 1
            n = step_idx["n"]
            if n == 1:
                tc = {"id": "c1", "function": {"name": "read_file", "arguments": json.dumps({"path": str(ROOT / "agents" / "controller" / "work" / "secret.txt")})}}
            elif n == 2:
                tc = {"id": "c2", "function": {"name": "finish_task", "arguments": json.dumps({"status": "ok", "decision": "完成", "basis": "测试"})}}
            elif n == 3:
                tc = {"id": "c3", "function": {"name": "write_file", "arguments": json.dumps({"path": str(out_dir / "repair_report.json"), "content": report_json})}}
            else:
                tc = {"id": "c4", "function": {"name": "finish_task", "arguments": json.dumps({"status": "ok", "decision": "已归档", "basis": "报告已落盘", "category": "D", "disposition": "transient_noise"})}}
            return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [tc]}}]}

        res = run_agent_tool_loop(
            project_root=ROOT,
            session_dir=wb._sdir(sid),
            role="repair",
            ticket=tkt,
            prompt_text=wb.get_ticket_prompt("repair", tkt["ticket_id"])[1],
            user_task_message="请执行诊断。",
            llm_fn=fake_llm,
            max_steps=6,
        )
        self.assertTrue(res["completed"])
        self.assertEqual(res["steps"], 4)
        self.assertTrue(res["tool_trace"][0]["result"].get("permission_denied"))
        self.assertTrue(res["tool_trace"][1]["result"].get("handoff_rejected"))
        self.assertTrue(res["tool_trace"][2]["ok"])
        self.assertTrue(res["tool_trace"][3]["ok"])

        detail = wb.get_session_detail(sid)
        self.assertEqual(len(detail["subsessions"][tkt["ticket_id"]]["tool_events"]), 8)

        # Cleanup created ticket workdir inside repo
        shutil.rmtree(Path(tkt["work_dir"]), ignore_errors=True)

    def test_template_curator_and_http_repair_api(self) -> None:
        # Isolated template library for curator
        iso_root = self.tmp / "iso_curator"
        shutil.copytree(ROOT / "agents", iso_root / "agents")
        iso_svc = PlatformService(iso_root, data_dir=self.tmp / "iso_data")
        iso_orch = CollaborativeOrchestrator(iso_svc)

        cand = self.tmp / "cand_tpl"
        (cand / "tests").mkdir(parents=True)
        (cand / "README.md").write_text("# sample_helper (v1)\n\n示例辅助函数。\n", encoding="utf-8")
        (cand / "main.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (cand / "tests" / "test_main.py").write_text(
            "import unittest\nfrom main import add\nclass T(unittest.TestCase):\n  def test_add(self): self.assertEqual(add(1, 2), 3)\n",
            encoding="utf-8",
        )
        cur_res = iso_orch.run_template_curation(
            target_role="clean",
            kind="basic",
            name="sample_helper",
            version="v1",
            candidate_dir=cand,
        )
        self.assertTrue(cur_res["report"]["admitted"])
        self.assertTrue((iso_root / "agents" / "clean" / "templates" / "basic" / "sample_helper" / "v1" / "main.py").exists())

        # HTTP POST /api/agent/repair smoke test
        srv, svc = create_server(ROOT, host="127.0.0.1", port=0, data_dir=self.tmp / "http_data", default_mock_base_url=self.base_url)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{port}"
            pkg = self._build_jobs_pkg("http_jobs_v1")
            svc.register_package_version(pkg, activate=True)
            bad_b = svc.run_source(
                "demo_jobs",
                run_cfg={"base_url_override": self.base_url, "reset_mock_server": True},
                clean_overrides={"per_id_field_overrides": {"J02": {"require": {"source": "detail", "path": "qualifications"}}}},
            )
            req = urllib.request.Request(
                base + "/api/agent/repair",
                data=json.dumps({"source_id": "demo_jobs", "batch_id": bad_b["run_id"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            out = json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8"))
            self.assertEqual(out["report"]["category"], "A")
            self.assertEqual(out["report"]["disposition"], "fixed")

            bdetail = json.loads(urllib.request.urlopen(base + f"/api/batches/{bad_b['run_id']}", timeout=10).read().decode("utf-8"))
            self.assertIsNotNone(bdetail["anomalies"])
            self.assertIsNotNone(bdetail["repair_log"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
