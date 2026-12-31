"""Tests for generalized intake pipeline: neutral defaults, SSR/HTML table extractors,
Form POST, GraphQL nested pagination, POST cursor, single-page exhaustion, 0-item ReAct recovery,
and js_reverse offline decrypt tool."""

from __future__ import annotations

import base64
import json
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.agents.orchestrations import BUILTIN_ORCHESTRATIONS
from plain_data_layer.agents.runtime import CollaborativeOrchestrator
from plain_data_layer.agents.tool_loop import AgentToolExecutor
from plain_data_layer.platform.service import PlatformService
from plain_data_layer.runner.cdp_runtime import _mutate_page2_request, verify_http_api_downgrade
from plain_data_layer.runner.clean import run_clean
from plain_data_layer.runner.collect import run_collection
from plain_data_layer.runner.inspect import run_inspect
from plain_data_layer.runner.packager import build_package
from plain_data_layer.runner.utils import (
    extract_embedded_json,
    extract_html_table_rows,
    extract_ssr_json_candidates,
)


class _GeneralMockHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:
        u = urlsplit(self.path)
        if u.path == "/ssr":
            html = (
                '<!doctype html><html><head>'
                '<script id="__NEXT_DATA__" type="application/json">'
                '{"props":{"pageProps":{"list":[{"id":"S1","name":"Alpha"},{"id":"S2","name":"Beta"}],"total":2}}}'
                '</script></head><body>ok</body></html>'
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return
        if u.path == "/table":
            html = (
                "<html><body><table>"
                "<tr><th>code</th><th>name</th><th>price</th></tr>"
                "<tr><td>0001</td><td>ItemA</td><td>10.5</td></tr>"
                "<tr><td>0002</td><td>ItemB</td><td>20.0</td></tr>"
                "</table></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return
        if u.path == "/single_no_total":
            body = json.dumps({"items": [{"id": "X1", "title": "One"}, {"id": "X2", "title": "Two"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if u.path == "/jsonp_api":
            qs = parse_qs(u.query)
            p = int((qs.get("page") or ["1"])[0])
            rows = (
                [{"id": "J1", "title": "A"}, {"id": "J2", "title": "B"}]
                if p == 1
                else [{"id": "J3", "title": "C"}, {"id": "J4", "title": "D"}]
            )
            body = f'cb_fn({json.dumps({"items": rows, "total": 4})});'.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length).decode("utf-8")
        u = urlsplit(self.path)
        if u.path == "/form_list":
            qs = parse_qs(raw)
            p = int((qs.get("page") or ["1"])[0])
            rows = (
                [{"id": "F1", "title": "Form1"}, {"id": "F2", "title": "Form2"}]
                if p == 1
                else [{"id": "F3", "title": "Form3"}, {"id": "F4", "title": "Form4"}]
            )
            body = json.dumps({"items": rows, "total": 4}).encode("utf-8")
        elif u.path == "/graphql":
            data = json.loads(raw)
            p = int((data.get("variables") or {}).get("page") or 1)
            rows = (
                [{"id": "G1", "title": "GQL1"}, {"id": "G2", "title": "GQL2"}]
                if p == 1
                else [{"id": "G3", "title": "GQL3"}, {"id": "G4", "title": "GQL4"}]
            )
            body = json.dumps({"data": {"search": {"items": rows, "total": 4}}}).encode("utf-8")
        elif u.path == "/cursor_post":
            data = json.loads(raw)
            cur = data.get("after")
            if not cur:
                body = json.dumps({"items": [{"id": "C1", "title": "Cur1"}], "next": "tok2", "has_next": True, "total": 2}).encode("utf-8")
            else:
                body = json.dumps({"items": [{"id": "C2", "title": "Cur2"}], "next": None, "has_next": False, "total": 2}).encode("utf-8")
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestIntakeGeneralization(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.srv = HTTPServer(("127.0.0.1", 0), _GeneralMockHandler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        cls.th = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.th.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()
        cls.srv.server_close()

    def test_intake_orchestration_has_no_hardcoded_recruitment_defaults(self) -> None:
        intake = next(o for o in BUILTIN_ORCHESTRATIONS if o["orch_id"] == "orch_intake_full")
        fields = {f["key"]: f for f in intake["prompt_template"]["fields"]}
        self.assertEqual(fields["url"]["default"], "")
        self.assertEqual(fields["goal_text"]["default"], "")
        self.assertNotIn("enable_js_reverse", fields)
        s_js = next(s for s in intake["steps"] if s["role"] == "js_reverse")
        self.assertTrue(s_js["enabled"])

    def test_ssr_and_html_table_extractors(self) -> None:
        html_win = '<html><script>window.__INITIAL_STATE__ = {"items": [{"id":"W1","title":"Win1"},{"id":"W2","title":"Win2"}], "meta": {"x": "{}"}};</script></html>'
        cands = extract_ssr_json_candidates(html_win)
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["selector"], "window.__INITIAL_STATE__")
        parsed = extract_embedded_json(html_win, "window.__INITIAL_STATE__")
        self.assertEqual(len(parsed["items"]), 2)

        html_tbl = (
            "<table><tr><th>id</th><th>title</th></tr>"
            "<tr><td>T1</td><td>Row1</td></tr><tr><td>T2</td><td>Row2</td></tr></table>"
        )
        rows = extract_html_table_rows(html_tbl)
        self.assertEqual(rows, [{"id": "T1", "title": "Row1"}, {"id": "T2", "title": "Row2"}])

    def test_mutate_page2_and_single_page_no_total(self) -> None:
        u2, b2, meta_f = _mutate_page2_request(f"{self.base}/form_list", "POST", "page=1&size=2")
        self.assertEqual(u2, f"{self.base}/form_list")
        self.assertEqual(meta_f["kind"], "form_page")
        self.assertIn("page=2", b2 or "")

        _, b_gql, meta_g = _mutate_page2_request(
            f"{self.base}/graphql",
            "POST",
            json.dumps({"query": "{search{items{id}}}", "variables": {"page": 1}}),
        )
        self.assertEqual(meta_g["param"], "variables.page")
        self.assertEqual(json.loads(b_gql or "{}")["variables"]["page"], 2)

        single = verify_http_api_downgrade(
            {"url": f"{self.base}/single_no_total", "method": "GET", "req_headers": {}},
            entry_url=f"{self.base}/single_no_total",
            domain="general",
        )
        self.assertTrue(single["ok"], single)
        self.assertEqual(single["site_config"]["pagination"], {"mode": "page", "pages": [1]})

    def test_collect_form_graphql_cursor_ssr_html_table(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdl_gen_") as tmp:
            tpath = Path(tmp)
            cases = [
                (
                    "form_src",
                    {
                        "base_url": self.base,
                        "http_method": "POST",
                        "body_format": "form",
                        "first_page_format": "json",
                        "page_endpoint": "/form_list",
                        "request_body_template": {"page": 1, "size": 2},
                        "page_body_key": "page",
                        "items_path": "items",
                        "total_path": "total",
                        "item_id_field": "id",
                        "pagination": {"mode": "offset_auto", "max_pages": 5},
                    },
                    4,
                ),
                (
                    "gql_src",
                    {
                        "base_url": self.base,
                        "http_method": "POST",
                        "first_page_format": "json",
                        "page_endpoint": "/graphql",
                        "request_body_template": {"query": "q", "variables": {"page": 1}},
                        "page_body_key": "variables.page",
                        "items_path": "data.search.items",
                        "total_path": "data.search.total",
                        "item_id_field": "id",
                        "pagination": {"mode": "offset_auto", "max_pages": 5},
                    },
                    4,
                ),
                (
                    "cursor_post_src",
                    {
                        "base_url": self.base,
                        "http_method": "POST",
                        "first_page_format": "json",
                        "start_endpoint": "/cursor_post",
                        "cursor_endpoint": "/cursor_post",
                        "cursor_body_key": "after",
                        "request_body_template": {"after": ""},
                        "items_path": "items",
                        "total_path": "total",
                        "next_path": "next",
                        "has_next_path": "has_next",
                        "item_id_field": "id",
                        "pagination": {"mode": "cursor", "max_pages": 5},
                    },
                    2,
                ),
                (
                    "ssr_src",
                    {
                        "base_url": self.base,
                        "http_method": "GET",
                        "first_page_format": "embedded_json",
                        "selector": "script#__NEXT_DATA__",
                        "page_endpoint": "/ssr",
                        "items_path": "props.pageProps.list",
                        "total_path": "props.pageProps.total",
                        "item_id_field": "id",
                        "pagination": {"mode": "page", "pages": [1]},
                    },
                    2,
                ),
                (
                    "tbl_src",
                    {
                        "base_url": self.base,
                        "http_method": "GET",
                        "first_page_format": "html_table",
                        "page_endpoint": "/table",
                        "items_path": "items",
                        "item_id_field": "code",
                        "pagination": {"mode": "page", "pages": [1]},
                    },
                    2,
                ),
            ]
            for sid, sc, expected_cnt in cases:
                pkg = tpath / f"pkg_{sid}"
                bdir = tpath / f"batch_{sid}"
                bdir.mkdir(parents=True, exist_ok=True)
                req_pages = 2 if (expected_cnt == 4 or sid == "cursor_post_src") else 1
                target = {
                    "source_id": sid,
                    "target_version": 1,
                    "url": self.base,
                    "domain": "general",
                    "key": ["source_id", "item_id"],
                    "scope": {"mode": "window", "pages": req_pages},
                    "fields": {"item_id": "string"},
                    "max_missing": {"item_id": 0},
                    "coverage": {"basis": "pages", "required": req_pages},
                }
                id_path = sc["item_id_field"]
                build_package(
                    pkg,
                    target=target,
                    site_cfg=sc,
                    dispatch_cfg={"list_mode": "serial", "list_parallelism": 1, "details_parallelism": 1},
                    mapping_cfg={"rule_version": "v1", "fields": {"item_id": {"source": "list", "path": id_path}}},
                    keywords_cfg={"rule_version": "v1", "terms": [], "fields": []},
                    flow_version="v1",
                    template_versions={"probe": "p", "build": "b", "schedule": "s", "execute": "e", "clean": "c", "inspect": "i"},
                    required_capabilities=["http"],
                )
                csum = run_collection(pkg, target, sc, {"details_parallelism": 1}, {"capabilities": ["http"]}, bdir)
                self.assertTrue(csum["completed"], (sid, csum))
                cl = run_clean(pkg, target, bdir)
                q = run_inspect(pkg, target, bdir, csum, cl, check_expected=False)
                self.assertEqual(q["exit_code"], 0, (sid, q))
                self.assertEqual(q["unique_records"], expected_cnt, sid)

    def test_verify_two_pages_jsonp_and_cursor_and_js_decrypt_tool(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdl_tl_") as tmp:
            tpath = Path(tmp)
            out = tpath / "out"
            out.mkdir()
            ticket = {"ticket_id": "tkt_probe_x", "work_dir": str(tpath), "out_dir": str(out), "authorized_inputs": []}
            ex_probe = AgentToolExecutor(project_root=ROOT, role="probe", ticket=ticket)

            r_jp = ex_probe.execute(
                "verify_two_pages",
                {
                    "site_config": {
                        "base_url": self.base,
                        "page_endpoint": "/jsonp_api?cb=cb_fn&page=1",
                        "page_param": "page",
                        "items_path": "items",
                        "total_path": "total",
                        "item_id_field": "id",
                    }
                },
            )
            self.assertTrue(r_jp["ok"], r_jp)
            self.assertEqual(r_jp["unique_2pages_count"], 4)

            r_cur = ex_probe.execute(
                "verify_two_pages",
                {
                    "site_config": {
                        "base_url": self.base,
                        "http_method": "POST",
                        "page_endpoint": "/cursor_post",
                        "cursor_body_key": "after",
                        "request_body_template": {"after": ""},
                        "items_path": "items",
                        "next_path": "next",
                        "total_path": "total",
                        "item_id_field": "id",
                        "pagination": {"mode": "cursor"},
                    }
                },
            )
            self.assertTrue(r_cur["ok"], r_cur)
            self.assertEqual(r_cur["unique_2pages_count"], 2)

            ex_js = AgentToolExecutor(project_root=ROOT, role="js_reverse", ticket={"ticket_id": "tkt_js_x", "work_dir": str(tpath), "out_dir": str(out), "authorized_inputs": []})
            b64_ok = base64.b64encode(json.dumps({"hello": "world"}).encode("utf-8")).decode("ascii")
            r_dec = ex_js.execute("test_offline_decrypt", {"ciphertext": b64_ok, "algorithm": "base64_utf8"})
            self.assertTrue(r_dec["ok"])
            self.assertTrue(r_dec["is_json"])
            self.assertEqual(r_dec["json_top_keys"], ["hello"])

    def test_zero_item_cdp_tries_react_before_local_browser(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdl_zero_react_") as tmp:
            tpath = Path(tmp)
            iso = tpath / "repo"
            shutil.copytree(ROOT / "agents", iso / "agents")
            shutil.copytree(ROOT / "config" / "domains", iso / "config" / "domains")
            svc = PlatformService(iso, data_dir=tpath / "data")
            orch = CollaborativeOrchestrator(svc)
            sess, target = orch.prepare_intake_session(url="https://example.org/custom", goal_text="通用列表")
            t_probe = orch.wb.dispatch_ticket(sess["session_id"], actor_role="controller", target_role="probe", purpose="probe")

            recovered_plan = {
                "ok": True,
                "ready_for_build": True,
                "probe_react_recovered": True,
                "used_level": "L0",
                "page1_count": 2,
                "page2_count": 2,
                "first_ids": ["A", "B"],
                "site_config": {"base_url": self.base, "page_endpoint": "/jsonp_api?cb=cb_fn&page=1", "page_param": "page", "items_path": "items", "item_id_field": "id"},
            }
            fake_cdp = {
                "ok": False,
                "page_status": 200,
                "page_title": "Custom Page",
                "diagnostic": {"category": "ok"},
                "captured_item_count": 0,
                "captured_apis": [],
                "observed_requests": [{"url": f"{self.base}/jsonp_api", "method": "GET", "status": 200}],
                "page_html_snippet": "<html></html>",
            }
            with (
                mock.patch("plain_data_layer.agents.runtime.run_full_downgrade_probe", return_value=fake_cdp),
                mock.patch.object(orch, "_run_probe_react_fallback", return_value=recovered_plan) as m_react,
                mock.patch("plain_data_layer.agents.runtime._safe_http_get", return_value=(200, "text/html", "<html></html>")),
                mock.patch("plain_data_layer.agents.runtime._detect_chrome_available", return_value="/usr/bin/google-chrome"),
            ):
                res = orch.run_real_site_probe(
                    sess["session_id"],
                    t_probe,
                    entry_url="https://example.org/custom",
                    domain="general",
                    use_llm=True,
                )
            m_react.assert_called_once()
            self.assertTrue(res["plan"]["ready_for_build"])
            self.assertFalse(res["plan"].get("needs_local_browser", False))


if __name__ == "__main__":
    unittest.main()
