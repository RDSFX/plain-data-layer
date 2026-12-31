"""Declarative REST route table and dispatcher for the plain-data-layer platform server."""

from __future__ import annotations

import re
from urllib.parse import unquote

from .routes_agents import (
    _delete_custom_agent,
    _delete_orchestration,
    _get_agent_config,
    _get_agent_prompts,
    _get_custom_agent_detail,
    _get_custom_agents,
    _get_orchestration_detail,
    _get_orchestrations,
    _get_templates,
    _post_agent_config,
    _post_agent_curate_template,
    _post_agent_decisions,
    _post_agent_dispatch,
    _post_agent_intake,
    _post_agent_prompts,
    _post_agent_repair,
    _post_agent_revisions,
    _post_custom_agent_delete,
    _post_custom_agent_update,
    _post_custom_agents,
    _post_orchestration_clone,
    _post_orchestration_delete,
    _post_orchestration_reset,
    _post_orchestration_run,
    _post_orchestration_update,
    _post_orchestrations,
    _post_target_normalize,
)
from .routes_common import RequestContext, RouteHandler
from .routes_platform import (
    _delete_schedule,
    _get_aggregate,
    _get_batch_detail,
    _get_batch_provenance,
    _get_batch_records,
    _get_batches,
    _get_db_status,
    _get_health,
    _get_nodes,
    _get_schedules,
    _get_source_export,
    _get_source_pagination_preview,
    _get_state,
    _post_db_config,
    _post_db_sync,
    _post_db_test,
    _post_nodes,
    _post_nodes_chain,
    _post_nodes_delete,
    _post_nodes_import,
    _post_nodes_reload,
    _post_schedule_toggle,
    _post_schedules,
    _post_source_pagination_config,
    _post_source_replay,
    _post_source_run,
    _post_source_switch,
)
from .routes_sessions import (
    _delete_session,
    _get_session_detail,
    _get_session_stream,
    _get_sessions,
    _post_session_approve_candidate,
    _post_session_attach_local_browser,
    _post_session_cancel,
    _post_session_curate,
    _post_session_delete,
    _post_session_message,
    _post_session_reprobe,
    _post_sessions,
)

__all__ = [
    "RequestContext",
    "RouteHandler",
    "GET_ROUTES",
    "POST_ROUTES",
    "DELETE_ROUTES",
    "dispatch_route",
]

# ---------------- Declarative Route Tables ----------------
GET_ROUTES: list[tuple[re.Pattern[str], RouteHandler]] = [
    (re.compile(r"^/api/health$"), _get_health),
    (re.compile(r"^/api/db/status$"), _get_db_status),
    (re.compile(r"^/api/state$"), _get_state),
    (re.compile(r"^/api/schedules$"), _get_schedules),
    (re.compile(r"^/api/nodes$"), _get_nodes),
    (re.compile(r"^/api/agent/config$"), _get_agent_config),
    (re.compile(r"^/api/agent/prompts$"), _get_agent_prompts),
    (re.compile(r"^/api/agent/orchestrations$"), _get_orchestrations),
    (re.compile(r"^/api/agent/orchestrations/(?P<oid>[^/]+)/?$"), _get_orchestration_detail),
    (re.compile(r"^/api/agent/custom$"), _get_custom_agents),
    (re.compile(r"^/api/agent/custom/(?P<rid>[^/]+)/?$"), _get_custom_agent_detail),
    (re.compile(r"^/api/agent/templates$"), _get_templates),
    (re.compile(r"^/api/agent/sessions$"), _get_sessions),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/stream$"), _get_session_stream),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/?$"), _get_session_detail),
    (re.compile(r"^/api/batches$"), _get_batches),
    (re.compile(r"^/api/batches/(?P<run_id>[^/]+)/records$"), _get_batch_records),
    (re.compile(r"^/api/batches/(?P<run_id>[^/]+)/provenance$"), _get_batch_provenance),
    (re.compile(r"^/api/batches/(?P<run_id>[^/]+)/?$"), _get_batch_detail),
    (re.compile(r"^/api/aggregate/(?P<domain>[^/]+)/?$"), _get_aggregate),
    (re.compile(r"^/api/sources/(?P<source_id>[^/]+)/pagination-preview$"), _get_source_pagination_preview),
    (re.compile(r"^/api/sources/(?P<source_id>[^/]+)/export$"), _get_source_export),
]

POST_ROUTES: list[tuple[re.Pattern[str], RouteHandler]] = [
    (re.compile(r"^/api/db/test$"), _post_db_test),
    (re.compile(r"^/api/db/config$"), _post_db_config),
    (re.compile(r"^/api/db/sync$"), _post_db_sync),
    (re.compile(r"^/api/agent/config$"), _post_agent_config),
    (re.compile(r"^/api/agent/prompts$"), _post_agent_prompts),
    (re.compile(r"^/api/agent/orchestrations$"), _post_orchestrations),
    (re.compile(r"^/api/agent/orchestrations/(?P<oid>[^/]+)/update$"), _post_orchestration_update),
    (re.compile(r"^/api/agent/orchestrations/(?P<oid>[^/]+)/clone$"), _post_orchestration_clone),
    (re.compile(r"^/api/agent/orchestrations/(?P<oid>[^/]+)/reset$"), _post_orchestration_reset),
    (re.compile(r"^/api/agent/orchestrations/(?P<oid>[^/]+)/delete$"), _post_orchestration_delete),
    (re.compile(r"^/api/agent/orchestrations/(?P<oid>[^/]+)/run$"), _post_orchestration_run),
    (re.compile(r"^/api/agent/custom$"), _post_custom_agents),
    (re.compile(r"^/api/agent/custom/(?P<rid>[^/]+)/update$"), _post_custom_agent_update),
    (re.compile(r"^/api/agent/custom/(?P<rid>[^/]+)/delete$"), _post_custom_agent_delete),
    (re.compile(r"^/api/agent/target/normalize$"), _post_target_normalize),
    (re.compile(r"^/api/agent/sessions$"), _post_sessions),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/delete$"), _post_session_delete),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/cancel$"), _post_session_cancel),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/message$"), _post_session_message),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/approve-candidate$"), _post_session_approve_candidate),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/reprobe$"), _post_session_reprobe),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/curate-from-session$"), _post_session_curate),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/attach-local-browser$"), _post_session_attach_local_browser),
    (re.compile(r"^/api/agent/intake$"), _post_agent_intake),
    (re.compile(r"^/api/agent/revisions$"), _post_agent_revisions),
    (re.compile(r"^/api/agent/repair$"), _post_agent_repair),
    (re.compile(r"^/api/agent/curate-template$"), _post_agent_curate_template),
    (re.compile(r"^/api/agent/decisions$"), _post_agent_decisions),
    (re.compile(r"^/api/agent/dispatch$"), _post_agent_dispatch),
    (re.compile(r"^/api/sources/(?P<source_id>[^/]+)/pagination-config$"), _post_source_pagination_config),
    (re.compile(r"^/api/sources/(?P<source_id>[^/]+)/run$"), _post_source_run),
    (re.compile(r"^/api/sources/(?P<source_id>[^/]+)/switch$"), _post_source_switch),
    (re.compile(r"^/api/sources/(?P<source_id>[^/]+)/replay$"), _post_source_replay),
    (re.compile(r"^/api/nodes$"), _post_nodes),
    (re.compile(r"^/api/nodes/import$"), _post_nodes_import),
    (re.compile(r"^/api/nodes/chain$"), _post_nodes_chain),
    (re.compile(r"^/api/nodes/delete$"), _post_nodes_delete),
    (re.compile(r"^/api/nodes/reload$"), _post_nodes_reload),
    (re.compile(r"^/api/schedules/(?P<sch_id>[^/]+)/toggle$"), _post_schedule_toggle),
    (re.compile(r"^/api/schedules$"), _post_schedules),
]

DELETE_ROUTES: list[tuple[re.Pattern[str], RouteHandler]] = [
    (re.compile(r"^/api/schedules/(?P<sch_id>[^/]+)/?$"), _delete_schedule),
    (re.compile(r"^/api/agent/orchestrations/(?P<oid>[^/]+)/?$"), _delete_orchestration),
    (re.compile(r"^/api/agent/custom/(?P<rid>[^/]+)/?$"), _delete_custom_agent),
    (re.compile(r"^/api/agent/sessions/(?P<sid>[^/]+)/?$"), _delete_session),
]

_TABLES = {
    "GET": GET_ROUTES,
    "POST": POST_ROUTES,
    "DELETE": DELETE_ROUTES,
}


def dispatch_route(method: str, ctx: RequestContext) -> bool:
    for pattern, handler in _TABLES.get(method, ()):
        match = pattern.match(ctx.path)
        if match:
            ctx.params = {k: unquote(v) for k, v in match.groupdict().items()}
            handler(ctx)
            return True
    return False
