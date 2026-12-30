"""Tests for approved selective sync items: A1-A6, B1 aggregation dimensions, and B2 sing-box URL & chain proxy."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.platform.cron import BEIJING, ScheduleError, next_cron
from plain_data_layer.platform.service import PlatformService
from plain_data_layer.platform.singbox import build_singbox_config, parse_proxy_uris, parse_vless_uri
from plain_data_layer.runner.diagnostics import classify_http_response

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
