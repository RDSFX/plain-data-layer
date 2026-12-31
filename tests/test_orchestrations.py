"""Tests for user-manageable Agent Orchestrations: 6 builtin presets, override/reset/clone,
custom CRUD, running custom multi-step orchestrations with custom agents & approval_gate, and HTTP APIs."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.agents.orchestrations import BUILTIN_ORCHESTRATIONS, OrchestrationRegistry
from plain_data_layer.agents.runtime import CollaborativeOrchestrator
from plain_data_layer.platform.server import create_server
from plain_data_layer.platform.service import PlatformService
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package

FIXTURES_ROOT = ROOT / "tests" / "fixtures"


class TestOrchestrations(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pdl_orch_")
        self.tmp = Path(self._tmp.name)
        self.iso_root = self.tmp / "iso_repo"
        shutil.copytree(ROOT / "agents", self.iso_root / "agents")
        (self.iso_root / "config" / "agents").mkdir(parents=True, exist_ok=True)
        shutil.copytree(ROOT / "config" / "domains", self.iso_root / "config" / "domains", dirs_exist_ok=True)
        self.data_dir = self.tmp / "data"
        self.service = PlatformService(self.iso_root, data_dir=self.data_dir)
        self.orch = CollaborativeOrchestrator(self.service)
        self.srv = FixtureMockServer(FIXTURES_ROOT)
        self.base_url = self.srv.start()

    def tearDown(self) -> None:
        self.srv.stop()
        self._tmp.cleanup()

    def test_builtin_override_reset_clone_and_delete_guard(self) -> None:
        reg = OrchestrationRegistry(self.iso_root)
        listed = reg.list_orchestrations()
        self.assertEqual(len(listed), len(BUILTIN_ORCHESTRATIONS))
        self.assertEqual(len(listed), 7)
        for item in listed:
            pt = item.get("prompt_template")
            self.assertIsInstance(pt, dict, item["orch_id"])
            self.assertTrue(len(pt.get("fields") or []) >= 1, item["orch_id"])

        # Reject empty prompt_template fields
        with self.assertRaises(ValueError):
            reg.create_orchestration(
                orch_id="empty_tpl_flow",
                name="Empty",
                steps=[{"role": "inspect", "label": "X"}],
                prompt_template={"hint": "x", "submit_label": "go", "fields": []},
            )

        # Cannot delete builtin
        with self.assertRaises(ValueError):
            reg.delete_orchestration("orch_intake_full")

        # Override builtin & mark is_modified
        upd = reg.update_orchestration("orch_intake_full", {"name": "新源接入（已定制）"})
        self.assertTrue(upd["is_modified"])
        self.assertEqual(upd["name"], "新源接入（已定制）")

        # Reset builtin restores default
        rst = reg.reset_builtin("orch_intake_full")
        self.assertFalse(rst["is_modified"])
        self.assertEqual(rst["name"], "新源接入标准编排")

        # Clone builtin -> custom editable & deletable
        cl = reg.clone_orchestration("orch_intake_full", "my_intake_v2", "我的接入流")
        self.assertFalse(cl["builtin"])
        self.assertEqual(cl["orch_id"], "my_intake_v2")
        self.assertEqual(cl["name"], "我的接入流")

        # Reject invalid role in custom orchestration
        with self.assertRaises(ValueError):
            reg.create_orchestration(
                orch_id="bad_role_flow",
                name="Bad",
                steps=[{"role": "no_such_agent", "label": "X"}],
            )

        reg.delete_orchestration("my_intake_v2")
        self.assertIsNone(reg.get_orchestration("my_intake_v2"))

    def test_run_builtin_and_custom_orchestration_with_custom_agent_and_gate(self) -> None:
        pkg = self.tmp / "jobs_v1"
        build_demo_jobs_package(pkg, base_url=self.base_url, fixtures_root=FIXTURES_ROOT)
        self.service.register_package_version(pkg, trusted_sample=True, activate=True)
        b = self.service.run_source("demo_jobs", run_cfg={"base_url_override": self.base_url, "reset_mock_server": True})
        self.assertEqual(b["exit_code"], 0)

        # 1. Builtin pagination decide orchestration
        pd_res = self.orch.run_orchestration("orch_pagination_decide", source_id="demo_jobs")
        self.assertEqual(pd_res["status"], "completed")
        self.assertEqual(pd_res["orch_id"], "orch_pagination_decide")
        self.assertEqual(len(self.service.store.read().get("agent_invocations", [])), 0)

        # 2. Custom orchestration: schedule -> inspect -> custom local agent
        self.service.custom_agents.create_agent(
            role_id="field_auditor",
            name="字段巡检 Agent",
            tool_profile="readonly_data",
            execution_mode="local",
        )
        self.service.orchestrations.create_orchestration(
            orch_id="daily_check_combo",
            name="分页+体检+自定义巡检",
            prompt_template={
                "hint": "输入目标城市执行巡检",
                "submit_label": "执行巡检",
                "fields": [
                    {"key": "source_id", "label": "数据源", "type": "source_select", "required": True},
                    {"key": "city", "label": "目标城市", "type": "text", "required": True},
                ],
            },
            steps=[
                {"step_id": "s1", "role": "schedule", "label": "分页决策", "condition": "always", "on_failure": "block"},
                {"step_id": "s2", "role": "inspect", "label": "体检", "condition": "on_prev_ok", "on_failure": "block"},
                {"step_id": "s3", "role": "field_auditor", "label": "字段巡检", "purpose": "专项核查 {city} 岗位分布", "condition": "on_prev_ok", "on_failure": "block"},
            ],
        )
        combo = self.orch.run_orchestration("daily_check_combo", source_id="demo_jobs", inputs={"city": "深圳"}, use_llm=False)
        self.assertEqual(combo["status"], "completed")
        self.assertEqual(len(combo["step_results"]), 3)
        self.assertTrue(all(r["status"] == "ok" for r in combo["step_results"]))
        det = self.orch.wb.get_session_detail(combo["session_id"])
        self.assertEqual(len(det["subsession_order"]), 3)
        last_tid = det["subsession_order"][-1]
        self.assertIn("深圳", det["subsessions"][last_tid]["purpose"])
        self.assertEqual(len(self.service.store.read().get("agent_invocations", [])), 0)

        # 3. Custom orchestration with approval_gate pauses at awaiting_approval
        self.service.orchestrations.create_orchestration(
            orch_id="gated_flow",
            name="带门禁编排",
            steps=[
                {"step_id": "s1", "role": "inspect", "label": "预检"},
                {"step_id": "s2", "role": "approval_gate", "label": "人工确认"},
                {"step_id": "s3", "role": "execute", "label": "后续实施"},
            ],
        )
        gated = self.orch.run_orchestration("gated_flow", source_id="demo_jobs", use_llm=False)
        self.assertEqual(gated["status"], "awaiting_approval")
        self.assertEqual(gated["step_results"][-1]["status"], "awaiting_approval")

    def test_orchestrations_http_apis(self) -> None:
        srv, svc = create_server(self.iso_root, host="127.0.0.1", port=0, data_dir=self.tmp / "http_data", default_mock_base_url=self.base_url)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{port}"
            pkg = self.tmp / "http_jobs_v1"
            build_demo_jobs_package(pkg, base_url=self.base_url, fixtures_root=FIXTURES_ROOT)
            svc.register_package_version(pkg, trusted_sample=True, activate=True)

            listed = json.loads(urllib.request.urlopen(base + "/api/agent/orchestrations", timeout=10).read().decode("utf-8"))
            self.assertEqual(len(listed["orchestrations"]), 7)
            self.assertTrue(len(listed["available_roles"]) >= 10)
            self.assertIn("source_select", listed["prompt_field_types"])

            # Clone
            creq = urllib.request.Request(
                base + "/api/agent/orchestrations/orch_pagination_decide/clone",
                data=json.dumps({"new_orch_id": "sched_clone", "new_name": "克隆分页编排"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            cres = json.loads(urllib.request.urlopen(creq, timeout=10).read().decode("utf-8"))
            self.assertEqual(cres["orchestration"]["orch_id"], "sched_clone")

            # Run sync
            rreq = urllib.request.Request(
                base + "/api/agent/orchestrations/orch_pagination_decide/run",
                data=json.dumps({"source_id": "demo_jobs", "async": False}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            rres = json.loads(urllib.request.urlopen(rreq, timeout=15).read().decode("utf-8"))
            self.assertEqual(rres["status"], "completed")

            # Delete clone
            dreq = urllib.request.Request(base + "/api/agent/orchestrations/sched_clone", method="DELETE")
            dres = json.loads(urllib.request.urlopen(dreq, timeout=10).read().decode("utf-8"))
            self.assertEqual(dres["deleted"], "sched_clone")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_session_orchestration_lock_immutable_after_start(self) -> None:
        wb = self.service.workbench
        sess = wb.create_session(title="lock test", target={}, status="idle")
        sid = sess["session_id"]
        self.assertFalse(sess["orchestration_locked"])
        locked = wb.lock_session_orchestration(sid, orchestration_id="orch_pagination_decide", orchestration_name="分页决策评估编排")
        self.assertTrue(locked["orchestration_locked"])
        self.assertEqual(locked["orchestration_id"], "orch_pagination_decide")
        # Same orchestration id is idempotent
        same = wb.lock_session_orchestration(sid, orchestration_id="orch_pagination_decide")
        self.assertEqual(same["orchestration_id"], "orch_pagination_decide")
        # Changing to another orchestration MUST fail
        with self.assertRaises(ValueError):
            wb.lock_session_orchestration(sid, orchestration_id="orch_intake_full")

        # HTTP endpoint also rejects changing locked orchestration
        srv, _svc = create_server(self.iso_root, host="127.0.0.1", port=0, data_dir=self.tmp / "lock_http_data", default_mock_base_url=self.base_url)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{port}"
            sreq = urllib.request.Request(base + "/api/agent/sessions", data=json.dumps({"title": "http lock"}).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
            hsid = json.loads(urllib.request.urlopen(sreq, timeout=10).read().decode("utf-8"))["session_id"]
            # First call locks orch_pagination_decide (use follow so it doesn't fail on missing source_id)
            m1 = urllib.request.Request(
                base + f"/api/agent/sessions/{hsid}/message",
                data=json.dumps({"task_kind": "follow", "orchestration_id": "orch_pagination_decide", "content": "lock", "use_llm": False}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(m1, timeout=10).read()
            # Second call with different orchestration_id -> HTTP 400
            m2 = urllib.request.Request(
                base + f"/api/agent/sessions/{hsid}/message",
                data=json.dumps({"task_kind": "follow", "orchestration_id": "orch_intake_full", "content": "change", "use_llm": False}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(m2, timeout=10)
            self.assertEqual(ctx.exception.code, 400)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
