"""Tests for domain common-field aggregation, persistence, cross-source sniffing, and HTTP APIs."""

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

from plain_data_layer.agents.domain_fields import DomainFieldRegistry
from plain_data_layer.agents.runtime import CollaborativeOrchestrator
from plain_data_layer.agents.target import normalize_target
from plain_data_layer.platform.server import create_server
from plain_data_layer.platform.service import PlatformService
from plain_data_layer.runner.cdp_runtime import (
    _score_candidate_api,
    sniff_fields_with_domain_hints,
    verify_http_api_downgrade,
)
from plain_data_layer.runner.packager import build_package


class _MarketPeerHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:
        if "pageindex=0" in self.path:
            rows = [
                {"tm": 1001, "c": "000001", "n": "平安银行", "t": 8193, "m": 0},
                {"tm": 1002, "c": "000001", "n": "平安银行", "t": 8194, "m": 0},
            ]
        else:
            rows = [
                {"tm": 1003, "c": "600519", "n": "贵州茅台", "t": 8201, "m": 1},
                {"tm": 1004, "c": "600519", "n": "贵州茅台", "t": 8202, "m": 1},
            ]
        body = f'cb_peer({json.dumps({"rc": 0, "data": {"tc": 4, "allstock": rows}}, ensure_ascii=False)});'.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/javascript; charset=UTF-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _register_dummy_source(
    svc: PlatformService,
    tmp: Path,
    *,
    source_id: str,
    domain: str,
    fields: dict[str, str],
    mapping: dict[str, dict],
) -> None:
    pkg = tmp / f"pkg_{source_id}"
    target = {
        "source_id": source_id,
        "target_version": 1,
        "url": f"https://example.org/{source_id}",
        "domain": domain,
        "grain": "每条记录一行",
        "key": ["source_id", next(iter(fields))],
        "scope": {"mode": "window", "pages": 1},
        "fields": fields,
        "max_missing": {k: 0.0 for k in fields},
        "coverage": {"basis": "pages", "required": 1},
    }
    build_package(
        pkg,
        target=target,
        site_cfg={"base_url": "https://example.org", "page_endpoint": "/api", "pagination": {"mode": "page", "pages": [1]}},
        dispatch_cfg={"list_mode": "serial", "list_parallelism": 1, "details_parallelism": 1},
        mapping_cfg={"rule_version": f"{source_id}-map-v1", "fields": mapping},
        keywords_cfg={"rule_version": f"{source_id}-kw-v1", "terms": [], "fields": []},
        flow_version="v1",
        template_versions={"probe": "p", "build": "b", "schedule": "s", "execute": "e", "clean": "c", "inspect": "i"},
        required_capabilities=["http"],
    )
    svc.register_package_version(pkg, activate=True)


class TestDomainFieldSniffing(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pdl_dom_fields_")
        self.tmp = Path(self._tmp.name)
        self.iso = self.tmp / "repo"
        shutil.copytree(ROOT / "agents", self.iso / "agents")
        shutil.copytree(ROOT / "config" / "domains", self.iso / "config" / "domains")
        self.data_dir = self.tmp / "data"
        self.svc = PlatformService(self.iso, data_dir=self.data_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_recruitment_common_fields_aggregation_and_ranking(self) -> None:
        _register_dummy_source(
            self.svc,
            self.tmp,
            source_id="src_a",
            domain="recruitment",
            fields={"job_id": "string", "title": "string", "cities": "string[]", "require": "string", "salary": "string"},
            mapping={
                "job_id": {"source": "list", "path": "jobUnionId"},
                "title": {"source": "list", "path": "jobTitle"},
                "cities": {"source": "list", "path": "cityInfos"},
                "require": {"source": "list", "path": "jobDesc", "strip_html": True},
                "salary": {"source": "list", "path": "salaryRange"},
            },
        )
        _register_dummy_source(
            self.svc,
            self.tmp,
            source_id="src_b",
            domain="recruitment",
            fields={"job_id": "string", "title": "string", "cities": "string[]", "require": "string", "salary": "string"},
            mapping={
                "job_id": {"source": "list", "path": "jobUnionId"},
                "title": {"source": "list", "path": "positionName"},
                "cities": {"source": "list", "path": "cityInfos"},
                "require": {"source": "detail", "path": "requirement"},
                "salary": {"source": "list", "path": "salaryRange"},
            },
        )
        prof = self.svc.get_domain_schema_profile("recruitment", refresh=True)
        self.assertEqual(prof["source_count"], 2)
        self.assertIn("salary", prof["common_fields"])
        self.assertEqual(prof["fields"]["job_id"]["learned_paths"][0], "jobUnionId")
        self.assertTrue((self.data_dir / "domain_schemas" / "recruitment.json").exists())

        hints = self.svc.domain_fields.build_sniff_hints(prof)
        sn = sniff_fields_with_domain_hints(
            {"jobUnionId": "J1", "jobTitle": "后端", "cityInfos": ["深圳"], "jobDesc": "熟悉Python", "salaryRange": "20-30k"},
            domain="recruitment",
            field_hints=hints,
        )
        self.assertEqual(sn["mapping_hint"]["job_id"]["path"], "jobUnionId")
        self.assertIn("salary", sn["field_sniff_report"]["matched_common_fields"])
        self.assertIn("salary", sn["field_sniff_report"]["optional_candidates"])

    def test_market_cross_source_sniffing_and_api_scoring(self) -> None:
        _register_dummy_source(
            self.svc,
            self.tmp,
            source_id="market_a",
            domain="market",
            fields={"item_id": "string", "title": "string", "tm": "int", "c": "string", "t": "int"},
            mapping={
                "item_id": {"source": "list", "path": "c+tm+t"},
                "title": {"source": "list", "path": "n"},
                "tm": {"source": "list", "path": "tm"},
                "c": {"source": "list", "path": "c"},
                "t": {"source": "list", "path": "t"},
            },
        )
        prof = self.svc.get_domain_schema_profile("market", refresh=True)
        hints = self.svc.domain_fields.build_sniff_hints(prof)

        s_match = _score_candidate_api({"url": "https://a/x", "item_count": 5, "sample_item": {"tm": 1, "c": "001", "n": "X", "t": 8}}, hints)
        s_plain = _score_candidate_api({"url": "https://a/y", "item_count": 5, "sample_item": {"foo": 1, "bar": 2}}, hints)
        self.assertGreater(s_match[0], s_plain[0])

        srv = HTTPServer(("127.0.0.1", 0), _MarketPeerHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            down = verify_http_api_downgrade(
                {"url": f"http://127.0.0.1:{port}/api?cb=cb_peer&pageindex=0&pagesize=2", "method": "GET", "req_headers": {}},
                entry_url=f"http://127.0.0.1:{port}/changes",
                domain="market",
                field_hints=hints,
            )
            self.assertTrue(down["ok"], down)
            self.assertEqual(down["item_id_field"], "c+tm+t")
            rep = down["field_sniff_report"]
            self.assertEqual(rep["hint_source_count"], 1)
            self.assertIn("item_id", rep["matched_common_fields"])
            self.assertIn("title", rep["matched_common_fields"])
            self.assertIn("tm", rep["matched_common_fields"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_controller_decision_and_http_apis(self) -> None:
        _register_dummy_source(
            self.svc,
            self.tmp,
            source_id="market_seed",
            domain="market",
            fields={"item_id": "string", "title": "string", "tm": "int"},
            mapping={
                "item_id": {"source": "list", "path": "c+tm"},
                "title": {"source": "list", "path": "n"},
                "tm": {"source": "list", "path": "tm"},
            },
        )
        orch = CollaborativeOrchestrator(self.svc)
        sess, target = orch.prepare_intake_session(
            url="https://quote.eastmoney.com/changes/",
            goal_text="采集 当日盘口异动详情",
        )
        self.assertEqual(target["domain"], "market")
        det = orch.wb.get_session_detail(sess["session_id"])
        ctrl_decs = [d["body"]["decision"] for d in det["decisions"] if d.get("role") == "controller"]
        self.assertTrue(any("已敲定数据大类 `market`" in txt for txt in ctrl_decs), ctrl_decs)

        srv, _s = create_server(self.iso, host="127.0.0.1", port=0, data_dir=self.data_dir)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{port}"
            schemas = json.loads(urllib.request.urlopen(base + "/api/domains/schemas", timeout=10).read().decode("utf-8"))
            self.assertTrue(any(x["domain"] == "market" for x in schemas["schemas"]))
            one = json.loads(urllib.request.urlopen(base + "/api/domains/market/schema?refresh=1", timeout=10).read().decode("utf-8"))
            self.assertEqual(one["source_count"], 1)
            rreq = urllib.request.Request(
                base + "/api/domains/schemas/rebuild",
                data=json.dumps({"domain": "market"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            rebuilt = json.loads(urllib.request.urlopen(rreq, timeout=10).read().decode("utf-8"))
            self.assertEqual(rebuilt["domain"], "market")
            self.assertIn("tm", rebuilt["common_fields"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
