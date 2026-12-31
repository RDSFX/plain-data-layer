"""Tests for pure-stdlib pagination decision engine, wave runner integration, and HTTP APIs."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.platform.server import create_server
from plain_data_layer.runner.engine import run
from plain_data_layer.runner.packager import build_package
from plain_data_layer.runner.pagination_scheduler import (
    PaginationScheduler,
    compute_actual_metrics,
)


class TestPaginationDecision(unittest.TestCase):
    def test_all_decision_branches(self) -> None:
        s_multi = PaginationScheduler("src_a", None, ("n1", "n2", "n3"))
        self.assertEqual(s_multi.decide("c1", 10, dependent=True).reason, "dependent")
        self.assertEqual(s_multi.decide("c2", 10, observe_only=True).reason, "observe_only")
        self.assertEqual(s_multi.decide("c3", 1).reason, "single_page")
        self.assertEqual(s_multi.decide("c4", None).reason, "unknown_range")
        # Default min_parallel_pages for 3 nodes is 16
        self.assertEqual(s_multi.decide("c5", 8).reason, "below_threshold")
        # Cold-start parallel when >= 16 pages
        d_par = s_multi.decide("c6", 20)
        self.assertEqual(d_par.reason, "parallel")
        self.assertEqual(d_par.window_size, 3)

        # Single node always returns single_route
        s_one = PaginationScheduler("src_b", None, ("n1",))
        self.assertEqual(s_one.decide("default", 30).reason, "single_route")

        # Non-independent source returns serial_only
        s_dep = PaginationScheduler("src_c", None, ("n1", "n2"), independent=False)
        self.assertEqual(s_dep.decide("default", 30).reason, "serial_only")

        # Explicit min_parallel_pages=1 allows parallel for 3+ pages
        s_two = PaginationScheduler("src_d", None, ("n1", "n2"), {"min_parallel_pages": 1})
        self.assertEqual(s_two.decide("s1", 2).reason, "short_range")
        d2 = s_two.decide("s2", 4)
        self.assertEqual(d2.reason, "parallel")
        self.assertEqual(d2.window_size, 2)

    def test_compute_actual_metrics_peak_concurrency(self) -> None:
        serial_atts = [
            {"node_id": "n1", "start_ms": 0, "end_ms": 100, "duration_ms": 100},
            {"node_id": "n1", "start_ms": 110, "end_ms": 210, "duration_ms": 100},
        ]
        m_s = compute_actual_metrics(serial_atts, expected_total=20, unique_count=20, pages=2)
        self.assertEqual(m_s["mode"], "serial")
        self.assertEqual(m_s["peak_concurrency"], 1)
        self.assertEqual(m_s["remaining_gap"], 0)

        par_atts = [
            {"node_id": "n1", "start_ms": 0, "end_ms": 150, "duration_ms": 150},
            {"node_id": "n2", "start_ms": 10, "end_ms": 160, "duration_ms": 150},
            {"node_id": "n3", "start_ms": 20, "end_ms": 170, "duration_ms": 150},
        ]
        m_p = compute_actual_metrics(par_atts, expected_total=30, unique_count=25, pages=3)
        self.assertEqual(m_p["mode"], "parallel")
        self.assertEqual(m_p["peak_concurrency"], 3)
        self.assertEqual(m_p["remaining_gap"], 5)
        self.assertEqual(m_p["tasks_by_node"], {"n1": 1, "n2": 1, "n3": 1})

    def test_end_to_end_wave_execution_and_http_apis(self) -> None:
        class PagMockHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                pno = int(body.get("page", 1))
                time.sleep(0.06)
                items = [
                    {"id": f"J{pno}_1", "title": f"岗位{pno}A", "city": "深圳", "require": "Python"},
                    {"id": f"J{pno}_2", "title": f"岗位{pno}B", "city": "北京", "require": "SQL"},
                ]
                raw = json.dumps({"total": 10, "items": items}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        mock_srv = HTTPServer(("127.0.0.1", 0), PagMockHandler)
        mock_port = mock_srv.server_address[1]
        threading.Thread(target=mock_srv.serve_forever, daemon=True).start()

        try:
            with tempfile.TemporaryDirectory(prefix="pdl_pagdec_") as tmp:
                tmp_path = Path(tmp)
                pkg = tmp_path / "pag_demo_v1"
                target = {
                    "source_id": "pag_demo",
                    "name": "分页决策测试源",
                    "domain": "recruitment",
                    "target_version": 1,
                    "url": f"http://127.0.0.1:{mock_port}/api/jobs",
                    "key": ["source_id", "job_id"],
                    "scope": {"mode": "snapshot"},
                    "fields": {"job_id": "string", "title": "string", "cities": "string[]", "require": "string"},
                }
                site_cfg = {
                    "base_url": f"http://127.0.0.1:{mock_port}",
                    "http_method": "POST",
                    "first_page_format": "json",
                    "page_endpoint": "/api/jobs",
                    "request_body_template": {"page": 1},
                    "page_body_key": "page",
                    "page_base": 1,
                    "items_path": "items",
                    "total_path": "total",
                    "item_id_field": "id",
                    "details_required": False,
                    "pagination": {"mode": "offset_auto", "max_pages": 10},
                }
                mapping_cfg = {
                    "rule_version": "v1",
                    "fields": {
                        "job_id": {"source": "list", "path": "id"},
                        "title": {"source": "list", "path": "title"},
                        "cities": {"source": "list", "path": "city"},
                        "require": {"source": "list", "path": "require"},
                    },
                }
                build_package(
                    pkg,
                    target=target,
                    site_cfg=site_cfg,
                    dispatch_cfg={"list_mode": "parallel", "list_parallelism": 2, "details_parallelism": 1, "local_fallback": 1},
                    mapping_cfg=mapping_cfg,
                    required_capabilities=["http"],
                )

                # 1. Direct runner invocation with 2 mock nodes & min_parallel_pages=1 -> parallel wave!
                res = run(
                    pkg,
                    {
                        "capabilities": ["http"],
                        "nodes": [
                            {"node_id": "n1", "enabled": True, "capabilities": ["http"]},
                            {"node_id": "n2", "enabled": True, "capabilities": ["http"]},
                        ],
                        "pagination_scheduling": {"min_parallel_pages": 1},
                    },
                    tmp_path / "out_direct",
                )
                self.assertEqual(res["exit_code"], 0)
                pd = res["pagination_decision"]
                self.assertEqual(pd["decisions"][0]["mode"], "parallel")
                self.assertEqual(pd["decisions"][0]["window_size"], 2)
                self.assertGreaterEqual(pd["decisions"][0]["actual"]["peak_concurrency"], 2)
                self.assertEqual(pd["decisions"][0]["actual"]["pages"], 5)

                # 2. HTTP platform API: preview & config update
                srv, svc = create_server(ROOT, host="127.0.0.1", port=0, data_dir=tmp_path / "pdata", enable_pg=False)
                svc.register_package_version(pkg, trusted_sample=True, activate=True)
                p_port = srv.server_address[1]
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                try:
                    base = f"http://127.0.0.1:{p_port}"
                    prev = json.loads(urllib.request.urlopen(base + "/api/sources/pag_demo/pagination-preview", timeout=5).read().decode("utf-8"))
                    self.assertIn("preview", prev)
                    self.assertIn("decisions", prev["preview"])

                    upd_req = urllib.request.Request(
                        base + "/api/sources/pag_demo/pagination-config",
                        data=json.dumps({"min_parallel_pages": 2, "request_delay_sec": 0.2}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    upd = json.loads(urllib.request.urlopen(upd_req, timeout=5).read().decode("utf-8"))
                    self.assertEqual(upd["pagination_scheduling"]["min_parallel_pages"], 2)
                    self.assertEqual(upd["pagination_scheduling"]["request_delay_sec"], 0.2)

                    # 3. Direct dispatch of 分页决策 Agent (`schedule`) in Agent Workbench
                    sess_req = urllib.request.Request(
                        base + "/api/agent/sessions",
                        data=json.dumps({"title": "分页决策测试"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    sess = json.loads(urllib.request.urlopen(sess_req, timeout=5).read().decode("utf-8"))
                    sid = sess["session_id"]

                    msg_req = urllib.request.Request(
                        base + f"/api/agent/sessions/{sid}/message",
                        data=json.dumps({"task_kind": "pagination_decide", "source_id": "pag_demo"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    pd_res = json.loads(urllib.request.urlopen(msg_req, timeout=5).read().decode("utf-8"))
                    self.assertEqual(pd_res["status"], "completed")
                    self.assertTrue(pd_res["ticket_id"].startswith("tkt_schedule_"))

                    sdet = json.loads(urllib.request.urlopen(base + f"/api/agent/sessions/{sid}", timeout=5).read().decode("utf-8"))
                    sub = sdet["subsessions"][pd_res["ticket_id"]]
                    self.assertEqual(sub["role"], "schedule")
                    self.assertIn("decisions", sub["pagination_decision"])

                    # 4. Run with record_pagination_session=True creates receipt WITHOUT touching agent_invocations (A09!)
                    run_req = urllib.request.Request(
                        base + "/api/sources/pag_demo/run",
                        data=json.dumps({"record_pagination_session": True}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    r_out = json.loads(urllib.request.urlopen(run_req, timeout=20).read().decode("utf-8"))
                    self.assertEqual(r_out["exit_code"], 0)
                    self.assertTrue(r_out.get("pagination_session_id"))
                    self.assertEqual(len(svc.store.read().get("agent_invocations", [])), 0)
                finally:
                    srv.shutdown()
                    srv.server_close()
        finally:
            mock_srv.shutdown()
            mock_srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
