"""M06 detail index fallback, filtered empty pages and interrupted evidence."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from plain_data_layer.platform.service_queries import _PlatformQueryMixin
from plain_data_layer.runner.utils import write_jsonl


@pytest.fixture
def queries(tmp_path):
    svc = _PlatformQueryMixin()
    svc.data_dir = tmp_path
    rows = [{"source_id": "s", "record_id": key} for key in ["b", "a"]]
    write_jsonl(tmp_path / "clean.jsonl", rows)
    state = {
        "sources": {"s": {"domain": "jobs", "active_batch_id": "r"}},
        "batches": {"r": {
            "run_id": "r", "source_id": "s", "batch_dir": str(tmp_path),
            "quality_summary": {"clean_records": 2}, "exit_code": 0,
        }},
    }
    svc.store = SimpleNamespace(read=lambda: state, pg_ready=True, pg=Mock())
    return svc


def test_missing_or_partial_index_uses_verified_json(queries, tmp_path):
    pg = queries.store.pg
    pg.query_batch_records.return_value = {"total": 0, "items": []}
    pg.load_domain_records.return_value = {"r": [{"record_id": "a"}]}
    for result in (queries.list_batch_records_paginated("r", page=2, page_size=1),
                   queries.get_domain_aggregation("jobs", page=2, page_size=1)):
        assert result["backend"] == "json_fallback"
        assert result["total"] == 2
        assert result["items"] == [{"source_id": "s", "record_id": "b"}]
    write_jsonl(tmp_path / "clean.jsonl", [{"record_id": "a"}])
    with pytest.raises(RuntimeError, match="Incomplete"):
        queries.get_domain_aggregation("jobs", page=1)
    with pytest.raises(RuntimeError, match="Incomplete"):
        queries.list_batch_records_paginated("r", q="nothing")


def test_verified_index_can_return_filtered_empty_without_json(queries, tmp_path):
    (tmp_path / "clean.jsonl").unlink()
    pg = queries.store.pg
    pg.query_batch_records.return_value = {"total": 0, "items": [], "indexed_count": 2}
    pg.load_domain_records.return_value = {"r": [{"record_id": "b"}, {"record_id": "a"}]}
    for result in (queries.list_batch_records_paginated("r", q="%_"),
                   queries.get_domain_aggregation("jobs", q="%_", page=1)):
        assert result["backend"] == "postgresql"
        assert result["items"] == []
        assert result["total"] == 0
    queries.store.pg_ready = False
    with pytest.raises(RuntimeError, match="Incomplete"):
        queries.list_batch_records_paginated("r")


def test_failed_batch_retains_partial_evidence(queries, tmp_path):
    queries.store.read()["batches"]["r"].update(status="failed", error="interrupted", exit_code=3)
    (tmp_path / "run.json").write_text('{"exit_code":0}', encoding="utf-8")
    (tmp_path / "tasks.jsonl").write_text('{"task_id":"one"}\n{"task', encoding="utf-8")
    detail = queries.get_batch_detail("r")
    assert detail["run"]["error"] == "interrupted"
    assert detail["run"]["exit_code"] == 3
    assert detail["tasks"] == [{"task_id": "one"}]
    assert detail["incomplete_files"] == ["tasks.jsonl"]
    assert detail["attempts"] == []


def test_postgres_index_loss_and_idempotent_repair(queries, pg_store):
    queries.store.pg = pg_store
    rows = [{"source_id": "s", "record_id": key} for key in ["b", "a"]]
    with pg_store._connect() as conn:
        conn.execute(
            "INSERT INTO pdl_batches(run_id, source_id, domain, batch_dir, exit_code, clean_records) "
            "VALUES ('r', 's', 'jobs', %s, 0, 2)",
            (str(queries.data_dir),),
        )
    pg_store.ingest_batch_clean_records("r", "s", "jobs", rows)
    with pg_store._connect() as conn:
        conn.execute("DELETE FROM pdl_clean_records WHERE run_id = 'r' AND record_id = 'b'")
    assert queries.list_batch_records_paginated("r")["backend"] == "json_fallback"
    assert queries.get_domain_aggregation("jobs", page=1)["backend"] == "json_fallback"
    for _ in range(2):
        pg_store.ingest_batch_clean_records("r", "s", "jobs", rows)
        for result in (queries.list_batch_records_paginated("r", page=2, page_size=1),
                       queries.get_domain_aggregation("jobs", page=2, page_size=1)):
            assert result["backend"] == "postgresql"
            assert result["total"] == 2
            assert result["items"] == [rows[0]]
        filtered = queries.list_batch_records_paginated("r", q="%")
        assert filtered["backend"] == "postgresql"
        assert filtered["total"] == 0
