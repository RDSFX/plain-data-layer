"""Tests for user-defined custom/personalized agents: CRUD, sandbox isolation, LLM inheritance,
local deterministic run, ReAct tool_profile run (query_source_records), and HTTP APIs."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.agents.config import CORE_AGENT_ROLES, validate_llm_config
from plain_data_layer.agents.custom_agents import CustomAgentRegistry
from plain_data_layer.agents.prompts import PromptManager
from plain_data_layer.agents.runtime import CollaborativeOrchestrator
from plain_data_layer.agents.sandbox import Sandbox, SandboxPermissionError
from plain_data_layer.platform.server import create_server
from plain_data_layer.platform.service import PlatformService
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package

FIXTURES_ROOT = ROOT / "docs" / "design" / "Agent协作采集_B阶段开发交接包_v0.5" / "fixtures"


class TestCustomAgents(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pdl_custom_")
        self.tmp = Path(self._tmp.name)
        self.iso_root = self.tmp / "iso_repo"
        shutil.copytree(ROOT / "agents", self.iso_root / "agents")
        (self.iso_root / "config" / "agents").mkdir(parents=True, exist_ok=True)
        (self.iso_root / "config" / "domains").mkdir(parents=True, exist_ok=True)
        shutil.copytree(ROOT / "config" / "domains", self.iso_root / "config" / "domains", dirs_exist_ok=True)
        self.data_dir = self.tmp / "data"
        self.service = PlatformService(self.iso_root, data_dir=self.data_dir)
        self.orch = CollaborativeOrchestrator(self.service)
        self.srv = FixtureMockServer(FIXTURES_ROOT)
        self.base_url = self.srv.start()

    def tearDown(self) -> None:
        self.srv.stop()
        self._tmp.cleanup()

    def test_crud_prompt_versioning_and_validation(self) -> None:
        reg = CustomAgentRegistry(self.iso_root)
        # Reject invalid slug & reserved built-in role
        with self.assertRaises(ValueError):
            reg.create_agent(role_id="123-bad", name="bad")
        with self.assertRaises(ValueError):
            reg.create_agent(role_id="probe", name="conflict")

        created = reg.create_agent(
            role_id="salary_insight",
            name="薪资洞察 Agent",
            short_label="洞察",
            tool_profile="readonly_data",
            hook_stage="manual",
            system_prompt="# v1 prompt\nInitial",
        )
        self.assertEqual(created["role_id"], "salary_insight")
        self.assertTrue((self.iso_root / "agents" / "salary_insight" / "system_prompt.md").exists())
        self.assertTrue(reg.is_custom_role("salary_insight"))

        # Update prompt -> creates v2 via PromptManager
        reg.update_agent("salary_insight", {"name": "薪资与技能洞察 Agent", "system_prompt": "# v2 prompt\nUpdated"})
        pm = PromptManager(self.iso_root)
        act = pm.get_active_prompt("salary_insight")
        self.assertEqual(act["version"], "v2")
        self.assertIn("Updated", act["content"])

        # Built-in role cannot be deleted
        with self.assertRaises(ValueError):
            reg.delete_agent("controller")

        # Delete custom agent cleans dir
        reg.delete_agent("salary_insight")
        self.assertFalse(reg.is_custom_role("salary_insight"))
        self.assertFalse((self.iso_root / "agents" / "salary_insight").exists())

    def test_sandbox_and_llm_inheritance(self) -> None:
        reg = self.service.custom_agents
        reg.create_agent(
            role_id="compliance_reviewer",
            name="合规审查 Agent",
            tool_profile="readonly_data",
            inherit_llm_from="controller",
        )
        sb = Sandbox(self.iso_root)
        with self.assertRaises(SandboxPermissionError):
            sb.check_dispatch("compliance_reviewer", "probe")
        with self.assertRaises(SandboxPermissionError):
            sb.check_write("compliance_reviewer", self.iso_root / "agents" / "compliance_reviewer" / "system_prompt.md")
        with self.assertRaises(SandboxPermissionError):
            sb.check_write("compliance_reviewer", self.iso_root / "packages" / "x" / "y.json")
        # Can write inside own ticket workdir
        ok_p = self.iso_root / "agents" / "compliance_reviewer" / "work" / "tkt_1" / "out" / "result.json"
        self.assertEqual(sb.check_write("compliance_reviewer", ok_p, ticket_id="tkt_1"), ok_p.resolve())

        # Global config valid when custom agent has no own keys and inherits configured controller
        cfg = {
            "agents": {
                r: {"base_url": "https://api.example.com/v1", "api_key": "sk-test-12345678", "model": "gpt-4.1"}
                for r in CORE_AGENT_ROLES
            }
        }
        val = validate_llm_config(cfg, custom_agents=reg.list_agents())
        self.assertTrue(val["valid"])
        self.assertTrue(val["roles"]["compliance_reviewer"]["custom"])
        self.assertTrue(val["roles"]["compliance_reviewer"]["configured"])
        self.assertEqual(val["roles"]["compliance_reviewer"]["inherited_from"], "controller")

    def test_run_custom_agent_local_and_react_query_tool(self) -> None:
        pkg = self.tmp / "jobs_v1"
        build_demo_jobs_package(pkg, base_url=self.base_url, fixtures_root=FIXTURES_ROOT)
        self.service.register_package_version(pkg, activate=True)
        b = self.service.run_source("demo_jobs", run_cfg={"base_url_override": self.base_url, "reset_mock_server": True})
        self.assertEqual(b["exit_code"], 0)

        # 1. Local deterministic mode
        self.service.custom_agents.create_agent(
            role_id="field_auditor",
            name="字段巡检 Agent",
            tool_profile="readonly_data",
            execution_mode="local",
        )
        res_local = self.orch.run_custom_agent(
            role_id="field_auditor",
            task_prompt="巡检字段非空数",
            source_id="demo_jobs",
        )
        self.assertEqual(res_local["status"], "completed")
        self.assertEqual(res_local["mode"], "local_deterministic")
        self.assertEqual(res_local["result"]["record_count"], 3)
        self.assertEqual(len(self.service.store.read().get("agent_invocations", [])), 0)

        # 2. LLM ReAct mode using query_source_records + finish_task
        self.service.custom_agents.create_agent(
            role_id="salary_insight",
            name="薪资洞察 Agent",
            tool_profile="readonly_data",
            execution_mode="llm",
        )
        step = {"n": 0}

        def fake_llm(messages, tools):
            step["n"] += 1
            if step["n"] == 1:
                tc = {
                    "id": "c1",
                    "function": {
                        "name": "query_source_records",
                        "arguments": json.dumps({"batch_dir": b["batch_dir"], "limit": 5}),
                    },
                }
            else:
                tc = {
                    "id": "c2",
                    "function": {
                        "name": "finish_task",
                        "arguments": json.dumps({"status": "ok", "decision": "完成 3 条记录洞察", "basis": "已调用 query_source_records 统计"}),
                    },
                }
            return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [tc]}}]}

        res_llm = self.orch.run_custom_agent(
            role_id="salary_insight",
            task_prompt="洞察招聘职位样本",
            source_id="demo_jobs",
            llm_fn=fake_llm,
        )
        self.assertEqual(res_llm["status"], "completed")
        self.assertEqual(res_llm["mode"], "llm_react")
        self.assertTrue(res_llm["tool_loop"]["tool_trace"][0]["ok"])
        self.assertEqual(res_llm["tool_loop"]["tool_trace"][0]["result"]["total_matched"], 3)
        self.assertEqual(len(self.service.store.read().get("agent_invocations", [])), 0)

    def test_custom_agents_http_apis(self) -> None:
        srv, svc = create_server(self.iso_root, host="127.0.0.1", port=0, data_dir=self.tmp / "http_data", default_mock_base_url=self.base_url)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{port}"
            # Create via POST
            req = urllib.request.Request(
                base + "/api/agent/custom",
                data=json.dumps({"role_id": "qa_helper", "name": "质检助手", "short_label": "质检", "execution_mode": "local"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            created = json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8"))
            self.assertEqual(created["agent"]["role_id"], "qa_helper")

            # List via GET
            listed = json.loads(urllib.request.urlopen(base + "/api/agent/custom", timeout=10).read().decode("utf-8"))
            self.assertEqual(len(listed["agents"]), 1)
            self.assertTrue(len(listed["presets"]) >= 3)

            # Single GET
            single = json.loads(urllib.request.urlopen(base + "/api/agent/custom/qa_helper", timeout=10).read().decode("utf-8"))
            self.assertEqual(single["agent"]["name"], "质检助手")

            # Update via POST
            ureq = urllib.request.Request(
                base + "/api/agent/custom/qa_helper/update",
                data=json.dumps({"enabled": True, "name": "质检助手 Pro"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            updated = json.loads(urllib.request.urlopen(ureq, timeout=10).read().decode("utf-8"))
            self.assertEqual(updated["agent"]["name"], "质检助手 Pro")

            # Create session and dispatch task_kind="custom"
            sreq = urllib.request.Request(
                base + "/api/agent/sessions",
                data=json.dumps({"title": "custom api test"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            sid = json.loads(urllib.request.urlopen(sreq, timeout=10).read().decode("utf-8"))["session_id"]
            mreq = urllib.request.Request(
                base + f"/api/agent/sessions/{sid}/message",
                data=json.dumps({"task_kind": "custom", "role_id": "qa_helper", "content": "执行一次本地检查", "use_llm": False}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            mres = json.loads(urllib.request.urlopen(mreq, timeout=10).read().decode("utf-8"))
            self.assertEqual(mres["task_kind"], "custom")
            for _ in range(25):
                det = json.loads(urllib.request.urlopen(base + f"/api/agent/sessions/{sid}", timeout=10).read().decode("utf-8"))
                if det["session"]["status"] == "completed":
                    break
                time.sleep(0.1)
            self.assertEqual(det["session"]["status"], "completed")

            # Delete via DELETE
            dreq = urllib.request.Request(base + "/api/agent/custom/qa_helper", method="DELETE")
            dres = json.loads(urllib.request.urlopen(dreq, timeout=10).read().decode("utf-8"))
            self.assertEqual(dres["deleted"], "qa_helper")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
