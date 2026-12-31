"""Real PostgreSQL tests use only a fresh, disposable database per case."""

import os
import uuid

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from plain_data_layer.platform.pg_store import PostgresStore


@pytest.fixture
def pg_store(tmp_path):
    admin_dsn = os.environ.get("PDL_TEST_PG_DSN")
    if not admin_dsn:
        pytest.skip("Set PDL_TEST_PG_DSN to an isolated PostgreSQL instance with CREATEDB")
    db = "pdl_test_" + uuid.uuid4().hex
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
        try:
            pg = PostgresStore(tmp_path, dsn=make_conninfo(admin_dsn, dbname=db))
            assert pg.probe(), pg.status()["last_error"]
            yield pg
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(db)))
