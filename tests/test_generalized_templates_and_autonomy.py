"""Tests for generalized templates, item_cursor/offset_query pagination, fallback title derivation, and smart probe tools."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from plain_data_layer.agents.blueprint import classify_probe_blueprint
from plain_data_layer.agents.local_scheduler import decide_dispatch_strategy
from plain_data_layer.agents.tool_loop import AgentToolExecutor
from plain_data_layer.runner.clean import run_clean
from plain_data_layer.runner.collect import parse_list_response, run_collection, seed_tasks
from plain_data_layer.runner.utils import write_json, write_jsonl

ROOT = Path(__file__).resolve().parents[1]


class _MockServerHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        pu = urlparse(self.path)
        qs = parse_qs(pu.query)
        if pu.path == "/flash":
            mt = (qs.get("max_time") or [""])[0]
            if not mt:
                rows = [
                    {"id": "201", "time": "2026-12-31 15:10:00", "data": {"title": "", "content": "【重磅快讯】第一条内容。"}},
                    {"id": "202", "time": "2026-12-31 15:05:00", "data": {"title": "", "content": "第二条快讯首句。后续细节。"}},
                ]
            elif mt == "2026-12-31 15:05:00":
                rows = [
                    {"id": "203", "time": "2026-12-31 15:00:00", "data": {"title": "", "vip_title": "VIP 标题", "content": ""}},
                ]
            else:
                rows = []
            body = json.dumps({"status": 200, "data": rows}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return

        if pu.path == "/articles":
            skip = int((qs.get("skip") or ["0"])[0])
            if skip == 0:
                rows = [{"id": "a1", "title": "A1"}, {"id": "a2", "title": "A2"}]
            elif skip == 2:
                rows = [{"id": "a3", "title": "A3"}, {"id": "a4", "title": "A4"}]
            else:
                rows = []
            body = json.dumps({"data": rows, "total": 4}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return

        if pu.path == "/page.html":
            html = '<html><head><title>Demo</title></head><body><script src="/app_flash.js"></script><script src="/moment.min.js"></script></body></html>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))
            return

        if pu.path == "/app_flash.js":
            js = 'const API="https://flash-api.example.com/get_flash_list?channel=-8200";const HDR={"x-app-id":"TESTAPP123","x-version":"1.0.0"};'
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.end_headers()
            self.wfile.write(js.encode("utf-8"))
            return

        self.send_response(404)
        self.end_headers()


class TestGeneralizedTemplatesAndAutonomy(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _MockServerHandler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_item_cursor_parse_and_scheduler_and_blueprint(self) -> None:
        site_cfg = {
            "base_url": self.base_url,
            "http_method": "GET",
            "first_page_format": "json",
            "page_endpoint": "/flash",
            "items_path": "data",
            "item_id_field": "id",
            "pagination": {
                "mode": "item_cursor",
                "cursor_param": "max_time",
                "cursor_source_field": "time",
                "cursor_selector": "min",
                "direction": "older",
                "max_pages": 3,
            },
        }
        seeds = seed_tasks(site_cfg, {"scope": {"mode": "window", "pages": 2}})
        self.assertEqual(len(seeds), 1)
        self.assertTrue(seeds[0]["input"]["start"])

        raw1 = json.dumps({"data": [{"id": "1", "time": "2026-12-31 15:10:00"}, {"id": "2", "time": "2026-12-31 15:05:00"}]})
        p1 = parse_list_response(seeds[0], raw1, site_cfg, 200)
        self.assertTrue(p1["has_next"])
        self.assertEqual(p1["next_cursor"], "2026-12-31 15:05:00")

        # Non-advancing cursor stops cleanly
        p_same = parse_list_response({"input": {"cursor": "2026-12-31 15:05:00"}}, raw1, site_cfg, 200)
        self.assertFalse(p_same["has_next"])
        self.assertIsNone(p_same["next_cursor"])

        # Blueprint & scheduler
        bp = classify_probe_blueprint({"ready_for_build": True, "ats_detected": "item_cursor_stream", "site_config": site_cfg})
        self.assertTrue(bp["supported"])
        sched = decide_dispatch_strategy(site_cfg, target={"domain": "news", "scope": {"mode": "window"}}, nodes=[{"node_id": "n1", "enabled": True}, {"node_id": "n2", "enabled": True}])
        self.assertEqual(sched["list_mode"], "serial")

    def test_offset_query_seed_and_tool_verify_two_pages(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdl_tl_") as tmp:
            work = Path(tmp) / "work"
            out = work / "out"
            out.mkdir(parents=True)
            tkt = {"ticket_id": "t1", "work_dir": str(work), "out_dir": str(out), "authorized_inputs": []}
            ex = AgentToolExecutor(project_root=ROOT, role="probe", ticket=tkt)

            # inspect_template reads recipe.json & README.md
            it_res = ex.execute("inspect_template", {"name": "item_cursor_stream", "kind": "composite"})
            self.assertTrue(it_res["ok"])
            self.assertEqual(it_res["recipe"]["strategy_id"], "item_cursor_stream")

            # search_page_scripts discovers API URL and x-app-id from app_flash.js (skipping moment.min.js)
            sp_res = ex.execute("search_page_scripts", {"url": f"{self.base_url}/page.html", "keywords": ["get_flash_list"]})
            self.assertTrue(sp_res["ok"])
            self.assertTrue(any("get_flash_list" in u for u in sp_res["candidate_api_urls"]))
            self.assertTrue(any(h["header"].lower() == "x-app-id" for h in sp_res["header_clues"]))
            self.assertFalse(any("moment" in s for s in sp_res["scanned_scripts"]))

            # verify_two_pages with item_cursor
            v_cur = ex.execute("verify_two_pages", {
                "site_config": {
                    "base_url": self.base_url,
                    "page_endpoint": "/flash",
                    "items_path": "data",
                    "item_id_field": "id",
                    "pagination": {"mode": "item_cursor", "cursor_param": "max_time", "cursor_source_field": "time", "cursor_selector": "min", "direction": "older"},
                },
                "template_ref": "probe/composite/item_cursor_stream/v1",
                "ats_detected": "item_cursor_stream",
            })
            self.assertTrue(v_cur["ok"])
            self.assertEqual(v_cur["page1_count"], 2)
            self.assertEqual(v_cur["page2_count"], 1)

            # verify_two_pages with offset_query
            v_off = ex.execute("verify_two_pages", {
                "site_config": {
                    "base_url": self.base_url,
                    "page_endpoint": "/articles",
                    "items_path": "data",
                    "total_path": "total",
                    "item_id_field": "id",
                    "pagination": {"mode": "offset_query", "offset_param": "skip", "limit_param": "take", "offset_step": 2, "start_offset": 0},
                },
                "template_ref": "probe/composite/offset_skip_take_api/v1",
            })
            self.assertTrue(v_off["ok"])
            self.assertEqual(v_off["page1_count"], 2)
            self.assertEqual(v_off["page2_count"], 2)

    def test_clean_fallback_paths_and_derive_title(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdl_cln_") as tmp:
            pkg_dir = Path(tmp) / "pkg"
            (pkg_dir / "rules").mkdir(parents=True)
            bdir = Path(tmp) / "batch"
            bdir.mkdir(parents=True)
            records = [
                {"record_id": "s:1", "source_id": "s", "business_id": "1", "kind": "list", "location": "raw:1", "payload": {"id": "1", "data": {"title": "", "content": "【重磅】公司公告回购股份。"}}},
                {"record_id": "s:2", "source_id": "s", "business_id": "2", "kind": "list", "location": "raw:2", "payload": {"id": "2", "data": {"title": "", "vip_title": "VIP 独家观点", "content": ""}}},
                {"record_id": "s:3", "source_id": "s", "business_id": "3", "kind": "list", "location": "raw:3", "payload": {"id": "3", "data": {"title": "", "content": "央行今日开展逆回购操作。后续市场流动性保持充裕。"}}},
                {"record_id": "s:4", "source_id": "s", "business_id": "4", "kind": "list", "location": "raw:4", "payload": {"id": "4", "data": {"title": "", "name": "美国非农就业人数", "content": ""}}},
            ]
            write_jsonl(bdir / "records.jsonl", records)
            write_jsonl(bdir / "tasks.jsonl", [])
            write_json(pkg_dir / "rules" / "mapping.json", {"fields": {
                "news_id": {"source": "list", "path": "id"},
                "title": {
                    "source": "list",
                    "path": "data.title",
                    "fallback_paths": ["data.vip_title", "data.name"],
                    "derive_title_from": "data.content",
                    "max_len": 40,
                },
            }})
            write_json(pkg_dir / "rules" / "keywords.json", {"terms": []})
            run_clean(
                pkg_dir,
                {"source_id": "s", "key": ["source_id", "news_id"], "fields": {"news_id": "string", "title": "string"}},
                bdir,
            )
            from plain_data_layer.runner.utils import read_jsonl as _read_jsonl
            titles = {r["news_id"]: r["title"] for r in _read_jsonl(bdir / "clean.jsonl")}
            self.assertEqual(titles["1"], "重磅")
            self.assertEqual(titles["2"], "VIP 独家观点")
            self.assertEqual(titles["3"], "央行今日开展逆回购操作。")
            self.assertEqual(titles["4"], "美国非农就业人数")

    def test_new_template_unit_tests_pass(self) -> None:
        test_files = [
            ROOT / "agents/probe/templates/composite/static_header_json_api/v1/tests/test_main.py",
            ROOT / "agents/probe/templates/composite/item_cursor_stream/v1/tests/test_main.py",
            ROOT / "agents/probe/templates/composite/offset_skip_take_api/v1/tests/test_main.py",
            ROOT / "agents/probe/templates/composite/ssr_html_list/v1/tests/test_main.py",
            ROOT / "agents/probe/templates/composite/js_data_script_feed/v1/tests/test_main.py",
            ROOT / "agents/clean/templates/basic/fallback_title_derive/v1/tests/test_main.py",
        ]
        for tf in test_files:
            proc = subprocess.run([sys.executable, str(tf)], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, msg=f"{tf}: {proc.stderr}")


if __name__ == "__main__":
    unittest.main()
