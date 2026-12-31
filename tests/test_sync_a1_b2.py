"""Tests for approved selective sync items: A1-A6, B1 aggregation dimensions, and B2 sing-box URL & chain proxy."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.agents.target import normalize_target
from plain_data_layer.platform.cron import BEIJING, ScheduleError, next_cron
from plain_data_layer.platform.server import create_server
from plain_data_layer.platform.service import PlatformService
from plain_data_layer.platform.singbox import build_singbox_config, parse_proxy_uris, parse_vless_uri
from plain_data_layer.runner.diagnostics import classify_http_response
from plain_data_layer.testkit import FixtureMockServer

FAKE_VLESS_RELAY = (
    "vless://11111111-2222-3333-4444-555555555555@198.51.100.10:443"
    "?encryption=none&flow=xtls-rprx-vision&security=reality&sni=example.com"
    "&fp=chrome&pbk=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA&sid=01234567&type=tcp&headerType=none#Relay_HK"
)
FAKE_VLESS_EXIT = (
    "vless://66666666-7777-8888-9999-aaaaaaaaaaaa@203.0.113.20:443"
    "?encryption=none&flow=xtls-rprx-vision&security=reality&sni=aws.amazon.com"
    "&fp=chrome&pbk=BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB&sid=89abcdef&type=tcp&headerType=none#Exit_TW"
)


class TestSelectiveSyncA1ToB2(unittest.TestCase):
    def test_A2_response_diagnostics(self) -> None:
        d1 = classify_http_response(403, '{"msg":"触发风控拦截，请完成人机验证"}')
        self.assertEqual(d1["category"], "human_verification")
        self.assertTrue(d1["stop_retry"])
        d2 = classify_http_response(429, "Too many requests")
        self.assertEqual(d2["category"], "rate_limited")
        self.assertFalse(d2["stop_retry"])
        d3 = classify_http_response(200, '{"items":[]}')
        self.assertEqual(d3["category"], "ok")

    def test_A6_cron_parser(self) -> None:
        base = datetime(2026, 12, 30, 8, 30, tzinfo=BEIJING)
        nxt = next_cron("0 9 * * *", base)
        self.assertEqual((nxt.year, nxt.month, nxt.day, nxt.hour, nxt.minute), (2026, 12, 30, 9, 0))
        with self.assertRaises(ScheduleError):
            next_cron("bad cron", base)

    def test_B2_singbox_url_import_chain_and_secret_isolation(self) -> None:
        label, out = parse_vless_uri(FAKE_VLESS_RELAY)
        self.assertEqual(label, "Relay_HK")
        self.assertEqual(out["type"], "vless")
        self.assertEqual(out["flow"], "xtls-rprx-vision")
        self.assertEqual(out["tls"]["reality"]["short_id"], "01234567")

        items = parse_proxy_uris(FAKE_VLESS_RELAY + "\n" + FAKE_VLESS_EXIT)
        self.assertEqual(len(items), 2)

        with tempfile.TemporaryDirectory(prefix="pdl_sb_") as tmp:
            svc = PlatformService(ROOT, data_dir=Path(tmp) / "data")
            r1 = svc.import_singbox_urls(FAKE_VLESS_RELAY, role="relay")
            r2 = svc.import_singbox_urls(FAKE_VLESS_EXIT, role="exit")
            relay_id = r1["imported"][0]["node_id"]
            exit_id = r2["imported"][0]["node_id"]

            # Public node list MUST NOT contain uuid/pbk/sid
            pub_text = str(svc.list_nodes())
            self.assertNotIn("11111111-2222-3333-4444-555555555555", pub_text)
            self.assertNotIn("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", pub_text)

            # Create chained proxy (relay -> exit via detour)
            ch = svc.create_chain_node(relay_node_id=relay_id, exit_node_id=exit_id, name="HK → TW")
            chain_id = ch["node"]["node_id"]
            self.assertEqual(ch["node"]["mode"], "chain")

            cfg = build_singbox_config(svc.list_nodes(), svc.singbox.load_private())
            assert cfg is not None
            chain_out = next(o for o in cfg["outbounds"] if o["tag"] == chain_id)
            self.assertEqual(chain_out["detour"], relay_id)
            self.assertEqual(chain_out["server"], "203.0.113.20")

            # Deleting referenced relay is blocked until chain is deleted
            with self.assertRaises(ValueError):
                svc.delete_node(relay_id)
            svc.delete_node(chain_id)
            svc.delete_node(relay_id)
            svc.delete_node(exit_id)

    def test_source_slug_and_async_sse_stream_no_mock_hijack(self) -> None:
        import json
        import threading
        import urllib.request
        dji_t = normalize_target(url="https://apply.careers.dji.com/social-recruitment/dji/170070#/", goal_text="大疆社招")["target"]
        self.assertEqual(dji_t["source_id"], "dji_jobs")
        shopee_t = normalize_target(url="https://app.mokahr.com/apply/shopee/2963#/jobs", goal_text="Shopee招聘")["target"]
        self.assertEqual(shopee_t["source_id"], "shopee_jobs")

        with FixtureMockServer() as mock_srv, tempfile.TemporaryDirectory(prefix="pdl_sse_") as tmp:
            srv, svc = create_server(ROOT, host="127.0.0.1", port=0, data_dir=Path(tmp) / "data", default_mock_base_url=mock_srv.base_url)
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                base = f"http://127.0.0.1:{port}"
                # Async intake on demo fixture -> returns 202 immediately, then SSE streams events to done
                req = urllib.request.Request(
                    base + "/api/agent/intake",
                    data=json.dumps({
                        "url": "https://jobs.example.org/open",
                        "goal_text": "采集该公司全部在招职位，每个岗位一条，需要职位名、工作地点和任职要求。",
                        "async": True,
                        "use_llm": False,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 202)
                    meta = json.loads(resp.read().decode("utf-8"))
                sid = meta["session_id"]

                # Stream SSE events until done
                events = []
                with urllib.request.urlopen(base + f"/api/agent/sessions/{sid}/stream", timeout=30) as sresp:
                    for raw_line in sresp:
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if line.startswith("data: "):
                            ev = json.loads(line[6:])
                            events.append(ev)
                            if ev.get("type") == "done":
                                break
                types = [e["type"] for e in events]
                self.assertIn("dispatch", types)
                self.assertIn("decision", types)
                self.assertEqual(types[-1], "done")

                # Verify ticket_id subsessions are grouped cleanly
                with urllib.request.urlopen(base + f"/api/agent/sessions/{sid}", timeout=5) as dresp:
                    detail = json.loads(dresp.read().decode("utf-8"))
                self.assertGreaterEqual(len(detail["subsession_order"]), 4)
                first_tid = detail["subsession_order"][0]
                self.assertTrue(first_tid.startswith("tkt_"))
                self.assertIn(first_tid, detail["subsessions"])

                # Session create + delete via HTTP API
                creq = urllib.request.Request(
                    base + "/api/agent/sessions",
                    data=json.dumps({"title": "测试新会话"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(creq, timeout=5) as cresp:
                    created = json.loads(cresp.read().decode("utf-8"))
                new_sid = created["session_id"]
                self.assertEqual(created["status"], "idle")

                dreq = urllib.request.Request(base + f"/api/agent/sessions/{new_sid}", method="DELETE")
                with urllib.request.urlopen(dreq, timeout=5) as delresp:
                    deleted = json.loads(delresp.read().decode("utf-8"))
                self.assertEqual(deleted["deleted"], new_sid)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_mokahr_clean_locations_and_html_strip(self) -> None:
        from plain_data_layer.runner.cdp_runtime import infer_job_mapping_from_sample
        from plain_data_layer.runner.clean import _normalize_value

        sample = {
            "id": "uuid-123",
            "title": "高级算法工程师",
            "locations": [{"country": "中国", "province": "广东省", "city": "深圳市"}],
            "jobDescription": "<p>职责：研发</p><p>要求：熟悉 Python &amp; SQL</p>",
        }
        mp = infer_job_mapping_from_sample(sample)
        self.assertEqual(mp["job_id"]["path"], "id")
        self.assertEqual(mp["cities"]["path"], "locations")
        self.assertTrue(mp["require"].get("strip_html"))

        ok_c, cities, _ = _normalize_value(sample["locations"], "string[]")
        self.assertTrue(ok_c)
        self.assertEqual(cities, ["深圳市"])

        ok_r, req_text, _ = _normalize_value(sample["jobDescription"], "string", strip_html=True)
        self.assertTrue(ok_r)
        self.assertIn("熟悉 Python & SQL", req_text)
        self.assertNotIn("<p>", req_text)

    def test_l0_post_json_downgrade_and_encrypted_detection(self) -> None:
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from plain_data_layer.runner.cdp_runtime import verify_http_api_downgrade
        from plain_data_layer.runner.collect import run_collection
        from plain_data_layer.runner.packager import build_package

        class ApiHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path == "/api/encrypted":
                    resp = {"data": "A" * 240}
                else:
                    pg = int(body.get("pageIndex", 1))
                    items = [
                        {"id": f"P{pg}_1", "title": f"工程师{pg}A", "city": "深圳", "requirement": "Python"},
                        {"id": f"P{pg}_2", "title": f"工程师{pg}B", "city": "上海", "requirement": "SQL"},
                    ]
                    resp = {"code": 0, "data": {"total": 4, "list": items}}
                raw = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = HTTPServer(("127.0.0.1", 0), ApiHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            # 1. Encrypted POST API must be identified as encrypted_response
            enc_res = verify_http_api_downgrade({
                "url": f"http://127.0.0.1:{port}/api/encrypted",
                "method": "POST",
                "post_data": json.dumps({"offset": 0, "limit": 30}),
            })
            self.assertFalse(enc_res["ok"])
            self.assertEqual(enc_res["result"], "encrypted_response")

            # 2. Plaintext POST JSON API must downgrade to L0 with page2_verified=True & runnable site_config
            plain_res = verify_http_api_downgrade({
                "url": f"http://127.0.0.1:{port}/api/jobs",
                "method": "POST",
                "post_data": json.dumps({"pageIndex": 1, "pageSize": 2}),
            })
            self.assertTrue(plain_res["ok"])
            self.assertTrue(plain_res["page2_verified"])
            self.assertEqual(plain_res["site_config"]["http_method"], "POST")
            self.assertEqual(plain_res["site_config"]["page_body_key"], "pageIndex")

            # 3. Verify runner executes the downgraded POST JSON site_config with 0 browser!
            with tempfile.TemporaryDirectory(prefix="pdl_post_") as tmp:
                pkg = Path(tmp) / "pkg"
                target = {
                    "source_id": "post_demo_jobs",
                    "domain": "recruitment",
                    "target_version": 1,
                    "url": f"http://127.0.0.1:{port}/api/jobs",
                    "key": ["source_id", "job_id"],
                    "scope": {"mode": "window", "pages": 2},
                    "fields": {"job_id": "string", "title": "string", "cities": "string[]", "require": "string"},
                }
                build_package(
                    pkg,
                    target=target,
                    site_cfg=plain_res["site_config"],
                    dispatch_cfg={"list_mode": "parallel", "details_parallelism": 1, "local_fallback": 1},
                    mapping_cfg={"rule_version": "v1", "fields": plain_res["mapping_hint"]},
                    required_capabilities=["http"],
                )
                bdir = Path(tmp) / "batch"
                bdir.mkdir()
                col = run_collection(pkg, target, plain_res["site_config"], {"details_parallelism": 1}, {"capabilities": ["http"]}, bdir)
                self.assertTrue(col["completed"])
                self.assertEqual(col["completed_pages"], 2)
                self.assertEqual(col["declared_total"], 4)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_js_reverse_optional_config_and_fingerprint(self) -> None:
        import base64
        from plain_data_layer.agents.config import CORE_AGENT_ROLES, validate_llm_config
        from plain_data_layer.runner.cdp_runtime import _extract_caller_from_stack, analyze_ciphertext_payload

        # 7 core roles configured, optional js_reverse omitted -> overall valid=True, js_reverse marked optional
        cfg = {
            "agents": {
                r: {"base_url": "https://api.example.com/v1", "api_key": "sk-test-12345678", "model": "gpt-4.1"}
                for r in CORE_AGENT_ROLES
            }
        }
        v = validate_llm_config(cfg)
        self.assertTrue(v["valid"])
        self.assertTrue(v["roles"]["js_reverse"]["optional"])
        self.assertFalse(v["roles"]["js_reverse"]["configured"])

        # Explicit check on js_reverse fails until configured
        v_explicit = validate_llm_config(cfg, roles=["js_reverse"])
        self.assertFalse(v_explicit["valid"])

        c = base64.b64encode(b"B" * 48).decode("ascii")
        ca = analyze_ciphertext_payload(c, "const out = CryptoJS.AES.decrypt(payload, key, {mode: CryptoJS.mode.CBC});")
        self.assertEqual(ca["encoding"], "base64")
        self.assertEqual(ca["decoded_bytes"], 48)
        self.assertTrue(ca["aes_block_aligned"])
        self.assertIn("CryptoJS", ca["js_crypto_signals"])

        caller = _extract_caller_from_stack("Error\n    at JSON.parse (<anonymous>:1:1)\n    at dec (https://static.dji.com/app.js:2:1024)")
        self.assertEqual(caller["script_url"], "https://static.dji.com/app.js")
        self.assertEqual((caller["line"], caller["column"]), (2, 1024))

    def test_l1_aes_cbc_response_decrypt_and_offset_auto_runner(self) -> None:
        import base64
        import html
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from plain_data_layer.runner.clean import run_clean
        from plain_data_layer.runner.collect import run_collection
        from plain_data_layer.runner.packager import build_package

        iv_str = "de7c21ed8d6f50fe"
        key_str = "068b077bc1080c69"

        def encrypt_cbc(pt_str: str) -> str:
            pt = pt_str.encode("utf-8")
            try:
                from cryptography.hazmat.primitives import padding
                from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
                padder = padding.PKCS7(128).padder()
                padded = padder.update(pt) + padder.finalize()
                enc = Cipher(algorithms.AES(key_str.encode()), modes.CBC(iv_str.encode())).encryptor()
                ct = enc.update(padded) + enc.finalize()
            except ImportError:
                import subprocess
                ct = subprocess.run(
                    ["openssl", "enc", "-e", "-aes-128-cbc", "-K", key_str.encode().hex(), "-iv", iv_str.encode().hex()],
                    input=pt,
                    capture_output=True,
                    check=True,
                ).stdout
            return base64.b64encode(ct).decode("ascii")

        all_jobs = [
            {"id": f"J{i:02d}", "title": f"工程师 {i}", "locations": [{"provinceName": "广东", "cityName": "南山区"}], "jobDescription": f"<p>熟悉 Python {i}</p>"}
            for i in range(1, 6)
        ]

        class MokaMockHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return
            def do_GET(self):
                init_val = html.escape(json.dumps({"aesIv": iv_str, "siteId": "170070"}), quote=True)
                body = f'<html><body><input id="init-data" type="hidden" value="{init_val}"></body></html>'.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0") or 0)
                req_b = json.loads(self.rfile.read(n).decode("utf-8"))
                off = int(req_b.get("offset", 0))
                lim = int(req_b.get("limit", 2))
                pt = json.dumps({"code": 0, "data": {"jobStats": {"total": len(all_jobs)}, "jobs": all_jobs[off : off + lim]}}, ensure_ascii=False)
                enc_env = json.dumps({"data": encrypt_cbc(pt), "necromancer": key_str}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(enc_env)))
                self.end_headers()
                self.wfile.write(enc_env)

        srv = HTTPServer(("127.0.0.1", 0), MokaMockHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory(prefix="pdl_moka_l1_") as tmp:
                pkg = Path(tmp) / "pkg"
                site_cfg = {
                    "base_url": f"http://127.0.0.1:{port}",
                    "entry_url": f"http://127.0.0.1:{port}/social",
                    "http_method": "POST",
                    "first_page_format": "json",
                    "page_endpoint": "/api/jobs/v2",
                    "request_body_template": {"limit": 2, "offset": 0},
                    "offset_body_key": "offset",
                    "offset_step": 2,
                    "items_path": "data.jobs",
                    "total_path": "data.jobStats.total",
                    "item_id_field": "id",
                    "details_required": False,
                    "pagination": {"mode": "offset_auto", "max_pages": 10},
                    "response_decrypt": {
                        "algorithm": "aes_cbc_pkcs7",
                        "data_field": "data",
                        "key_field": "necromancer",
                        "iv_source": "html_init_data",
                        "iv_url": f"http://127.0.0.1:{port}/social",
                        "iv_field": "aesIv",
                        "input_id": "init-data",
                    },
                }
                target = {
                    "source_id": "mock_moka_l1",
                    "domain": "recruitment",
                    "target_version": 1,
                    "url": f"http://127.0.0.1:{port}/social",
                    "key": ["source_id", "job_id"],
                    "scope": {"mode": "snapshot"},
                    "fields": {"job_id": "string", "title": "string", "cities": "string[]", "require": "string"},
                }
                mapping_cfg = {
                    "rule_version": "v1",
                    "fields": {
                        "job_id": {"source": "list", "path": "id"},
                        "title": {"source": "list", "path": "title"},
                        "cities": {"source": "list", "path": "locations"},
                        "require": {"source": "list", "path": "jobDescription", "strip_html": True},
                    },
                }
                build_package(
                    pkg,
                    target=target,
                    site_cfg=site_cfg,
                    dispatch_cfg={"list_mode": "parallel", "list_parallelism": 2, "details_parallelism": 1, "local_fallback": 1},
                    mapping_cfg=mapping_cfg,
                    required_capabilities=["http", "http_session"],
                )
                bdir = Path(tmp) / "batch"
                bdir.mkdir()
                col = run_collection(pkg, target, site_cfg, {"list_parallelism": 2, "details_parallelism": 1}, {"capabilities": ["http", "http_session"]}, bdir)
                self.assertTrue(col["completed"])
                self.assertEqual(col["completed_pages"], 3)
                self.assertEqual(col["declared_total"], 5)

                cln = run_clean(pkg, target, bdir)
                self.assertEqual(cln["clean_count"], 5)
                rows = [json.loads(ln) for ln in (bdir / "clean.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(rows[0]["cities"], ["南山区"])
                self.assertEqual(rows[0]["require"], "熟悉 Python 1")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_interactive_diff_detail_and_l1_csrf_query_downgrade(self) -> None:
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from urllib.parse import parse_qs, urlsplit
        from plain_data_layer.runner.cdp_runtime import (
            build_detail_config_from_capture,
            diff_page_requests,
            verify_http_api_downgrade,
        )
        from plain_data_layer.runner.clean import run_clean
        from plain_data_layer.runner.collect import run_collection
        from plain_data_layer.runner.packager import build_package

        token_val = "tok_xsrf_9981"
        pages_data = {
            "1": [
                {"id": "A101", "title": "高级算法工程师", "workLocation": "杭州"},
                {"id": "A102", "title": "后端开发专家", "workLocation": "上海"},
            ],
            "2": [
                {"id": "A201", "title": "数据平台架构师", "workLocation": "北京"},
                {"id": "A202", "title": "前端工程师", "workLocation": "深圳"},
            ],
        }
        details_data = {
            "A101": {"data": {"requirement": "<p>精通 Python/C++ 及机器学习算法</p>"}},
            "A102": {"data": {"requirement": "<p>熟悉分布式系统与 Go/Java</p>"}},
            "A201": {"data": {"requirement": "<p>熟悉大数据数仓与 SQL 调优</p>"}},
            "A202": {"data": {"requirement": "<p>熟悉 TypeScript 与 React</p>"}},
        }

        class CsrfMockHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def _send_json(self, code: int, obj: dict):
                b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                u = urlsplit(self.path)
                qs = parse_qs(u.query)
                if u.path == "/jobs":
                    body = b"<html><body>Alibaba-style XSRF Entry</body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Set-Cookie", f"XSRF-TOKEN={token_val}; Path=/")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if u.path == "/api/detail":
                    if (qs.get("_csrf") or [""])[0] != token_val:
                        self._send_json(403, {"error": "csrf required"})
                        return
                    jid = (qs.get("positionId") or [""])[0]
                    self._send_json(200, details_data.get(jid, {"data": {}}))
                    return
                self._send_json(404, {"error": "not found"})

            def do_POST(self):
                u = urlsplit(self.path)
                qs = parse_qs(u.query)
                if u.path == "/api/search":
                    # Strictly require XSRF-TOKEN cookie AND _csrf query parameter (L0 fails, L1 succeeds!)
                    ck = self.headers.get("Cookie", "")
                    if f"XSRF-TOKEN={token_val}" not in ck or (qs.get("_csrf") or [""])[0] != token_val:
                        self._send_json(403, {"error": "missing csrf"})
                        return
                    n = int(self.headers.get("Content-Length", "0") or 0)
                    req_b = json.loads(self.rfile.read(n).decode("utf-8"))
                    # Non-standard pagination key `pgIdx` (only discoverable via interactive Page-2 diff!)
                    pno = str(req_b.get("pgIdx", 1))
                    self._send_json(200, {"content": {"totalCount": 4, "datas": pages_data.get(pno, [])}})
                    return
                self._send_json(404, {"error": "not found"})

        srv = HTTPServer(("127.0.0.1", 0), CsrfMockHandler)
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            # 1. Interactive Page-2 diff discovers custom `pgIdx`
            req1 = {"url": f"{base}/api/search?_csrf=old", "method": "POST", "post_data": json.dumps({"pgIdx": 1, "size": 2})}
            req2 = {"url": f"{base}/api/search?_csrf=old", "method": "POST", "post_data": json.dumps({"pgIdx": 2, "size": 2})}
            pag_meta = diff_page_requests(req1, req2)
            self.assertIsNotNone(pag_meta)
            self.assertEqual(pag_meta["param"], "pgIdx")

            # 2. Detail capture parameterization
            det_cap = {"url": f"{base}/api/detail?positionId=A101&_csrf=old", "method": "GET", "req_headers": {}}
            dc = build_detail_config_from_capture(det_cap, "A101")
            self.assertIsNotNone(dc)
            self.assertIn("positionId={id}", dc["detail_endpoint"])

            # 3. Auto L1 CSRF downgrade verifies list (2 pages) + detail over pure HTTP!
            res = verify_http_api_downgrade(
                req1,
                entry_url=f"{base}/jobs",
                interactive_pag_meta=pag_meta,
                detail_capture=det_cap,
                csrf_hints={"endpoints": [], "cookies": ["XSRF-TOKEN"]},
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["used_level"], "L1")
            self.assertTrue(res["detail_verified"])
            self.assertEqual(res["site_config"]["csrf_handshake"]["query_param"], "_csrf")
            self.assertEqual(res["mapping_hint"]["require"]["source"], "detail")

            # 4. Execute generated site_config end-to-end via collect.py + clean.py!
            with tempfile.TemporaryDirectory(prefix="pdl_csrf_l1_") as tmp:
                pkg = Path(tmp) / "pkg"
                target = {
                    "source_id": "mock_csrf_l1",
                    "domain": "recruitment",
                    "target_version": 1,
                    "url": f"{base}/jobs",
                    "key": ["source_id", "job_id"],
                    "scope": {"mode": "window", "pages": 2},
                    "fields": {"job_id": "string", "title": "string", "cities": "string[]", "require": "string"},
                }
                build_package(
                    pkg,
                    target=target,
                    site_cfg=res["site_config"],
                    dispatch_cfg={"list_mode": "parallel", "details_parallelism": 2, "local_fallback": 1},
                    mapping_cfg={"rule_version": "v1", "fields": res["mapping_hint"]},
                    required_capabilities=["http", "http_session"],
                )
                bdir = Path(tmp) / "batch"
                bdir.mkdir()
                col = run_collection(
                    pkg,
                    target,
                    res["site_config"],
                    {"details_parallelism": 2},
                    {"capabilities": ["http", "http_session"]},
                    bdir,
                )
                self.assertTrue(col["completed"], col)
                self.assertEqual(col["completed_pages"], 2)
                cln = run_clean(pkg, target, bdir)
                self.assertEqual(cln["clean_count"], 4)
                rows = [json.loads(ln) for ln in (bdir / "clean.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertTrue(all(r.get("require") for r in rows))
                self.assertEqual(rows[0]["require"], "精通 Python/C++ 及机器学习算法")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_session_only_l1_and_eightfold_numeric_detail_and_node_failover_rank(self) -> None:
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from plain_data_layer.runner.cdp_runtime import (
            build_detail_config_from_capture,
            infer_job_mapping_from_sample,
            verify_http_api_downgrade,
        )

        # 1. Numeric sibling-ID detail parameterization (Eightfold / HSBC style)
        dc = build_detail_config_from_capture(
            {"url": "https://portal.careers.hsbc.com/api/apply/v2/jobs/563774612952060?domain=hsbc.com", "method": "GET"},
            "563774610826812",
        )
        self.assertIsNotNone(dc)
        self.assertEqual(dc["detail_endpoint"], "/api/apply/v2/jobs/{id}?domain=hsbc.com")

        # 2. Non-empty sample value preference (PingAn positionName=None vs positionShowName=non-empty)
        mh = infer_job_mapping_from_sample({"atsPositionId": "P1", "positionName": None, "positionShowName": "AI安全工程师", "addressName": "深圳", "qualification": "本科"})
        self.assertEqual(mh["title"]["path"], "positionShowName")

        # 2b. NetEase workPlaceNameList/workPlaceList & CiticBank nested DataTable (columns skipped + itemMap.* prefix)
        from plain_data_layer.runner.cdp_runtime import _extract_list_candidates
        mh_ne = infer_job_mapping_from_sample({"id": 80720, "name": "资深AI产品策划", "workPlaceNameList": ["杭州"], "requirement": "熟悉Agent"})
        self.assertEqual(mh_ne["cities"]["path"], "workPlaceNameList")

        citic_payload = {
            "pageCount": 723,
            "tableData": {
                "columns": [{"columnName": f"COL_{i}"} for i in range(12)],
                "rows": [
                    {"rowIndex": 0, "itemMap": {"ID": "5996", "RELEASENAME": "经责审计管理岗", "WORKADDR": "北京市", "CONTENT": "审计部"}},
                    {"rowIndex": 1, "itemMap": {"ID": "5997", "RELEASENAME": "风控管理岗", "WORKADDR": "上海市", "CONTENT": "风控部"}},
                ],
            },
        }
        c_items, _, c_path, _ = _extract_list_candidates(citic_payload)
        self.assertEqual(c_path, "tableData.rows")
        self.assertEqual(len(c_items), 2)
        mh_cb = infer_job_mapping_from_sample(c_items[0])
        self.assertEqual(mh_cb["job_id"]["path"], "itemMap.ID")
        self.assertEqual(mh_cb["title"]["path"], "itemMap.RELEASENAME")
        self.assertEqual(mh_cb["cities"]["path"], "itemMap.WORKADDR")
        self.assertEqual(mh_cb["require"]["path"], "itemMap.CONTENT")

        # 3. Plain L1 CookieJar session_only handshake + X-Requested-With (Beisen / Aliyun WAF acw_tc style)
        class BeisenMockHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_GET(self):
                body = b"<html><body>Beisen Entry</body></html>"
                self.send_response(200)
                self.send_header("Set-Cookie", "acw_tc=ok_cookie_123; Path=/")
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                ck = self.headers.get("Cookie", "")
                xrw = (self.headers.get("X-Requested-With") or "").lower()
                if "acw_tc=ok_cookie_123" not in ck or xrw != "xmlhttprequest":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b"")
                    return
                n = int(self.headers.get("Content-Length", "0") or 0)
                rb = json.loads(self.rfile.read(n).decode("utf-8"))
                pi = int(rb.get("PageIndex", 0))
                items = (
                    [
                        {"JobAdId": "B1", "JobAdName": "研发A", "LocNames": ["深圳"], "Duty": "负责系统研发"},
                        {"JobAdId": "B2", "JobAdName": "研发B", "LocNames": ["北京"], "Duty": "负责后端研发"},
                    ]
                    if pi == 0
                    else [
                        {"JobAdId": "B3", "JobAdName": "研发C", "LocNames": ["上海"], "Duty": "负责平台架构"},
                        {"JobAdId": "B4", "JobAdName": "研发D", "LocNames": ["杭州"], "Duty": "负责数据开发"},
                    ]
                )
                out = json.dumps({"Code": 200, "Count": 4, "Data": items}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        srv = HTTPServer(("127.0.0.1", 0), BeisenMockHandler)
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            res = verify_http_api_downgrade(
                {
                    "url": f"{base}/api/Jobad/GetJobAdPageList",
                    "method": "POST",
                    "req_headers": {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"},
                    "post_data": json.dumps({"PageIndex": 0, "PageSize": 1}),
                },
                entry_url=f"{base}/jobs",
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["used_level"], "L1")
            self.assertTrue(res["site_config"]["csrf_handshake"].get("session_only"))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
