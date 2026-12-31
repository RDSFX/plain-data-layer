"""REST handlers for health, database, state, schedules, nodes, batches, aggregation, and sources."""

from __future__ import annotations

import logging

from .routes_common import RequestContext, _qs_first

logger = logging.getLogger(__name__)


def _get_health(ctx: RequestContext) -> None:
    ctx.send_json(200, {"ok": True, "version": "0.5.0", "database": ctx.service.get_db_status().get("backend")})


def _get_db_status(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.get_db_status())


def _get_state(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.get_pipeline_overview())


def _get_schedules(ctx: RequestContext) -> None:
    scheds = list(ctx.service.store.read().get("schedules", []))
    source_id = (_qs_first(ctx.qs, "source_id", "") or "").strip() or None
    if source_id:
        scheds = [s for s in scheds if s.get("source_id") == source_id]
    page_raw = _qs_first(ctx.qs, "page", None)
    if page_raw is not None:
        pg_num = max(1, int(page_raw or 1))
        ps = max(1, min(100, int(_qs_first(ctx.qs, "page_size", "8") or 8)))
        total = len(scheds)
        start = (pg_num - 1) * ps
        total_pages = max(1, (total + ps - 1) // ps) if total else 1
        ctx.send_json(
            200,
            {
                "items": scheds[start : start + ps],
                "total": total,
                "page": pg_num,
                "page_size": ps,
                "total_pages": total_pages,
            },
        )
        return
    ctx.send_json(200, {"schedules": scheds, "total": len(scheds)})


def _get_nodes(ctx: RequestContext) -> None:
    ctx.send_json(200, {"nodes": ctx.service.list_nodes(), "singbox": ctx.service.singbox.status()})


def _get_batches(ctx: RequestContext) -> None:
    source_id = (_qs_first(ctx.qs, "source_id", "") or "").strip() or None
    exit_raw = (_qs_first(ctx.qs, "exit_code", "") or "").strip()
    exit_code = int(exit_raw) if exit_raw != "" else None
    mode = (_qs_first(ctx.qs, "mode", "") or "").strip() or None
    q = (_qs_first(ctx.qs, "q", "") or "").strip() or None
    pg_num = int(_qs_first(ctx.qs, "page", "1") or 1)
    ps = int(_qs_first(ctx.qs, "page_size", "10") or 10)
    ctx.send_json(
        200,
        ctx.service.list_batches_paginated(
            source_id=source_id,
            exit_code=exit_code,
            mode=mode,
            q=q,
            page=pg_num,
            page_size=ps,
        ),
    )


def _get_batch_records(ctx: RequestContext) -> None:
    run_id = ctx.params["run_id"]
    anom_raw = (_qs_first(ctx.qs, "anomalies_only", "0") or "0").strip().lower()
    anomalies_only = anom_raw in ("1", "true", "yes")
    q = (_qs_first(ctx.qs, "q", "") or "").strip() or None
    pg_num = int(_qs_first(ctx.qs, "page", "1") or 1)
    ps = int(_qs_first(ctx.qs, "page_size", "10") or 10)
    ctx.send_json(
        200,
        ctx.service.list_batch_records_paginated(
            run_id,
            anomalies_only=anomalies_only,
            q=q,
            page=pg_num,
            page_size=ps,
        ),
    )


def _get_batch_provenance(ctx: RequestContext) -> None:
    run_id = ctx.params["run_id"]
    record_id = _qs_first(ctx.qs, "record_id", "") or ""
    ctx.send_json(200, ctx.service.get_record_provenance(run_id, record_id))


def _get_batch_detail(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.get_batch_detail(ctx.params["run_id"]))


def _get_aggregate(ctx: RequestContext) -> None:
    dom = ctx.params["domain"]
    page_raw = _qs_first(ctx.qs, "page", None)
    page_val = int(page_raw) if page_raw not in (None, "") else None
    ps = int(_qs_first(ctx.qs, "page_size", "10") or 10)
    src_filter = (_qs_first(ctx.qs, "source_id", "") or "").strip() or None
    q = (_qs_first(ctx.qs, "q", "") or "").strip() or None
    ctx.send_json(
        200,
        ctx.service.get_domain_aggregation(
            dom,
            page=page_val,
            page_size=ps,
            source_id=src_filter,
            q=q,
        ),
    )


def _get_source_pagination_preview(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.preview_pagination_decision(ctx.params["source_id"]))


def _get_source_export(ctx: RequestContext) -> None:
    ver = _qs_first(ctx.qs, "version", None)
    zip_path = ctx.service.export_version(ctx.params["source_id"], ver)
    ctx.send_bytes(200, zip_path.read_bytes(), "application/zip", download_name=zip_path.name)


def _post_db_test(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.test_db_connection(ctx.body or None))


def _post_db_config(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.update_db_config(ctx.body))


def _post_db_sync(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.sync_local_to_pg())


def _post_source_pagination_config(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.update_source_pagination_config(ctx.params["source_id"], ctx.body))


def _post_source_run(ctx: RequestContext) -> None:
    source_id = ctx.params["source_id"]
    body = ctx.body
    run_cfg = dict(body.get("run_cfg") or {})
    if ctx.default_mock_base_url and source_id in ("demo_jobs", "demo_news") and "base_url_override" not in run_cfg:
        run_cfg["base_url_override"] = ctx.default_mock_base_url
        run_cfg.setdefault("reset_mock_server", True)
    res = ctx.service.run_source(
        source_id,
        version=body.get("version"),
        run_cfg=run_cfg,
        mode=str(body.get("mode") or "run"),
        batch_label=body.get("batch_label"),
        clean_overrides=body.get("clean_overrides"),
        check_expected=body.get("check_expected"),
    )
    if bool(body.get("record_pagination_session", False)) and res.get("pagination_decision"):
        try:
            pd_sess = ctx.orchestrator.run_pagination_decide(
                source_id=source_id,
                actual_decision=res["pagination_decision"],
                batch_run_id=res.get("run_id"),
            )
            res["pagination_session_id"] = pd_sess["session_id"]
        except Exception:
            logger.warning("Failed recording pagination decision session for source_id=%s", source_id, exc_info=True)
    ctx.send_json(200, res)


def _post_source_switch(ctx: RequestContext) -> None:
    res = ctx.service.switch_version(
        ctx.params["source_id"],
        str(ctx.body["version"]),
        note=str(ctx.body.get("note") or ""),
    )
    ctx.send_json(200, res)


def _post_source_replay(ctx: RequestContext) -> None:
    res = ctx.service.replay_batch(
        ctx.params["source_id"],
        str(ctx.body["source_run_id"]),
        version=ctx.body.get("version"),
        clean_overrides=ctx.body.get("clean_overrides"),
    )
    ctx.send_json(200, res)


def _post_nodes(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.update_node(str(ctx.body["node_id"]), ctx.body))


def _post_nodes_import(ctx: RequestContext) -> None:
    res = ctx.service.import_singbox_urls(
        str(ctx.body.get("uris") or ctx.body.get("url") or ""),
        role=str(ctx.body.get("role") or "relay"),
        enabled=bool(ctx.body.get("enabled", True)),
    )
    ctx.send_json(200, res)


def _post_nodes_chain(ctx: RequestContext) -> None:
    res = ctx.service.create_chain_node(
        relay_node_id=str(ctx.body["relay_node_id"]),
        exit_node_id=str(ctx.body["exit_node_id"]),
        name=str(ctx.body.get("name") or ""),
        enabled=bool(ctx.body.get("enabled", True)),
    )
    ctx.send_json(200, res)


def _post_nodes_delete(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.delete_node(str(ctx.body["node_id"])))


def _post_nodes_reload(ctx: RequestContext) -> None:
    ctx.send_json(200, {"singbox": ctx.service.singbox.reload(ctx.service.list_nodes())})


def _post_schedule_toggle(ctx: RequestContext) -> None:
    enabled = bool(ctx.body.get("enabled", True))
    ctx.send_json(200, ctx.service.toggle_schedule(ctx.params["sch_id"], enabled))


def _post_schedules(ctx: RequestContext) -> None:
    res = ctx.service.add_schedule(
        str(ctx.body["source_id"]),
        str(ctx.body.get("cron") or "0 9 * * *"),
        str(ctx.body.get("name") or ""),
    )
    ctx.send_json(200, res)


def _delete_schedule(ctx: RequestContext) -> None:
    ctx.send_json(200, ctx.service.delete_schedule(ctx.params["sch_id"]))
