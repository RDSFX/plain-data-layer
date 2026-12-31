"""Tests for the 9 agent workflow upgrades: local config relaxation, unified PaginationScheduler receipt,
probe ReAct fallback (http_probe POST + verify_two_pages), cross-source overlap detection,
repair A-class approval loop + B-class reprobe suggestion, dedicated fields offline flow,
and session-based template curation."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.agents.config import CORE_AGENT_ROLES, LOCAL_DETERMINISTIC_ROLES, validate_llm_config
from plain_data_layer.agents.local_scheduler import decide_dispatch_strategy
from plain_data_layer.agents.runtime import CollaborativeOrchestrator
from plain_data_layer.agents.tool_loop import run_agent_tool_loop
from plain_data_layer.platform.server import create_server
from plain_data_layer.platform.service import PlatformService
from plain_data_layer.runner.packager import build_package
from plain_data_layer.runner.utils import write_json
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package

FIXTURES_ROOT = ROOT / "docs" / "design" / "Agent协作采集_B阶段开发交接包_v0.5" / "fixtures"


class _PostPageMockHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        if self.path.startswith("/jobs"):
            body = "<html><title>SPA Jobs</title><body><div id='app'>loading</div></body></html>".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        payload = json.loads(raw or "{}")
        if self.path == "/api/search":
            off = int(payload.get("offset") or 0)
            if off == 0:
                items = [{"id": "P1", "title": "工程师A", "city": "深圳"}, {"id": "P2", "title": "工程师B", "city": "北京"}]
            elif off == 2:
                items = [{"id": "P3", "title": "工程师C", "city": "上海"}, {"id": "P4", "title": "工程师D", "city": "杭州"}]
            else:
                items = []
            resp = json.dumps({"data": {"total": 4, "list": items}}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            return
        self.send_response(404)
        self.end_headers()


class TestAgentWorkflowUpgrades(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pdl_wf_upg_")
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

    def test_local_roles_do_not_require_llm_keys(self) -> None:
        cfg = {
            "agents": {
                r: (
                    {}
                    if r in LOCAL_DETERMINISTIC_ROLES
                    else {"base_url": "https://api.example.com/v1", "api_key": "sk-test-12345678", "model": "gpt-4.1"}
                )
                for r in CORE_AGENT_ROLES
            }
        }
        res = validate_llm_config(cfg)
        self.assertTrue(res["valid"], f"Expected valid without local role keys, got {res['errors']}")
        self.assertTrue(res["roles"]["schedule"]["configured"])
        self.assertFalse(res["roles"]["schedule"]["llm_required"])
        self.assertTrue(res["roles"]["execute"]["configured"])
        self.assertFalse(res["roles"]["execute"]["llm_required"])

        # Explicit check on schedule still reports missing fields for backward compatibility
        res_explicit = validate_llm_config(cfg, roles=["schedule"])
        self.assertFalse(res_explicit["valid"])

    def test_unified_scheduler_receipt(self) -> None:
        d = decide_dispatch_strategy(
            {"pagination": {"mode": "page"}, "details_required": False, "min_parallel_pages": 6},
            target={"source_id": "demo_par", "scope": {"mode": "snapshot"}},
            nodes=[{"node_id": "n1", "enabled": True}, {"node_id": "n2", "enabled": True}],
            independent_pages=True,
        )
        pd = d.get("pagination_decision")
        self.assertIsInstance(pd, dict)
        self.assertEqual(pd["agent_id"], "scheduler_agent")
        self.assertEqual(pd["task_id"], "pagination_decide")
        self.assertEqual(pd["source_id"], "demo_par")
        self.assertEqual(pd["min_parallel_pages"], 6)
        self.assertEqual(pd["decisions"][0]["mode"], "parallel")
        self.assertEqual(pd["decisions"][0]["window_size"], 2)

    def test_probe_react_fallback_post_and_verify_two_pages(self) -> None:
        post_srv = HTTPServer(("127.0.0.1", 0), _PostPageMockHandler)
        port = post_srv.server_address[1]
        threading.Thread(target=post_srv.serve_forever, daemon=True).start()
        try:
            post_base = f"http://127.0.0.1:{port}"
            sess = self.orch.wb.create_session(
                title="react probe test",
                target={"source_id": "post_spa", "domain": "recruitment", "url": f"{post_base}/jobs"},
                kind="probe",
            )
            sid = sess["session_id"]
            tkt = self.orch.wb.dispatch_ticket(sid, actor_role="controller", target_role="probe", purpose="探索 POST 分页")

            step = {"n": 0}

            def fake_probe_llm(messages, tools):
                step["n"] += 1
                if step["n"] == 1:
                    tc = {
                        "id": "p1",
                        "function": {
                            "name": "http_probe",
                            "arguments": json.dumps(
                                {"url": f"{post_base}/api/search", "method": "POST", "body": {"offset": 0, "limit": 2}}
                            ),
                        },
                    }
                elif step["n"] == 2:
                    tc = {
                        "id": "p2",
                        "function": {
                            "name": "verify_two_pages",
                            "arguments": json.dumps(
                                {
                                    "site_config": {
                                        "base_url": post_base,
                                        "entry_url": f"{post_base}/jobs",
                                        "http_method": "POST",
                                        "page_endpoint": "/api/search",
                                        "request_body_template": {"offset": 0, "limit": 2},
                                        "offset_body_key": "offset",
                                        "offset_step": 2,
                                        "items_path": "data.list",
                                        "total_path": "data.total",
                                        "item_id_field": "id",
                                    },
                                    "mapping_hint": {"job_id": {"source": "list", "path": "id"}, "title": {"source": "list", "path": "title"}},
                                    "ats_detected": "custom_post_spa",
                                }
                            ),
                        },
                    }
                else:
                    tc = {
                        "id": "p3",
                        "function": {
                            "name": "finish_task",
                            "arguments": json.dumps({"status": "ok", "decision": "POST 两页验证通过", "basis": "P1/P2 与 P3/P4 不重复"}),
                        },
                    }
                return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [tc]}}]}

            plan = self.orch._run_probe_react_fallback(
                sid,
                tkt,
                entry_url=f"{post_base}/jobs",
                partial_plan={"captured_apis": [{"url": f"{post_base}/api/search", "method": "POST"}]},
                use_llm=True,
                llm_fn=fake_probe_llm,
            )
            self.assertIsNotNone(plan)
            self.assertTrue(plan["ready_for_build"])
            self.assertTrue(plan["probe_react_recovered"])
            self.assertEqual(plan["unique_2pages_count"], 4)
            shutil.rmtree(Path(tkt["work_dir"]), ignore_errors=True)
        finally:
            post_srv.shutdown()
            post_srv.server_close()

    def test_cross_source_overlap_blocks_same_data_different_channel(self) -> None:
        # Register peer source "acme_social" and run it
        bdir_peer = self.tmp / "peer_batch"
        bdir_peer.mkdir()
        rows = [{"job_id": f"J{i:02d}", "title": f"岗位{i}"} for i in range(12)]
        with (bdir_peer / "clean.jsonl").open("w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

        bdir_cand = self.tmp / "cand_batch"
        bdir_cand.mkdir()
        with (bdir_cand / "clean.jsonl").open("w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

        def _add(st):
            st["sources"]["acme_social"] = {
                "source_id": "acme_social",
                "domain": "recruitment",
                "url": "https://career.acme.com/social/jobs",
                "active_version": "v1",
                "versions": {},
            }
            st["batches"]["run_peer_001"] = {
                "run_id": "run_peer_001",
                "source_id": "acme_social",
                "exit_code": 0,
                "started_at": "2026-12-30T00:00:00Z",
                "batch_dir": str(bdir_peer),
            }

        self.service.store.mutate(_add)

        res = self.orch._check_cross_source_overlap(
            source_id="acme_campus",
            domain="recruitment",
            entry_url="https://career.acme.com/campus/jobs",
            verify_report={"batch_dir": str(bdir_cand)},
        )
        self.assertTrue(res["checked"])
        self.assertTrue(res["blocked"])
        self.assertEqual(res["warnings"][0]["peer_source_id"], "acme_social")
        self.assertEqual(res["warnings"][0]["overlap_ratio"], 1.0)

    def test_repair_approval_loop_and_b_class_reprobe_suggestion(self) -> None:
        pkg = self._build_jobs_pkg()
        self.service.register_package_version(pkg, activate=True)

        # Case A -> awaiting_approval (0 live HTTP, active_version stays v1) -> approve_candidate_package activates v2
        bad_a = self.service.run_source(
            "demo_jobs",
            run_cfg={"base_url_override": self.base_url, "reset_mock_server": True},
            clean_overrides={"per_id_field_overrides": {"J02": {"require": {"source": "detail", "path": "qualifications"}}}},
        )
        reqs_before = self.srv.official_request_count
        rep_a = self.orch.run_repair_triage(source_id="demo_jobs", batch_id=bad_a["run_id"])
        self.assertEqual(rep_a["status"], "awaiting_approval")
        self.assertEqual(self.srv.official_request_count, reqs_before)
        self.assertEqual(self.service.store.read()["sources"]["demo_jobs"]["active_version"], "v1")

        sid_a = rep_a["session_id"]
        det_a = self.orch.wb.get_session_detail(sid_a)
        self.assertIsNotNone(det_a["pending_approval"])

        app_res = self.orch.approve_candidate_package(sid_a, action="verify_and_activate", base_url_override=self.base_url)
        self.assertEqual(app_res["status"], "approved")
        self.assertEqual(app_res["new_version"], "v2")
        self.assertEqual(self.service.store.read()["sources"]["demo_jobs"]["active_version"], "v2")
        self.assertIsNone(self.orch.wb.get_session_detail(sid_a)["pending_approval"])

        # Case B -> reprobe_suggestion emitted
        self.srv.set_variant("A05_dup_cursor")
        bad_b = self.service.run_source("demo_jobs", run_cfg={"base_url_override": self.base_url, "reset_mock_server": True})
        rep_b = self.orch.run_repair_triage(source_id="demo_jobs", batch_id=bad_b["run_id"])
        self.assertEqual(rep_b["report"]["category"], "B")
        det_b = self.orch.wb.get_session_detail(rep_b["session_id"])
        self.assertEqual(len(det_b["reprobe_suggestions"]), 1)

    def test_fields_offline_update_found_and_missing(self) -> None:
        pkg = self._build_jobs_pkg("fields_jobs_v1")
        self.service.register_package_version(pkg, activate=True)
        ok_b = self.service.run_source("demo_jobs", run_cfg={"base_url_override": self.base_url, "reset_mock_server": True})
        self.assertEqual(ok_b["exit_code"], 0)

        # 1. Field exists in raw payload (use 'requirement' -> alias/exact)
        reqs_before = self.srv.official_request_count
        f_ok = self.orch.run_field_update(
            source_id="demo_jobs",
            field_request="新增原始 requirement 字段",
            field_name="raw_requirement",
            raw_path="requirement",
        )
        self.assertEqual(f_ok["status"], "awaiting_approval")
        self.assertTrue(f_ok["field_found"])
        self.assertEqual(f_ok["after_metrics"]["site_requests"], 0)
        self.assertEqual(self.srv.official_request_count, reqs_before)

        # 2. Field missing from raw payload -> blocked + reprobe_suggestion
        f_miss = self.orch.run_field_update(
            source_id="demo_jobs",
            field_request="新增不存在字段 nonexistent_xyz",
            field_name="nonexistent_xyz",
        )
        self.assertEqual(f_miss["status"], "blocked")
        self.assertFalse(f_miss["field_found"])
        det_m = self.orch.wb.get_session_detail(f_miss["session_id"])
        self.assertEqual(len(det_m["reprobe_suggestions"]), 1)

    def test_curate_template_from_session(self) -> None:
        iso_root = self.tmp / "iso_cur"
        shutil.copytree(ROOT / "agents", iso_root / "agents")
        iso_svc = PlatformService(iso_root, data_dir=self.tmp / "iso_data")
        iso_orch = CollaborativeOrchestrator(iso_svc)

        sess = iso_orch.wb.create_session(title="custom site", target={"source_id": "custom_x", "domain": "recruitment"})
        sid = sess["session_id"]
        tkt = iso_orch.wb.dispatch_ticket(sid, actor_role="controller", target_role="probe", purpose="探测")
        plan_file = Path(tkt["out_dir"]) / "plan.json"
        write_json(plan_file, {"site_config": {"base_url": "https://x.example.com", "page_endpoint": "/api"}, "mapping_hint": {"job_id": {"source": "list", "path": "id"}}})
        iso_orch.wb.record_decision(sid, role="probe", ticket_id=tkt["ticket_id"], decision="探测完成", basis="测试", artifact_refs=[str(plan_file)])
        iso_orch.wb.record_session_event(
            sid,
            "template_curation_suggestion",
            {"source_id": "custom_x", "target_role": "probe", "kind": "composite", "name": "custom_x_tpl", "version": "v1", "plan_path": str(plan_file), "reason": "非标站点"},
        )
        cur = iso_orch.curate_template_from_session(sid)
        self.assertTrue(cur["report"]["admitted"])
        self.assertTrue((iso_root / "agents" / "probe" / "templates" / "composite" / "custom_x_tpl" / "v1" / "main.py").exists())


if __name__ == "__main__":
    unittest.main()
