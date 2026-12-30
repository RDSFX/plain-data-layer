"""Builders for B1 hand-crafted demo_jobs and B4 demo_news standalone flow packages."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..runner.packager import build_package
from .mock_server import DEFAULT_FIXTURES_ROOT


def build_demo_jobs_package(
    dest_dir: str | Path,
    *,
    base_url: str = "http://127.0.0.1:18765",
    flow_version: str = "v1",
    require_path: str = "requirement",
    required_capabilities: list[str] | None = None,
    template_versions: dict[str, str] | None = None,
    fixtures_root: str | Path | None = None,
) -> dict[str, Any]:
    root = Path(fixtures_root) if fixtures_root else DEFAULT_FIXTURES_ROOT
    jobs_dir = root / "jobs"
    target = json.loads((jobs_dir / "target.json").read_text(encoding="utf-8"))

    site_cfg = {
        "base_url": base_url,
        "first_page_format": "embedded_json",
        "selector": "script#jobs",
        "start_endpoint": "/open",
        "cursor_endpoint": "/api/list",
        "cursor_param": "cursor",
        "detail_endpoint": "/api/detail/{id}",
        "items_path": "items",
        "total_path": "total",
        "has_next_path": "has_next",
        "next_path": "next",
        "item_id_field": "id",
        "details_required": True,
        "detail_task_prefix": "D",
        "pagination": {"mode": "cursor", "max_pages": 20},
        "retry_timeout": 1,
    }
    dispatch_cfg = {
        "list_mode": "serial",
        "details_parallelism": 2,
        "local_fallback": 1,
        "detail_timeout_retries": 1,
    }
    mapping_cfg = {
        "rule_version": f"jobs-map-{flow_version}",
        "fields": {
            "job_id": {"source": "list", "path": "id"},
            "title": {"source": "list", "path": "name"},
            "cities": {"source": "list", "path": "city"},
            "require": {"source": "detail", "path": require_path},
        },
    }
    keywords_cfg = {
        "rule_version": "jobs-kw-v1",
        "terms": ["SQL"],
        "fields": ["require", "title"],
    }
    return build_package(
        dest_dir,
        target=target,
        site_cfg=site_cfg,
        dispatch_cfg=dispatch_cfg,
        mapping_cfg=mapping_cfg,
        keywords_cfg=keywords_cfg,
        flow_version=flow_version,
        template_versions=template_versions
        or {
            "probe": "jobs_cursor/v1",
            "build": "list_with_details/v1",
            "schedule": "compare_dispatch/v1",
            "execute": "run_batch/v1",
            "clean": "clean_record/v1",
            "inspect": "inspect_batch/v1",
        },
        required_capabilities=required_capabilities or ["http"],
        fixtures_dir=jobs_dir,
        expected_jsonl_path=jobs_dir / "expected.jsonl",
    )


def build_demo_news_package(
    dest_dir: str | Path,
    *,
    base_url: str = "http://127.0.0.1:18765",
    flow_version: str = "v1",
    fixtures_root: str | Path | None = None,
) -> dict[str, Any]:
    root = Path(fixtures_root) if fixtures_root else DEFAULT_FIXTURES_ROOT
    news_dir = root / "news"
    target = json.loads((news_dir / "target.json").read_text(encoding="utf-8"))

    site_cfg = {
        "base_url": base_url,
        "first_page_format": "json",
        "start_endpoint": "/latest",
        "cursor_endpoint": "/api/news",
        "cursor_param": "cursor",
        "items_path": "items",
        "total_path": "total",
        "has_next_path": "has_next",
        "next_path": "next",
        "item_id_field": "id",
        "details_required": False,
        "pagination": {"mode": "cursor", "max_pages": 2},
        "retry_timeout": 1,
    }
    dispatch_cfg = {
        "list_mode": "serial",
        "details_parallelism": 1,
        "local_fallback": 1,
        "detail_timeout_retries": 1,
        "retry_invalid_response": target.get("retry_invalid_response", 1),
    }
    mapping_cfg = {
        "rule_version": f"news-map-{flow_version}",
        "fields": {
            "news_id": {"source": "list", "path": "id"},
            "title": {"source": "list", "path": "title"},
        },
    }
    return build_package(
        dest_dir,
        target=target,
        site_cfg=site_cfg,
        dispatch_cfg=dispatch_cfg,
        mapping_cfg=mapping_cfg,
        keywords_cfg={"rule_version": "news-kw-v1", "terms": [], "fields": []},
        flow_version=flow_version,
        required_capabilities=["http"],
        fixtures_dir=news_dir,
    )
