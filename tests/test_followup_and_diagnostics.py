"""Regression tests for follow-up action dispatch, stale progress clearing, and HTTP 200 HTML diagnostics."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from plain_data_layer.agents.runtime import CollaborativeOrchestrator
from plain_data_layer.platform.service import PlatformService
from plain_data_layer.runner.collect import parse_list_response
from plain_data_layer.runner.diagnostics import classify_http_response
from plain_data_layer.runner.utils import is_jsonp_text, parse_json_or_jsonp

ROOT = Path(__file__).resolve().parents[1]


class TestFollowupAndDiagnostics(unittest.TestCase):
    def test_diagnostics_full_http200_html_with_navbar_login_is_ok(self) -> None:
        html_body = (
            "<html><head><title>金十数据 - 市场快讯</title></head><body>"
            "<nav>首页 | 快讯 | 请登录 | 注册</nav><main>"
            + ("实时市场快讯内容 " * 200)
            + "</main></body></html>"
        )
        d_html = classify_http_response(200, html_body, "text/html; charset=utf-8")
        self.assertEqual(d_html["category"], "ok")
        self.assertFalse(d_html["stop_retry"])

        # Rendered full webpage body_text (no HTML tags) >= 1500 chars with text/html should also be ok
        plain_body = "快讯首页 请登录 未登录 " + ("市场行情快讯播报正文 " * 180)
        d_plain = classify_http_response(200, plain_body, "text/html")
        self.assertEqual(d_plain["category"], "ok")
        self.assertFalse(d_plain["stop_retry"])

        # Real interstitial title on HTTP 200 should still block
        interstitial = (
            "<html><head><title>请先登录</title></head><body>"
            + ("登录提示信息 " * 220)
            + "</body></html>"
        )
        d_title = classify_http_response(200, interstitial, "text/html")
        self.assertEqual(d_title["category"], "authentication_required")
        self.assertTrue(d_title["stop_retry"])

        # HTTP 200 JSON auth error, short HTML login page, and HTTP 401 must still classify as auth required
        d_json = classify_http_response(200, '{"code":401,"msg":"请登录"}', "application/json")
        self.assertEqual(d_json["category"], "authentication_required")
        self.assertTrue(d_json["stop_retry"])

        d_short = classify_http_response(200, "<html><body>请先登录</body></html>", "text/html")
        self.assertEqual(d_short["category"], "authentication_required")
        self.assertTrue(d_short["stop_retry"])

        d_401 = classify_http_response(401, "Unauthorized", "text/plain")
        self.assertEqual(d_401["category"], "authentication_required")
        self.assertTrue(d_401["stop_retry"])

    def test_close_session_clears_progress_message(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdl_wb_") as tmp:
            svc = PlatformService(ROOT, data_dir=Path(tmp) / "data")
            orch = CollaborativeOrchestrator(svc)
            sess = orch.wb.create_session(title="test", target={"source_id": "demo", "url": "https://example.com/"})
            sid = sess["session_id"]
            orch.wb.update_session_status(sid, status="running", active_role="controller", progress_message="主控正在回复...")
            closed = orch.wb.close_session(sid, status="completed", summary={"ok": True})
            self.assertEqual(closed["status"], "completed")
            self.assertEqual(closed["progress_message"], "")

    def test_followup_reply_only_preserves_waiting_status(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdl_fu_q_") as tmp:
            svc = PlatformService(ROOT, data_dir=Path(tmp) / "data")
            orch = CollaborativeOrchestrator(svc)
            sess = orch.wb.create_session(
                title="jin10",
                target={"source_id": "jin10_news", "domain": "news", "url": "https://www.jin10.com/", "goal_text": "快讯列表"},
            )
            sid = sess["session_id"]
            orch.wb.update_session_status(
                sid,
                status="waiting_local_browser",
                active_role="probe",
                progress_message="等待用户启动本地无痕模式 Google Chrome 并接入 CDP",
            )
            res = orch.handle_followup_message(sid, "为什么刚才失败了？", use_llm=False)
            self.assertEqual(res["action"], "reply_only")
            detail = orch.wb.get_session_detail(sid)
            self.assertEqual(detail["session"]["status"], "waiting_local_browser")
            self.assertEqual(detail["session"]["active_role"], "probe")
            self.assertIn("等待用户启动本地无痕", detail["session"]["progress_message"])

    def test_followup_reprobe_dispatches_new_probe_ticket(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdl_fu_rp_") as tmp:
            svc = PlatformService(ROOT, data_dir=Path(tmp) / "data")
            orch = CollaborativeOrchestrator(svc)
            sess = orch.wb.create_session(
                title="jin10",
                target={"source_id": "jin10_news", "domain": "news", "url": "https://www.jin10.com/", "goal_text": "快讯列表"},
            )
            sid = sess["session_id"]
            orch.wb.update_session_status(
                sid,
                status="waiting_local_browser",
                active_role="probe",
                progress_message="等待用户启动本地无痕模式 Google Chrome 并接入 CDP",
            )
            captured: dict = {}

            def fake_run_intake(**kwargs):
                captured.update(kwargs)
                t = orch.wb.dispatch_ticket(sid, actor_role="controller", target_role="probe", purpose="reprobe test")
                return {"session_id": sid, "status": "completed", "ticket_id": t["ticket_id"]}

            with patch.object(orch, "run_intake_pipeline", side_effect=fake_run_intake):
                res = orch.handle_followup_message(sid, "寻找 无登录状态 公开快讯接口", use_llm=False)

            self.assertEqual(res["action"], "reprobe")
            self.assertEqual(captured["url"], "https://www.jin10.com/")
            hints = captured["constraints"]["user_followup_hints"]
            self.assertTrue(any("无登录状态" in h for h in hints))
            detail = orch.wb.get_session_detail(sid)
            self.assertGreaterEqual(len(detail["dispatches"]), 1)
            self.assertIn("无登录状态", detail["target"]["goal_text"])

    def test_parse_js_var_assignment_and_top_level_array_collect(self) -> None:
        raw = 'var newest = [{"id":"1001","title":"快讯A"},{"id":"1002","title":"快讯B"}];'
        self.assertTrue(is_jsonp_text(raw))
        parsed = parse_json_or_jsonp(raw)
        self.assertIsInstance(parsed, list)
        self.assertEqual(len(parsed), 2)
        res = parse_list_response({"input": {"start": True}}, raw, {"first_page_format": "json", "items_path": ""}, 200)
        self.assertEqual(len(res["items"]), 2)
        self.assertEqual(res["items"][0]["id"], "1001")

    def test_probe_blocked_verdict_triggers_react_and_blocks_if_unrecovered(self) -> None:
        fake_cdp = {
            "ok": True,
            "browser": "Chrome/130",
            "page_title": "金十数据",
            "captured_item_count": 5,
            "page2_item_count": 0,
            "first_ids": ["1", "2"],
            "second_ids": [],
            "unique_2pages_count": 2,
            "captured_apis": [{"method": "GET", "url": "https://tv.jin10.com/tv/index/list?app=jin10", "item_count": 5}],
            "observed_requests": [{"method": "GET", "url": "https://flash-api.jin10.com/get_flash_list", "resource_type": "fetch"}],
            "l0_downgrade": {
                "ok": True,
                "used_level": "L0",
                "method": "GET",
                "page1_count": 5,
                "page2_count": 0,
                "site_config": {
                    "base_url": "https://tv.jin10.com",
                    "page_endpoint": "/tv/index/list?app=jin10",
                    "items_path": "data",
                    "item_id_field": "id",
                    "pagination": {"mode": "page", "pages": [1]},
                },
            },
            "downgrade_attempts": [{"level": "L0", "reason": "ok"}],
        }
        with tempfile.TemporaryDirectory(prefix="pdl_blk_") as tmp:
            svc = PlatformService(ROOT, data_dir=Path(tmp) / "data")
            orch = CollaborativeOrchestrator(svc)
            sess = orch.wb.create_session(
                title="jin10",
                target={"source_id": "jin10_news", "domain": "news", "url": "https://www.jin10.com/", "goal_text": "市场快讯新闻列表"},
            )
            sid = sess["session_id"]
            tkt = orch.wb.dispatch_ticket(sid, actor_role="controller", target_role="probe", purpose="probe test")
            with patch("plain_data_layer.agents.runtime.run_full_downgrade_probe", return_value=fake_cdp), \
                 patch.object(orch, "_call_llm_for_decision", return_value=("blocked", "这是TV直播列表，不是市场快讯")), \
                 patch.object(orch, "_run_probe_react_fallback", return_value=None) as mock_react:
                out = orch.run_real_site_probe(sid, tkt, entry_url="https://www.jin10.com/", use_llm=True, domain="news", goal_text="市场快讯新闻列表")
            mock_react.assert_called_once()
            self.assertFalse(out["plan"]["ready_for_build"])
            self.assertEqual(out["plan"]["rejected_endpoint"], "https://tv.jin10.com/tv/index/list?app=jin10")

            # When ReAct recovers a real endpoint, return the recovered plan
            recovered = {"ok": True, "ready_for_build": True, "used_level": "L0", "page1_count": 20, "page2_count": 20, "site_config": {"base_url": "https://flash-api.jin10.com", "page_endpoint": "/get_flash_list"}}
            tkt2 = orch.wb.dispatch_ticket(sid, actor_role="controller", target_role="probe", purpose="probe test 2")
            with patch("plain_data_layer.agents.runtime.run_full_downgrade_probe", return_value=fake_cdp), \
                 patch.object(orch, "_call_llm_for_decision", return_value=("blocked", "这是TV直播列表，不是市场快讯")), \
                 patch.object(orch, "_run_probe_react_fallback", return_value=recovered):
                out2 = orch.run_real_site_probe(sid, tkt2, entry_url="https://www.jin10.com/", use_llm=True, domain="news", goal_text="市场快讯新闻列表")
            self.assertTrue(out2["plan"]["ready_for_build"])
            self.assertEqual(out2["plan"]["site_config"]["page_endpoint"], "/get_flash_list")

    def test_followup_reprobe_populates_exclude_endpoints(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdl_excl_") as tmp:
            svc = PlatformService(ROOT, data_dir=Path(tmp) / "data")
            orch = CollaborativeOrchestrator(svc)
            sess = orch.wb.create_session(
                title="jin10",
                target={"source_id": "jin10_news", "domain": "news", "url": "https://www.jin10.com/", "goal_text": "快讯列表"},
            )
            sid = sess["session_id"]
            tkt = orch.wb.dispatch_ticket(sid, actor_role="controller", target_role="probe", purpose="first probe")
            (Path(tkt["out_dir"]) / "plan.json").write_text(
                '{"site_config":{"page_endpoint":"/tv/index/list?app=jin10"}}', encoding="utf-8"
            )
            captured: dict = {}

            def fake_run_intake(**kwargs):
                captured.update(kwargs)
                return {"session_id": sid, "status": "completed"}

            with patch.object(orch, "run_intake_pipeline", side_effect=fake_run_intake):
                res = orch.handle_followup_message(sid, "我要的是市场快讯新闻列表，重新探测", use_llm=False)
            self.assertEqual(res["action"], "reprobe")
            self.assertIn("/tv/index/list", captured["constraints"]["exclude_endpoints"])

    def test_followup_llm_reply_uses_keyword_args_and_evidence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdl_llm_fu_") as tmp:
            svc = PlatformService(ROOT, data_dir=Path(tmp) / "data")
            orch = CollaborativeOrchestrator(svc)
            sess = orch.wb.create_session(
                title="jin10",
                target={
                    "source_id": "jin10_news",
                    "domain": "news",
                    "url": "https://www.jin10.com/",
                    "scope": {"mode": "window", "pages": 2},
                },
            )
            sid = sess["session_id"]
            tkt = orch.wb.dispatch_ticket(sid, actor_role="controller", target_role="probe", purpose="probe")
            (Path(tkt["out_dir"]) / "plan.json").write_text(
                '{"ready_for_build":true,"page1_count":21,"page2_count":20,"declared_total":null,"site_config":{"base_url":"https://flash-api.jin10.com","page_endpoint":"/get_flash_list?channel=-8200&vip=1","pagination":{"mode":"item_cursor","max_pages":5}}}',
                encoding="utf-8",
            )
            called_kw: dict = {}

            def fake_chat(**kwargs):
                called_kw.update(kwargs)
                return {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": '{"decision":"受窗口 pages=2 限制仅采 41 条，未试探历史上限。","basis":"target.scope.mode=window, pages=2，接口 declared_total=null。","action":"reply_only","probe_hint":"","target_url":""}',
                            }
                        }
                    ]
                }

            with patch(
                "plain_data_layer.agents.runtime.get_resolved_role_config",
                return_value={"base_url": "http://mock-llm", "api_key": "k", "model": "m", "timeout_sec": 30},
            ), patch("plain_data_layer.agents.runtime.chat_completion", side_effect=fake_chat):
                res = orch.handle_followup_message(sid, "为什么只能采41条，有没有试探采集上限", use_llm=True)

            self.assertEqual(res["action"], "reply_only")
            self.assertEqual(called_kw.get("base_url"), "http://mock-llm")
            self.assertEqual(called_kw.get("api_key"), "k")
            self.assertEqual(called_kw.get("model"), "m")
            self.assertNotIn("json_mode", called_kw)
            user_prompt = called_kw["messages"][1]["content"]
            self.assertIn("item_cursor", user_prompt)
            self.assertIn("max_pages", user_prompt)
            self.assertIn("41 条", res["decision"]["body"]["decision"])


if __name__ == "__main__":
    unittest.main()
