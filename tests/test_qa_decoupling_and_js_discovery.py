"""Tests for non-blocking quality feedback, inspect decoupling, and js_reverse JS endpoint discovery."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from plain_data_layer.agents.orchestrations import (
    BUILTIN_ORCHESTRATIONS,
    STEP_CONDITIONS,
    OrchestrationRegistry,
)
from plain_data_layer.agents.tool_loop import (
    AgentToolExecutor,
    _default_handoff_check,
    get_tools_for_role,
)
from plain_data_layer.platform.service import PlatformService
from plain_data_layer.runner.utils import write_json


class TestQaDecouplingAndJsDiscovery(unittest.TestCase):
    def test_builtin_orchestrations_decoupled_inspect_and_condition(self) -> None:
        self.assertIn("on_encrypted_or_no_api", STEP_CONDITIONS)
        self.assertEqual(len(BUILTIN_ORCHESTRATIONS), 7)

        by_id = {o["orch_id"]: o for o in BUILTIN_ORCHESTRATIONS}
        intake = by_id["orch_intake_full"]
        intake_roles = [s["role"] for s in intake["steps"]]
        self.assertNotIn("inspect", intake_roles)
        s_js_intake = next(s for s in intake["steps"] if s["role"] == "js_reverse")
        self.assertEqual(s_js_intake["condition"], "on_encrypted_or_no_api")

        probe_only = by_id["orch_probe_only"]
        s_js_probe = next(s for s in probe_only["steps"] if s["role"] == "js_reverse")
        self.assertEqual(s_js_probe["condition"], "on_encrypted_or_no_api")

        repair = by_id["orch_repair_abcd"]
        self.assertEqual(repair["name"], "数据体检与质检修复编排")
        self.assertEqual(
            [s["role"] for s in repair["steps"]],
            ["inspect", "repair", "approval_gate", "execute"],
        )
        content_field = next(f for f in repair["prompt_template"]["fields"] if f["key"] == "content")
        self.assertFalse(content_field["required"])

        with tempfile.TemporaryDirectory() as tmp:
            reg = OrchestrationRegistry(tmp)
            listed = reg.list_orchestrations()
            self.assertEqual(len(listed), 7)

    def test_js_reverse_tool_access_and_probe_templates(self) -> None:
        tool_names = {t["function"]["name"] for t in get_tools_for_role("js_reverse")}
        for expected in (
            "search_page_scripts",
            "fetch_script_snippet",
            "http_probe",
            "verify_two_pages",
            "inspect_template",
            "list_templates",
            "trace_js_decrypt",
            "test_offline_decrypt",
            "finish_task",
        ):
            self.assertIn(expected, tool_names)

        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            ticket = {
                "ticket_id": "tkt_js_test",
                "work_dir": str(tmp),
                "out_dir": str(out_dir),
                "authorized_inputs": [],
            }
            ex = AgentToolExecutor(project_root=root, role="js_reverse", ticket=ticket)
            self.assertTrue(ex._has_tool_access("search_page_scripts"))
            self.assertTrue(ex._has_tool_access("http_probe"))
            self.assertTrue(ex._has_tool_access("verify_two_pages"))
            self.assertTrue(ex._has_tool_access("fetch_script_snippet"))
            self.assertFalse(ex._has_tool_access("run_cdp_probe"))

            tpl_res = ex.execute("list_templates", {"role": "probe"})
            self.assertTrue(tpl_res.get("ok"))
            insp_res = ex.execute("inspect_template", {"role": "probe", "name": "item_cursor_stream"})
            self.assertTrue(insp_res.get("ok"))
            self.assertIn("item_cursor_stream", insp_res.get("ref", ""))

    def test_js_reverse_handoff_check_accepts_verified_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            ticket = {"ticket_id": "tkt_js_hc", "work_dir": str(tmp), "out_dir": str(out_dir)}

            # Missing both decrypt_report.json and plan.json -> reject
            ok, msg = _default_handoff_check(
                "js_reverse", ticket, {"status": "ok", "decision": "done", "basis": "found"}
            )
            self.assertFalse(ok)
            self.assertIn("plan.json", msg)

            # Unverified plan.json -> reject
            write_json(out_dir / "plan.json", {"ready_for_build": False})
            ok, _ = _default_handoff_check(
                "js_reverse", ticket, {"status": "ok", "decision": "done", "basis": "found"}
            )
            self.assertFalse(ok)

            # Verified plan.json -> accept
            write_json(
                out_dir / "plan.json",
                {
                    "ready_for_build": True,
                    "site_config": {"base_url": "https://flash-api.jin10.com", "page_endpoint": "/get_flash_list"},
                    "first_ids": ["1", "2"],
                },
            )
            ok, msg = _default_handoff_check(
                "js_reverse", ticket, {"status": "ok", "decision": "done", "basis": "verified"}
            )
            self.assertTrue(ok, msg)

            # decrypt_report.json also accepted
            (out_dir / "plan.json").unlink()
            write_json(out_dir / "decrypt_report.json", {"reproducible_offline": False})
            ok, msg = _default_handoff_check(
                "js_reverse", ticket, {"status": "ok", "decision": "done", "basis": "traced"}
            )
            self.assertTrue(ok, msg)

    def test_dual_entry_verify_quality_advisory(self) -> None:
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pkg = tmp_path / "pkg"
            (pkg / "bin").mkdir(parents=True, exist_ok=True)
            write_json(pkg / "manifest.json", {"source_id": "demo", "flow_version": "v1"})

            svc = PlatformService(root, data_dir=tmp_path / "data")
            fake_rows = [{"record_id": "r1", "title": ""}, {"record_id": "r2", "title": "hi"}]
            fake_quality = {
                "exit_code": 2,
                "gate_decision": "warn",
                "reasons": ["title empty rate 50%"],
                "source_missing": ["r1.title"],
                "clean_missing": ["r1.title", "r2.news_id"],
                "field_stats": {"title": {"non_empty": 1, "total": 2}},
            }

            def fake_run(_pkg, _cfg, out_dir, mode="trial"):
                bdir = Path(out_dir) / "batch_p"
                bdir.mkdir(parents=True, exist_ok=True)
                write_json(bdir / "quality.json", fake_quality)
                (bdir / "clean.jsonl").write_text(
                    "\n".join(json.dumps(r, ensure_ascii=False) for r in fake_rows) + "\n",
                    encoding="utf-8",
                )
                return {"run_id": "run_p1", "batch_dir": str(bdir), "model_calls": 0}

            class FakeProc:
                def __init__(self, out_dir: str) -> None:
                    bdir = Path(out_dir) / "batch_c"
                    bdir.mkdir(parents=True, exist_ok=True)
                    write_json(bdir / "quality.json", fake_quality)
                    (bdir / "clean.jsonl").write_text(
                        "\n".join(json.dumps(r, ensure_ascii=False) for r in fake_rows) + "\n",
                        encoding="utf-8",
                    )
                    self.returncode = 2
                    self.stdout = json.dumps({"run_id": "run_c1", "batch_dir": str(bdir), "model_calls": 0})

            def fake_subproc(cmd, **_kwargs):
                out_idx = cmd.index("--output") + 1
                return FakeProc(cmd[out_idx])

            with (
                patch("plain_data_layer.platform.service.verify_package_manifest", return_value={"valid": True}),
                patch("plain_data_layer.platform.service.run", side_effect=fake_run),
                patch("plain_data_layer.platform.service.subprocess.run", side_effect=fake_subproc),
            ):
                strict_res = svc.dual_entry_verify(pkg, {}, repeat=1)
                self.assertFalse(strict_res["passed"])
                self.assertFalse(strict_res["quality_advisory"])

                adv_res = svc.dual_entry_verify(pkg, {}, repeat=1, allow_quality_advisory=True)
                self.assertTrue(adv_res["passed"])
                self.assertTrue(adv_res["quality_advisory"])
                self.assertTrue(adv_res["quality_feedback"]["advisory_only"])
                self.assertEqual(adv_res["quality_feedback"]["exit_code"], 2)
                self.assertEqual(adv_res["quality_feedback"]["source_missing_count"], 1)
                self.assertEqual(adv_res["quality_feedback"]["clean_missing_count"], 2)
                self.assertIn("title empty rate 50%", adv_res["quality_feedback"]["quality_reasons"])

    def test_tool_loop_and_js_discovery_honor_llm_yaml_max_steps(self) -> None:
        from plain_data_layer.agents.runtime import CollaborativeOrchestrator
        from plain_data_layer.agents.tool_loop import run_agent_tool_loop

        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sdir = tmp_path / "sess"
            out_dir = tmp_path / "out"
            sdir.mkdir(parents=True, exist_ok=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            ticket = {
                "ticket_id": "tkt_steps",
                "prompt_version": "v4",
                "work_dir": str(tmp_path),
                "out_dir": str(out_dir),
                "authorized_inputs": [],
            }

            calls = {"n": 0}

            def fake_llm(**_kw):
                calls["n"] += 1
                if calls["n"] < 18:
                    return {"choices": [{"message": {"role": "assistant", "content": "thinking"}}]}
                return {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_fin",
                                        "function": {
                                            "name": "finish_task",
                                            "arguments": json.dumps(
                                                {"status": "blocked", "decision": "done at 18", "basis": "step 18"}
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }

            loop_res = run_agent_tool_loop(
                project_root=root,
                session_dir=sdir,
                role="js_reverse",
                ticket=ticket,
                prompt_text="test",
                user_task_message="test",
                llm_cfg={"max_steps": 256},
                llm_fn=fake_llm,
            )
            self.assertTrue(loop_res["completed"])
            self.assertEqual(loop_res["steps"], 18)

            # Verify run_js_reverse_endpoint_discovery forwards llm_cfg["max_steps"] (256), not 14
            svc = PlatformService(root, data_dir=tmp_path / "data")
            orch = CollaborativeOrchestrator(svc)
            sess = orch.wb.create_session(title="js steps", target={"url": "https://example.com"})
            t_js = orch.wb.dispatch_ticket(
                sess["session_id"], actor_role="controller", target_role="js_reverse", purpose="test"
            )
            captured: dict[str, int] = {}

            def fake_loop(**kwargs):
                captured["max_steps"] = kwargs.get("max_steps")
                return {"completed": False, "steps": 1, "finish": {"status": "blocked", "decision": "x", "basis": "y"}}

            with (
                patch(
                    "plain_data_layer.agents.runtime_probe.get_resolved_role_config",
                    return_value={"base_url": "http://x", "api_key": "k", "model": "m", "timeout_sec": 60, "max_steps": 256},
                ),
                patch("plain_data_layer.agents.runtime.run_agent_tool_loop", side_effect=fake_loop),
            ):
                orch.run_js_reverse_endpoint_discovery(
                    sess["session_id"],
                    t_js,
                    entry_url="https://example.com",
                    probe_plan={},
                    use_llm=True,
                )
            self.assertEqual(captured.get("max_steps"), 256)

    def test_nested_sample_inference_and_news_blueprint_alignment(self) -> None:
        from plain_data_layer.agents.blueprint import compile_blueprint_artifacts
        from plain_data_layer.runner.cdp_runtime import infer_mapping_from_sample
        from plain_data_layer.runner.clean import run_clean
        from plain_data_layer.runner.inspect import run_inspect
        from plain_data_layer.runner.utils import read_jsonl

        jin10_sample = {
            "id": "20261231164854202800",
            "time": "2026-12-31 16:48:54",
            "important": 1,
            "data": {
                "title": "",
                "content": "【测试快讯标题】这是快讯正文内容。",
                "source": "金十数据",
            },
        }
        inf = infer_mapping_from_sample(jin10_sample, [jin10_sample], domain="news")
        mh = inf["mapping_hint"]
        self.assertEqual(inf["id_field"], "id")
        self.assertEqual(mh["title"]["path"], "data.title")
        self.assertEqual(mh["title"]["derive_title_from"], "data.content")
        self.assertEqual(mh["content"]["path"], "data.content")
        self.assertEqual(mh["time"]["path"], "time")

        target = {
            "source_id": "jin10_news",
            "target_version": 1,
            "domain": "news",
            "key": ["source_id", "news_id"],
            "scope": {"mode": "window", "pages": 2},
            "fields": {"news_id": "string", "title": "string", "content": "string", "time": "string"},
            "max_missing": {"news_id": 0.0, "title": 0.05, "content": 0.5, "time": 0.5},
            "coverage": {"basis": "pages", "required": 1},
        }
        # Simulate stale top-level-only mapping_hint missing news_id/title
        plan = {
            "ready_for_build": True,
            "ats_detected": "item_cursor_stream",
            "site_config": {"base_url": "https://flash-api.jin10.com", "page_endpoint": "/get_flash_list", "item_id_field": "id"},
            "mapping_hint": {"item_id": {"source": "list", "path": "id"}, "time": {"source": "list", "path": "time"}},
            "sample_item": jin10_sample,
            "item_id_field": "id",
        }
        compiled = compile_blueprint_artifacts(target, plan, flow_version="v1")
        mfields = compiled["mapping_cfg"]["fields"]
        self.assertEqual(mfields["news_id"]["path"], "id")
        self.assertEqual(mfields["title"]["path"], "data.title")
        self.assertEqual(mfields["title"]["derive_title_from"], "data.content")
        self.assertEqual(mfields["content"]["path"], "data.content")

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            pkg_dir = troot / "pkg"
            bdir = troot / "batch"
            (pkg_dir / "rules" / "inspect").mkdir(parents=True, exist_ok=True)
            bdir.mkdir(parents=True, exist_ok=True)
            write_json(pkg_dir / "rules" / "mapping.json", compiled["mapping_cfg"])
            write_json(pkg_dir / "rules" / "keywords.json", compiled["keywords_cfg"])
            write_json(pkg_dir / "rules" / "inspect" / "rules.json", {"max_missing": target["max_missing"]})
            raw_row = {
                "record_id": "jin10_news:20261231164854202800",
                "source_id": "jin10_news",
                "business_id": "20261231164854202800",
                "kind": "list",
                "location": "L1:row1",
                "payload": jin10_sample,
            }
            (bdir / "records.jsonl").write_text(json.dumps(raw_row, ensure_ascii=False) + "\n", encoding="utf-8")
            (bdir / "tasks.jsonl").write_text(
                json.dumps({"task_id": "L1", "task_type": "list", "status": "completed"}) + "\n",
                encoding="utf-8",
            )
            clean_sum = run_clean(pkg_dir, target, bdir)
            clean_rows = read_jsonl(bdir / "clean.jsonl")
            self.assertEqual(len(clean_rows), 1)
            self.assertEqual(clean_rows[0]["news_id"], "20261231164854202800")
            self.assertEqual(clean_rows[0]["title"], "测试快讯标题")
            self.assertIn("这是快讯正文内容", clean_rows[0]["content"])
            collect_sum = {"logical_tasks": 1, "attempts": 1, "successes": 1, "failed_tasks": [], "raw_list_rows": 1, "edges": [], "pages_completed": 1}
            qual = run_inspect(pkg_dir, target, bdir, collect_sum, clean_sum)
            self.assertEqual(qual["exit_code"], 0, qual.get("reasons"))
            self.assertEqual(qual["gate_decision"], "allow")

    def test_inspect_warn_allow_with_warning_and_aggregation(self) -> None:
        from plain_data_layer.runner.clean import run_clean
        from plain_data_layer.runner.inspect import run_inspect

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            pkg_dir = troot / "pkg"
            bdir = troot / "batch_warn"
            (pkg_dir / "rules" / "inspect").mkdir(parents=True, exist_ok=True)
            bdir.mkdir(parents=True, exist_ok=True)
            target = {
                "source_id": "warn_news",
                "target_version": 1,
                "domain": "news",
                "key": ["source_id", "news_id"],
                "scope": {"mode": "window", "pages": 1},
                "fields": {"news_id": "string", "title": "string"},
                "max_missing": {"news_id": 0.0, "title": 0.0},
                "coverage": {"basis": "pages", "required": 1},
            }
            write_json(pkg_dir / "rules" / "mapping.json", {"fields": {"news_id": {"source": "list", "path": "id"}, "title": {"source": "list", "path": "title"}}})
            write_json(pkg_dir / "rules" / "keywords.json", {"terms": [], "fields": ["title"]})
            write_json(pkg_dir / "rules" / "inspect" / "rules.json", {"max_missing": target["max_missing"]})
            raw_row = {
                "record_id": "warn_news:1",
                "source_id": "warn_news",
                "business_id": "1",
                "kind": "list",
                "location": "L1:row1",
                "payload": {"id": "1", "title": ""},
            }
            (bdir / "records.jsonl").write_text(json.dumps(raw_row, ensure_ascii=False) + "\n", encoding="utf-8")
            (bdir / "tasks.jsonl").write_text(json.dumps({"task_id": "L1", "task_type": "list", "status": "completed"}) + "\n", encoding="utf-8")
            clean_sum = run_clean(pkg_dir, target, bdir)
            qual = run_inspect(
                pkg_dir,
                target,
                bdir,
                {"logical_tasks": 1, "attempts": 1, "successes": 1, "failed_tasks": [], "raw_list_rows": 1, "edges": [], "pages_completed": 1},
                clean_sum,
            )
            self.assertEqual(qual["exit_code"], 2)
            self.assertEqual(qual["quality_status"], "warn")
            self.assertEqual(qual["gate_decision"], "allow_with_warning")
            self.assertTrue(qual["reasons"])

            # Incomplete execution (exit_code == 3) still hard-blocks
            qual_fail = run_inspect(
                pkg_dir,
                target,
                bdir,
                {"completed": False, "execution_error": {"category": "network", "message": "timeout"}},
                clean_sum,
            )
            self.assertEqual(qual_fail["exit_code"], 3)
            self.assertEqual(qual_fail["quality_status"], "fail")
            self.assertEqual(qual_fail["gate_decision"], "block")

            # Service releases allow_with_warning batch & includes it in domain aggregation
            root = Path(__file__).resolve().parents[1]
            svc = PlatformService(root, data_dir=troot / "data")
            def _seed(st):
                st["sources"]["warn_news"] = {
                    "source_id": "warn_news",
                    "name": "warn_news",
                    "domain": "news",
                    "url": "https://example.com",
                    "active_version": "v1",
                    "active_batch_id": "run_warn_1",
                    "versions": {"v1": {"package_dir": str(pkg_dir), "status": "accepted"}},
                }
                st["batches"]["run_warn_1"] = {
                    "run_id": "run_warn_1",
                    "source_id": "warn_news",
                    "flow_version": "v1",
                    "exit_code": 2,
                    "gate_decision": "allow_with_warning",
                    "batch_dir": str(bdir),
                }
            svc.store.mutate(_seed)
            agg = svc.get_domain_aggregation("news")
            self.assertEqual(agg["total_records"], 1)
            self.assertEqual(agg["used_batches"][0]["gate_decision"], "allow_with_warning")


if __name__ == "__main__":
    unittest.main()
