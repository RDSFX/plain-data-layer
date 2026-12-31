"""Regression tests for maintenance checklist fixes (B1-B5, B9, server auth, dead GET routes)."""

from __future__ import annotations

import ast
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.platform.cron import BEIJING, CronScheduler
from plain_data_layer.platform.server import create_server
from plain_data_layer.platform.service import PlatformService
from plain_data_layer.platform.store import PlatformStore
from plain_data_layer.runner.utils import read_json, read_jsonl, write_json, write_jsonl


class TestMaintenanceFixes(unittest.TestCase):
    def test_b1_trigger_schedule_advances_next_run_and_records_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdl_b1_") as tmp:
            svc = PlatformService(ROOT, data_dir=Path(tmp) / "data", enable_pg=False)
            sched = svc.add_schedule("missing_source", "*/5 * * * *", "failing schedule")
            past = (datetime.now(BEIJING) - timedelta(minutes=10)).isoformat()

            def _set_due(st: dict) -> None:
                for s in st["schedules"]:
                    if s["schedule_id"] == sched["schedule_id"]:
                        s["next_run_at"] = past

            svc.store.mutate(_set_due)

            with mock.patch.object(svc, "run_source", side_effect=RuntimeError("boom from runner")) as mocked_run:
                svc._trigger_schedule(sched)
                self.assertEqual(mocked_run.call_count, 1)

                updated = svc.store.read()["schedules"][0]
                self.assertEqual(updated["last_exit_code"], 3)
                self.assertIn("boom from runner", updated["last_error"])
                self.assertIsNotNone(updated["last_run_at"])
                self.assertGreater(datetime.fromisoformat(updated["next_run_at"]), datetime.now(BEIJING))

                # Next tick must NOT re-trigger the same schedule immediately
                scheduler = CronScheduler(
                    get_schedules=lambda: svc.store.read().get("schedules", []),
                    on_trigger=svc._trigger_schedule,
                )
                try:
                    futures = scheduler.tick_once()
                    self.assertEqual(futures, [])
                    self.assertEqual(mocked_run.call_count, 1)
                finally:
                    scheduler.stop()

    def test_b3_cron_scheduler_runs_concurrently_and_deduplicates(self) -> None:
        started_a = threading.Event()
        release_a = threading.Event()
        done_b = threading.Event()
        calls: list[str] = []
        calls_lock = threading.Lock()

        due = (datetime.now(BEIJING) - timedelta(seconds=5)).isoformat()
        schedules = [
            {"schedule_id": "sch_a", "enabled": True, "next_run_at": due},
            {"schedule_id": "sch_b", "enabled": True, "next_run_at": due},
        ]

        def on_trigger(sched: dict) -> None:
            sid = sched["schedule_id"]
            with calls_lock:
                calls.append(sid)
            if sid == "sch_a":
                started_a.set()
                release_a.wait(timeout=5)
            elif sid == "sch_b":
                done_b.set()

        scheduler = CronScheduler(lambda: schedules, on_trigger, max_workers=2)
        try:
            f1 = scheduler.tick_once()
            self.assertEqual(len(f1), 2)
            self.assertTrue(started_a.wait(timeout=2))
            self.assertTrue(done_b.wait(timeout=2), "Schedule B should not be blocked by Schedule A")

            # Remove B so second tick only checks still-running A
            schedules[:] = [schedules[0]]
            f2 = scheduler.tick_once()
            self.assertEqual(f2, [], "Still-running schedule A must be deduplicated")

            release_a.set()
            for fut in f1:
                fut.result(timeout=2)
            self.assertEqual(calls.count("sch_a"), 1)
            self.assertEqual(calls.count("sch_b"), 1)
        finally:
            release_a.set()
            scheduler.stop()

    def test_b4_atomic_write_json_and_jsonl_preserve_previous_content(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdl_b4_") as tmp:
            p_json = Path(tmp) / "state.json"
            original = {"ok": True, "items": [1, 2, 3]}
            write_json(p_json, original)
            self.assertEqual(read_json(p_json), original)

            # Unserializable payload must not corrupt existing file or leave .tmp files
            with self.assertRaises(TypeError):
                write_json(p_json, {"bad": object()})
            self.assertEqual(read_json(p_json), original)
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

            # Simulated os.replace failure must leave existing file intact and clean up temp file
            with mock.patch("plain_data_layer.runner.utils.os.replace", side_effect=OSError("disk error")):
                with self.assertRaises(OSError):
                    write_json(p_json, {"ok": False})
            self.assertEqual(read_json(p_json), original)
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

            # JSONL atomic write
            p_jsonl = Path(tmp) / "rows.jsonl"
            write_jsonl(p_jsonl, [{"id": 1}, {"id": 2}])
            self.assertEqual(read_jsonl(p_jsonl), [{"id": 1}, {"id": 2}])
            with mock.patch("plain_data_layer.runner.utils.os.replace", side_effect=OSError("disk error")):
                with self.assertRaises(OSError):
                    write_jsonl(p_jsonl, [{"id": 99}])
            self.assertEqual(read_jsonl(p_jsonl), [{"id": 1}, {"id": 2}])
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

    def test_b5_store_logs_warning_and_exposes_pg_last_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdl_b5_") as tmp:
            store = PlatformStore(ROOT, data_dir=Path(tmp) / "data", enable_pg=False)
            store.pg._connected = True

            with mock.patch.object(store.pg, "sync_session", side_effect=RuntimeError("pg sync down")):
                with self.assertLogs("plain_data_layer.platform.store", level="WARNING") as cm:
                    store.sync_session({"session_id": "s1"})
                self.assertTrue(any("sync_session" in msg for msg in cm.output))
            self.assertIn("sync_session: pg sync down", store.db_status()["last_error"])

            with mock.patch.object(store.pg, "delete_session", side_effect=RuntimeError("pg delete down")):
                with self.assertLogs("plain_data_layer.platform.store", level="WARNING") as cm:
                    store.delete_session_record("s1")
                self.assertTrue(any("delete_session" in msg for msg in cm.output))
            self.assertIn("delete_session: pg delete down", store.db_status()["last_error"])

            with mock.patch.object(store.pg, "is_empty", side_effect=RuntimeError("pg bootstrap down")):
                with self.assertLogs("plain_data_layer.platform.store", level="WARNING") as cm:
                    store._bootstrap_pg()
                self.assertTrue(any("bootstrap" in msg for msg in cm.output))
            self.assertIn("bootstrap_pg: pg bootstrap down", store.db_status()["last_error"])

    def test_b2_b9_and_dead_get_routes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdl_b2_") as tmp:
            srv, _svc = create_server(
                ROOT,
                host="127.0.0.1",
                port=0,
                data_dir=Path(tmp) / "data",
                enable_pg=False,
                auth_token="tok-12345",
            )
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            try:
                # Public endpoints succeed without token
                with urllib.request.urlopen(base + "/", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                with urllib.request.urlopen(base + "/api/health", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)

                # Protected GET fails without token or with wrong token
                for hdrs in ({}, {"Authorization": "Bearer wrong-token"}):
                    req = urllib.request.Request(base + "/api/state", headers=hdrs)
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req, timeout=5)
                    self.assertEqual(ctx.exception.code, 401)

                # Protected POST fails without token
                preq = urllib.request.Request(
                    base + "/api/schedules",
                    data=json.dumps({"source_id": "s", "cron": "0 9 * * *"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(preq, timeout=5)
                self.assertEqual(ctx.exception.code, 401)

                # Valid token accepted via Bearer header and X-API-Token header
                for url, hdrs in (
                    (base + "/api/state", {"Authorization": "Bearer tok-12345"}),
                    (base + "/api/state", {"X-API-Token": "tok-12345"}),
                ):
                    req = urllib.request.Request(url, headers=hdrs)
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)

                # M1: query param ?token= is REJECTED on ALL protected endpoints (including export and stream)
                for q_url in (
                    base + "/api/state?token=tok-12345",
                    base + "/api/sources/nonexistent/export?token=tok-12345",
                    base + "/api/agent/sessions/nonexistent/stream?token=tok-12345",
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(q_url, timeout=5)
                    self.assertEqual(ctx.exception.code, 401, q_url)

                # M1: Authorization header works on export (404 missing) and SSE stream (200)
                exp_req = urllib.request.Request(
                    base + "/api/sources/nonexistent/export",
                    headers={"Authorization": "Bearer tok-12345"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(exp_req, timeout=5)
                self.assertEqual(ctx.exception.code, 404)

                sse_req = urllib.request.Request(
                    base + "/api/agent/sessions/nonexistent/stream",
                    headers={"Authorization": "Bearer tok-12345"},
                )
                with urllib.request.urlopen(sse_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)

                # M1/N2: frontend assets use header-based download & openEventStream (no query authUrl)
                ui_js = urllib.request.urlopen(base + "/assets/ui.js", timeout=5).read().decode("utf-8")
                self.assertIn("download(", ui_js)
                self.assertIn("openEventStream(", ui_js)
                self.assertIn("promptApiToken(", ui_js)
                self.assertNotIn("authUrl(", ui_js)
                app_js = urllib.request.urlopen(base + "/assets/app.js", timeout=5).read().decode("utf-8")
                self.assertIn("df.download(", app_js)
                self.assertIn("df.openEventStream(", app_js)
                self.assertNotIn("df.authUrl(", app_js)

                # B9: path traversal under /assets/ returns 404
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(base + "/assets/../service.py", timeout=5)
                self.assertEqual(ctx.exception.code, 404)

                # Bonus bug: GET /api/db/test returns 404 (not 500 NameError)
                req = urllib.request.Request(base + "/api/db/test", headers={"Authorization": "Bearer tok-12345"})
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 404)
            finally:
                srv.shutdown()
                srv.server_close()

        # Verify start_server.py defaults --host to 127.0.0.1
        start_src = (ROOT / "scripts" / "start_server.py").read_text(encoding="utf-8")
        tree = ast.parse(start_src)
        found_default = None
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and node.args:
                if isinstance(node.args[0], ast.Constant) and node.args[0].value == "--host":
                    for kw in node.keywords:
                        if kw.arg == "default" and isinstance(kw.value, ast.Constant):
                            found_default = kw.value.value
        self.assertEqual(found_default, "127.0.0.1")

    def test_n4_cron_stop_does_not_block_on_running_worker(self) -> None:
        started = threading.Event()
        release = threading.Event()
        due = (datetime.now(BEIJING) - timedelta(seconds=5)).isoformat()
        schedules = [{"schedule_id": "sch_slow", "enabled": True, "next_run_at": due}]

        def slow_trigger(_sched: dict) -> None:
            started.set()
            release.wait(timeout=5)

        scheduler = CronScheduler(lambda: schedules, slow_trigger, max_workers=1)
        try:
            futs = scheduler.tick_once()
            self.assertEqual(len(futs), 1)
            self.assertTrue(started.wait(timeout=2))
            t0 = time.monotonic()
            scheduler.stop()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5, "stop() must not block waiting for slow worker")
            self.assertIsNone(scheduler._executor)
        finally:
            release.set()

    def test_m3_split_modules_import_and_exports_clean(self) -> None:
        import importlib

        modules = [
            "plain_data_layer.agents.runtime",
            "plain_data_layer.agents.runtime_probe",
            "plain_data_layer.agents.runtime_intake",
            "plain_data_layer.agents.runtime_repair",
            "plain_data_layer.agents.runtime_orchestration",
            "plain_data_layer.agents.tool_loop",
            "plain_data_layer.agents.tool_schemas",
            "plain_data_layer.runner.cdp_runtime",
            "plain_data_layer.runner.cdp_mapping",
            "plain_data_layer.runner.cdp_downgrade",
            "plain_data_layer.runner.cdp_js_trace",
            "plain_data_layer.runner.collect",
            "plain_data_layer.runner.collect_http",
            "plain_data_layer.platform.pg_schema",
            "plain_data_layer.platform.pg_sync",
            "plain_data_layer.platform.pg_queries",
            "plain_data_layer.platform.pg_store",
            "plain_data_layer.platform.service_execution",
            "plain_data_layer.platform.service_queries",
            "plain_data_layer.platform.service_ops",
            "plain_data_layer.platform.service",
            "plain_data_layer.platform.routes_common",
            "plain_data_layer.platform.routes_platform",
            "plain_data_layer.platform.routes_agents",
            "plain_data_layer.platform.routes_sessions",
            "plain_data_layer.platform.routes",
            "plain_data_layer.platform.server",
        ]
        loaded = {name: importlib.import_module(name) for name in modules}
        for facade_name in (
            "plain_data_layer.agents.runtime",
            "plain_data_layer.runner.cdp_runtime",
            "plain_data_layer.platform.pg_store",
            "plain_data_layer.platform.service",
            "plain_data_layer.platform.routes",
        ):
            mod = loaded[facade_name]
            self.assertTrue(hasattr(mod, "__all__") and len(mod.__all__) > 0, facade_name)
            for sym in mod.__all__:
                self.assertTrue(hasattr(mod, sym), f"{facade_name}.{sym} missing")

    def test_runner_stage_helpers(self) -> None:
        from plain_data_layer.runner.cdp_downgrade import _assemble_downgrade_site_config
        from plain_data_layer.runner.collect import _resolve_dispatch_and_nodes
        from plain_data_layer.runner.inspect import _compute_field_completeness

        # collect._resolve_dispatch_and_nodes fallback
        cfg = _resolve_dispatch_and_nodes(
            {"scope": {"mode": "snapshot"}},
            {"pagination": {"mode": "page"}, "retry_timeout": 2},
            {"local_fallback": 3},
            {},
        )
        self.assertTrue(cfg["actual_dispatch"]["fallback_to_local"])
        self.assertEqual(cfg["actual_dispatch"]["details_parallelism"], 3)
        self.assertEqual(cfg["timeout_retries"], 2)

        # inspect._compute_field_completeness separates source_missing vs clean_missing
        comp = _compute_field_completeness(
            ["1", "2"],
            {
                "1": {"title": "Job A", "req": "", "anomalies": [{"field": "req", "reason": "source_empty", "configured_path": "r"}]},
                "2": {"title": "", "req": "Py", "anomalies": [{"field": "title", "reason": "path_unmatched"}]},
            },
            {"title": "string", "req": "string"},
            {"title": 0.0, "req": 1.0},
            [],
            [],
            0,
        )
        self.assertEqual(comp["source_missing"], ["1.r"])
        self.assertEqual(comp["clean_missing"], ["2.title"])
        self.assertTrue(comp["field_stats"]["req"]["passed"])
        self.assertFalse(comp["field_stats"]["title"]["passed"])

        # cdp_downgrade._assemble_downgrade_site_config GET query_page
        sc = _assemble_downgrade_site_config(
            "https://example.com/api/jobs?page=1&lang=zh",
            "GET",
            None,
            {"Accept": "application/json"},
            {},
            items1=[{"id": 1}] * 10,
            total1=100,
            items_path="data.list",
            total_path="data.total",
            id_field="id",
            pag_meta={"kind": "query_page", "param": "page", "page_base": 1, "step": 10},
            page2_verified=True,
            single_page_exhausted=False,
            active_csrf_cfg=None,
            detail_cfg_verified=None,
            is_jsonp1=False,
        )
        self.assertIsNotNone(sc)
        self.assertEqual(sc["page_endpoint"], "/api/jobs?lang=zh")
        self.assertEqual(sc["page_param"], "page")
        self.assertEqual(sc["items_path"], "data.list")

    def test_decomposed_functions_under_line_budget(self) -> None:
        targets = [
            ("src/plain_data_layer/runner/collect.py", "run_collection"),
            ("src/plain_data_layer/runner/inspect.py", "run_inspect"),
            ("src/plain_data_layer/runner/cdp_downgrade.py", "verify_http_api_downgrade"),
            ("src/plain_data_layer/runner/cdp_runtime.py", "probe_site_via_cdp"),
            ("src/plain_data_layer/agents/runtime_probe.py", "run_real_site_probe"),
            ("src/plain_data_layer/agents/runtime_intake.py", "_continue_from_verified_plan"),
            ("src/plain_data_layer/agents/runtime_repair.py", "run_repair_triage"),
            ("src/plain_data_layer/agents/runtime_orchestration.py", "run_orchestration"),
            ("src/plain_data_layer/platform/pg_sync.py", "save_state_snapshot"),
        ]
        for rel, func_name in targets:
            path = ROOT / rel
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            matched = [
                node
                for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name
            ]
            self.assertEqual(len(matched), 1, f"{rel}::{func_name} not uniquely found")
            line_count = matched[0].end_lineno - matched[0].lineno + 1
            self.assertLessEqual(line_count, 220, f"{rel}::{func_name} is {line_count} lines (budget <= 220)")


if __name__ == "__main__":
    unittest.main()
