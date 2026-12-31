"""Tests for JSONP unwrapping, composite ID keys, generic field inference, and multi-domain intake."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.agents.blueprint import compile_blueprint_artifacts
from plain_data_layer.agents.target import normalize_target
from plain_data_layer.runner.cdp_runtime import (
    _extract_list_candidates,
    infer_generic_mapping_from_sample,
    verify_http_api_downgrade,
)
from plain_data_layer.runner.clean import run_clean
from plain_data_layer.runner.collect import run_collection
from plain_data_layer.runner.inspect import run_inspect
from plain_data_layer.runner.packager import build_package
from plain_data_layer.runner.utils import extract_item_id, is_jsonp_text, parse_json_or_jsonp


class _JsonpMockHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:
        u = urlsplit(self.path)
        if u.path != "/getAllStockChanges":
            self.send_response(404)
            self.end_headers()
            return
        qs = parse_qs(u.query)
        cb = (qs.get("cb") or ["jQuery_cb"])[0]
        pidx = int((qs.get("pageindex") or ["0"])[0])
        if pidx == 0:
            rows = [
                {"tm": 131037, "c": "301718", "m": 0, "n": "通则康威", "t": 8194, "i": "34900,46.07,0.12"},
                {"tm": 131030, "c": "301718", "m": 0, "n": "通则康威", "t": 8201, "i": "0.02,45.90,0.02"},
                {"tm": 131025, "c": "605300", "m": 1, "n": "佳禾食品", "t": 32, "i": "8.34,-0.10"},
            ]
        elif pidx == 1:
            rows = [
                {"tm": 131015, "c": "000558", "m": 0, "n": "天府文旅", "t": 8201, "i": "0.02,2.74,0.02"},
                {"tm": 131012, "c": "000590", "m": 0, "n": "古汉医药", "t": 8, "i": "7.26,0.05"},
                {"tm": 131001, "c": "605300", "m": 1, "n": "佳禾食品", "t": 8193, "i": "9000,8.40,0.01"},
            ]
        else:
            rows = []
        payload = {"rc": 0, "data": {"tc": 6, "allstock": rows}}
        body = f"{cb}({json.dumps(payload, ensure_ascii=False)});".encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/javascript; charset=UTF-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestJsonpAndMultiDomain(unittest.TestCase):
    def test_parse_json_or_jsonp_and_extract_item_id(self) -> None:
        raw_json = '{"ok": true, "items": [1, 2]}'
        self.assertFalse(is_jsonp_text(raw_json))
        self.assertEqual(parse_json_or_jsonp(raw_json)["items"], [1, 2])

        jsonp1 = 'jQuery12345_6789({"rc":0,"data":{"tc":7033,"allstock":[{"c":"301718"}]}});'
        self.assertTrue(is_jsonp_text(jsonp1))
        self.assertEqual(parse_json_or_jsonp(jsonp1)["data"]["tc"], 7033)

        jsonp2 = 'cb_fn({"a": 1})'
        self.assertTrue(is_jsonp_text(jsonp2))
        self.assertEqual(parse_json_or_jsonp(jsonp2), {"a": 1})

        with self.assertRaises(ValueError):
            parse_json_or_jsonp("function() { console.log(1); }")

        row = {"tm": 131037, "c": "301718", "t": 8194, "n": "通则康威"}
        self.assertEqual(extract_item_id(row, "c"), "301718")
        self.assertEqual(extract_item_id(row, "c+tm+t"), "301718_131037_8194")
        self.assertEqual(extract_item_id(row, ["c", "tm"]), "301718_131037")
        self.assertIsNone(extract_item_id(row, "c+missing"))

    def test_extract_tc_total_and_generic_composite_id_inference(self) -> None:
        rows = [
            {"tm": 131037, "c": "301718", "m": 0, "n": "通则康威", "t": 8194, "i": "34900,46.07"},
            {"tm": 131030, "c": "301718", "m": 0, "n": "通则康威", "t": 8201, "i": "0.02,45.90"},
            {"tm": 131025, "c": "605300", "m": 1, "n": "佳禾食品", "t": 32, "i": "8.34,-0.10"},
        ]
        items, total, ipath, tpath = _extract_list_candidates({"rc": 0, "data": {"tc": 7079, "allstock": rows}})
        self.assertEqual(len(items), 3)
        self.assertEqual(total, 7079)
        self.assertEqual(ipath, "data.allstock")
        self.assertEqual(tpath, "data.tc")

        mapping, target_fields, id_spec = infer_generic_mapping_from_sample(rows[0], rows)
        self.assertEqual(id_spec, "c+tm")
        self.assertEqual(mapping["item_id"]["path"], "c+tm")
        self.assertEqual(mapping["title"]["path"], "n")
        self.assertEqual(target_fields["item_id"], "string")
        self.assertEqual(target_fields["title"], "string")
        self.assertEqual(target_fields["tm"], "int")

    def test_normalize_target_multidomain(self) -> None:
        em = normalize_target(
            url="https://quote.eastmoney.com/changes/",
            goal_text="采集 当日盘口异动详情",
            source_id="eastmoney_changes",
            domains_dir=ROOT / "config" / "domains",
        )["target"]
        self.assertEqual(em["domain"], "market")
        self.assertEqual(em["key"], ["source_id", "item_id"])
        self.assertEqual(em["scope"]["mode"], "window")
        self.assertEqual(em["coverage"]["basis"], "pages")

        gen = normalize_target(
            url="https://example.com/catalog",
            goal_text="获取公开目录列表",
            domains_dir=ROOT / "config" / "domains",
        )["target"]
        self.assertEqual(gen["domain"], "general")
        self.assertEqual(gen["key"], ["source_id", "item_id"])

        rec = normalize_target(
            url="https://apply.careers.dji.com/social-recruitment/dji/170070#/",
            goal_text="大疆社招",
            domains_dir=ROOT / "config" / "domains",
        )["target"]
        self.assertEqual(rec["domain"], "recruitment")

        news = normalize_target(
            url="https://news.example.org/feed",
            goal_text="采集科技快讯 2 页",
            domains_dir=ROOT / "config" / "domains",
        )["target"]
        self.assertEqual(news["domain"], "news")

    def test_end_to_end_jsonp_downgrade_collect_clean_inspect(self) -> None:
        srv = HTTPServer(("127.0.0.1", 0), _JsonpMockHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{port}/getAllStockChanges?cb=jQuery_test&pageindex=0&pagesize=3"
            down = verify_http_api_downgrade(
                {"url": url, "method": "GET", "req_headers": {}},
                entry_url=f"http://127.0.0.1:{port}/changes",
                domain="market",
            )
            self.assertTrue(down["ok"], down)
            self.assertTrue(down["is_jsonp"])
            self.assertEqual(down["site_config"]["first_page_format"], "jsonp")
            self.assertEqual(down["page1_count"], 3)
            self.assertEqual(down["page2_count"], 3)
            self.assertEqual(down["unique_2pages_count"], 6)
            self.assertEqual(down["declared_total"], 6)

            target = normalize_target(
                url=f"http://127.0.0.1:{port}/changes",
                goal_text="采集 当日盘口异动详情 2 页",
                source_id="mock_eastmoney",
                domains_dir=ROOT / "config" / "domains",
            )["target"]
            target["fields"] = dict(down["inferred_fields"])
            plan = {
                "ok": True,
                "ready_for_build": True,
                "ats_detected": "xhr_downgraded_l0",
                "templates_used": ["probe/composite/page_json_api/v1"],
                "required_capabilities": ["http"],
                "site_config": down["site_config"],
                "mapping_hint": down["mapping_hint"],
            }
            compiled = compile_blueprint_artifacts(target, plan, flow_version="v1")
            self.assertEqual(compiled["keywords_cfg"]["terms"], [])

            with tempfile.TemporaryDirectory(prefix="pdl_jsonp_") as tmp:
                pkg = Path(tmp) / "pkg"
                batch = Path(tmp) / "batch"
                batch.mkdir(parents=True, exist_ok=True)
                build_package(
                    pkg,
                    target=target,
                    site_cfg=compiled["site_cfg"],
                    dispatch_cfg=compiled["dispatch_cfg"],
                    mapping_cfg=compiled["mapping_cfg"],
                    keywords_cfg=compiled["keywords_cfg"],
                    flow_version="v1",
                    template_versions=compiled["template_versions"],
                    required_capabilities=["http"],
                )
                csum = run_collection(pkg, target, compiled["site_cfg"], compiled["dispatch_cfg"], {"capabilities": ["http"]}, batch)
                self.assertTrue(csum["completed"], csum)
                clean_sum = run_clean(pkg, target, batch)
                self.assertEqual(clean_sum["clean_count"], 6)
                q = run_inspect(pkg, target, batch, csum, clean_sum, check_expected=False)
                self.assertEqual(q["exit_code"], 0, q)
                self.assertEqual(q["unique_records"], 6)
                self.assertEqual(q["clean_missing"], [])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
