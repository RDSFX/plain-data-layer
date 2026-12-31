"""Tests for PostgreSQL store layer, config masking, pagination APIs, and redesigned web assets."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.platform.pg_store import (
    SCHEMA_SQL,
    TABLE_NAMES,
    PostgresStore,
    build_dsn_from_config,
    load_db_config,
    resolve_pg_dsn,
    save_db_config,
)
from plain_data_layer.platform.server import create_server
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package


class TestPostgresAndPagination(unittest.TestCase):
    def test_schema_contains_all_tables(self) -> None:
        import inspect

        for tbl in TABLE_NAMES:
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {tbl}", SCHEMA_SQL)
        self.assertIn("pdl_schema_meta", SCHEMA_SQL)
        self.assertIn("pg_advisory_xact_lock", inspect.getsource(PostgresStore.init_schema))

    def test_db_config_masking_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdl_pgcfg_") as tmp:
            cfg_path = Path(tmp) / "database.yaml"
            save_db_config(
                cfg_path,
                {
                    "host": "10.0.0.5",
                    "port": 5433,
                    "dbname": "custom_db",
                    "user": "alice",
                    "password": "super-secret-password",
                    "sslmode": "require",
                    "enabled": True,
                },
            )
            loaded = load_db_config(cfg_path)
            self.assertEqual(loaded["host"], "10.0.0.5")
            self.assertEqual(loaded["port"], 5433)
            self.assertEqual(loaded["password"], "super-secret-password")

            # Blank password update MUST preserve existing password
            save_db_config(cfg_path, {"host": "10.0.0.6", "password": ""})
            reloaded = load_db_config(cfg_path)
            self.assertEqual(reloaded["host"], "10.0.0.6")
            self.assertEqual(reloaded["password"], "super-secret-password")

            dsn = build_dsn_from_config(reloaded)
            self.assertIn("host=10.0.0.6", dsn)
            self.assertIn("port=5433", dsn)
            self.assertIn("sslmode=require", dsn)

            # Env override wins over config file
            old = os.environ.get("PDL_PG_DSN")
            try:
                os.environ["PDL_PG_DSN"] = "postgresql://env_user:env_pass@127.0.0.1:5439/env_db"
                eff, src = resolve_pg_dsn(cfg_path)
                self.assertEqual(src, "env:PDL_PG_DSN")
                self.assertEqual(eff, "postgresql://env_user:env_pass@127.0.0.1:5439/env_db")

                os.environ["PDL_PG_DSN"] = "disabled"
                eff2, src2 = resolve_pg_dsn(cfg_path)
                self.assertIsNone(eff2)
                self.assertIn("disabled", src2)
            finally:
                if old is None:
                    os.environ.pop("PDL_PG_DSN", None)
                else:
                    os.environ["PDL_PG_DSN"] = old

            # Status must NEVER leak raw password
            pg = PostgresStore(ROOT, config_path=cfg_path, enabled=False)
            st = pg.status()
            self.assertTrue(st["config"]["password_set"])
            self.assertNotIn("password", st["config"])
            self.assertNotIn("super-secret-password", json.dumps(st))

    def test_pg_unreachable_graceful_fallback(self) -> None:
        pg = PostgresStore(
            ROOT,
            dsn="host=127.0.0.1 port=1 dbname=none user=none connect_timeout=1",
            enabled=True,
        )
        ok = pg.probe(force=True)
        self.assertFalse(ok)
        st = pg.status()
        self.assertEqual(st["backend"], "json_fallback")
        self.assertFalse(st["connected"])
        self.assertTrue(bool(st["last_error"]))

    def test_http_pagination_db_status_schedules_and_assets(self) -> None:
        with FixtureMockServer() as mock_srv, tempfile.TemporaryDirectory(prefix="pdl_pghttp_") as tmp:
            tmp_path = Path(tmp)
            srv, svc = create_server(
                ROOT,
                host="127.0.0.1",
                port=0,
                data_dir=tmp_path / "data",
                default_mock_base_url=mock_srv.base_url,
                enable_pg=False,
            )
            pkg = tmp_path / "demo_jobs_v1"
            build_demo_jobs_package(pkg, base_url=mock_srv.base_url)
            svc.register_package_version(pkg, trusted_sample=True, activate=True)
            b1 = svc.run_source("demo_jobs", run_cfg={"base_url_override": mock_srv.base_url, "reset_mock_server": True})
            b2 = svc.run_source("demo_jobs", run_cfg={"base_url_override": mock_srv.base_url, "reset_mock_server": True})
            self.assertEqual(b1["exit_code"], 0)
            self.assertEqual(b2["exit_code"], 0)

            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                base = f"http://127.0.0.1:{port}"

                # 1. Redesigned web assets
                for asset in ("/assets/tokens.css", "/assets/style.css", "/assets/ui.js", "/assets/app.js"):
                    with urllib.request.urlopen(base + asset, timeout=5) as resp:
                        self.assertEqual(resp.status, 200, asset)
                        body = resp.read().decode("utf-8")
                        self.assertGreater(len(body), 100, asset)

                # 2. DB status & test endpoint
                db_st = json.loads(urllib.request.urlopen(base + "/api/db/status", timeout=5).read().decode("utf-8"))
                self.assertIn("backend", db_st)
                self.assertIn("tables", db_st)
                self.assertNotIn("password", db_st.get("config", {}))

                # 3. Paginated batches
                bp1 = json.loads(urllib.request.urlopen(base + "/api/batches?page=1&page_size=1", timeout=5).read().decode("utf-8"))
                self.assertEqual(bp1["total"], 2)
                self.assertEqual(len(bp1["items"]), 1)
                self.assertEqual(bp1["total_pages"], 2)
                self.assertEqual(bp1["stats"]["ok_batches"], 2)

                # 4. Paginated batch records
                rp1 = json.loads(
                    urllib.request.urlopen(base + f"/api/batches/{b1['run_id']}/records?page=1&page_size=2", timeout=5).read().decode("utf-8")
                )
                self.assertEqual(rp1["total"], 3)
                self.assertEqual(len(rp1["items"]), 2)
                self.assertEqual(rp1["total_pages"], 2)

                # 5. Aggregate legacy (no page) & paginated (?page=1&page_size=2)
                agg_legacy = json.loads(urllib.request.urlopen(base + "/api/aggregate/recruitment", timeout=5).read().decode("utf-8"))
                self.assertEqual(agg_legacy["total_records"], 3)
                self.assertEqual(len(agg_legacy["records"]), 3)

                agg_paged = json.loads(
                    urllib.request.urlopen(base + "/api/aggregate/recruitment?page=1&page_size=2", timeout=5).read().decode("utf-8")
                )
                self.assertEqual(agg_paged["total"], 3)
                self.assertEqual(len(agg_paged["items"]), 2)
                self.assertEqual(agg_paged["total_pages"], 2)

                # 6. Schedules create -> list paginated -> toggle -> delete
                creq = urllib.request.Request(
                    base + "/api/schedules",
                    data=json.dumps({"source_id": "demo_jobs", "cron": "0 9 * * *", "name": "每日采集"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                sch = json.loads(urllib.request.urlopen(creq, timeout=5).read().decode("utf-8"))
                sid = sch["schedule_id"]

                slist = json.loads(urllib.request.urlopen(base + "/api/schedules?page=1&page_size=8", timeout=5).read().decode("utf-8"))
                self.assertEqual(slist["total"], 1)

                treq = urllib.request.Request(
                    base + f"/api/schedules/{sid}/toggle",
                    data=json.dumps({"enabled": False}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                toggled = json.loads(urllib.request.urlopen(treq, timeout=5).read().decode("utf-8"))
                self.assertFalse(toggled["enabled"])

                dreq = urllib.request.Request(base + f"/api/schedules/{sid}", method="DELETE")
                deleted = json.loads(urllib.request.urlopen(dreq, timeout=5).read().decode("utf-8"))
                self.assertEqual(deleted["deleted"], sid)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
