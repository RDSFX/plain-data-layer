"""PostgreSQL snapshot persistence, batch record ingest, session sync, and disk sync."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .pg_schema import (
    _KNOWN_NODE_KEYS,
    _iso_from_db,
    _jsonb,
    _now_iso,
    _ts_or_none,
)


def _save_sources_and_versions(conn: Any, sources: dict[str, Any]) -> None:
    existing_sids = {r["source_id"] for r in conn.execute("SELECT source_id FROM pdl_sources").fetchall()}
    keep_sids = set(sources.keys())
    for stale_sid in existing_sids - keep_sids:
        conn.execute("DELETE FROM pdl_sources WHERE source_id = %s", (stale_sid,))

    for sid, src in sources.items():
        meta = {
            k: v
            for k, v in src.items()
            if k
            not in (
                "source_id",
                "name",
                "domain",
                "url",
                "active_version",
                "active_batch_id",
                "versions",
                "version_history",
            )
        }
        conn.execute(
            """
            INSERT INTO pdl_sources
                (source_id, name, domain, url, active_version, active_batch_id, version_history, meta, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (source_id) DO UPDATE SET
                name = EXCLUDED.name,
                domain = EXCLUDED.domain,
                url = EXCLUDED.url,
                active_version = EXCLUDED.active_version,
                active_batch_id = EXCLUDED.active_batch_id,
                version_history = EXCLUDED.version_history,
                meta = EXCLUDED.meta,
                updated_at = NOW()
            """,
            (
                sid,
                str(src.get("name") or sid),
                str(src.get("domain") or "recruitment"),
                str(src.get("url") or ""),
                src.get("active_version"),
                src.get("active_batch_id"),
                _jsonb(src.get("version_history") or []),
                _jsonb(meta),
            ),
        )
        vers: dict[str, Any] = src.get("versions") or {}
        for ver, vinfo in vers.items():
            conn.execute(
                """
                INSERT INTO pdl_source_versions
                    (source_id, version, target_version, package_dir, manifest_sha256,
                     required_capabilities, template_versions, dual_verify, status, note, registered_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s::timestamptz, NOW()))
                ON CONFLICT (source_id, version) DO UPDATE SET
                    target_version = EXCLUDED.target_version,
                    package_dir = EXCLUDED.package_dir,
                    manifest_sha256 = EXCLUDED.manifest_sha256,
                    required_capabilities = EXCLUDED.required_capabilities,
                    template_versions = EXCLUDED.template_versions,
                    dual_verify = EXCLUDED.dual_verify,
                    status = EXCLUDED.status,
                    note = EXCLUDED.note,
                    registered_at = EXCLUDED.registered_at
                """,
                (
                    sid,
                    str(ver),
                    int(vinfo.get("target_version") or 1),
                    str(vinfo.get("package_dir") or ""),
                    str(vinfo.get("manifest_sha256") or ""),
                    _jsonb(vinfo.get("required_capabilities") or ["http"]),
                    _jsonb(vinfo.get("template_versions") or {}),
                    _jsonb(vinfo["dual_verify"]) if vinfo.get("dual_verify") is not None else None,
                    str(vinfo.get("status") or "accepted"),
                    str(vinfo.get("note") or ""),
                    _ts_or_none(vinfo.get("registered_at")),
                ),
            )


def _save_batches(conn: Any, batches: dict[str, Any], sources: dict[str, Any]) -> None:
    for run_id, b in batches.items():
        qs = b.get("quality_summary") or {}
        sid = str(b.get("source_id") or "")
        dom = str(b.get("domain") or (sources.get(sid) or {}).get("domain") or "")
        conn.execute(
            """
            INSERT INTO pdl_batches
                (run_id, source_id, domain, flow_version, pinned_version, mode, batch_label,
                 batch_dir, exit_code, gate_decision, unique_records, clean_records,
                 completed_pages, global_coverage, duration_ms, site_requests, model_calls,
                 started_at, finished_at, quality_summary, run_payload)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    COALESCE(%s::timestamptz, NOW()), %s::timestamptz, %s, %s)
            ON CONFLICT (run_id) DO UPDATE SET
                source_id = EXCLUDED.source_id,
                domain = EXCLUDED.domain,
                flow_version = EXCLUDED.flow_version,
                pinned_version = EXCLUDED.pinned_version,
                mode = EXCLUDED.mode,
                batch_label = EXCLUDED.batch_label,
                batch_dir = EXCLUDED.batch_dir,
                exit_code = EXCLUDED.exit_code,
                gate_decision = EXCLUDED.gate_decision,
                unique_records = EXCLUDED.unique_records,
                clean_records = EXCLUDED.clean_records,
                completed_pages = EXCLUDED.completed_pages,
                global_coverage = EXCLUDED.global_coverage,
                duration_ms = EXCLUDED.duration_ms,
                site_requests = EXCLUDED.site_requests,
                model_calls = EXCLUDED.model_calls,
                finished_at = EXCLUDED.finished_at,
                quality_summary = EXCLUDED.quality_summary,
                run_payload = EXCLUDED.run_payload
            """,
            (
                run_id,
                sid,
                dom,
                str(b.get("flow_version") or ""),
                str(b.get("pinned_version") or b.get("flow_version") or ""),
                str(b.get("mode") or "run"),
                b.get("batch_label"),
                str(b.get("batch_dir") or ""),
                int(b.get("exit_code") if b.get("exit_code") is not None else -1),
                str(b.get("gate_decision") or qs.get("gate_decision") or ""),
                int(qs.get("unique_records") if qs.get("unique_records") is not None else (b.get("unique_records") or 0)),
                int(qs.get("clean_records") if qs.get("clean_records") is not None else (b.get("clean_records") or 0)),
                int(qs.get("completed_pages") if qs.get("completed_pages") is not None else (b.get("completed_pages") or 0)),
                qs.get("global_coverage"),
                int(b.get("duration_ms") or 0),
                int(b.get("site_requests") or 0),
                int(b.get("model_calls") or 0),
                _ts_or_none(b.get("started_at")),
                _ts_or_none(b.get("finished_at")),
                _jsonb(qs),
                _jsonb(b),
            ),
        )


def _save_in_flight(conn: Any, in_flight: dict[str, Any]) -> None:
    conn.execute("DELETE FROM pdl_in_flight")
    for pbid, h in in_flight.items():
        conn.execute(
            """
            INSERT INTO pdl_in_flight
                (platform_batch_id, source_id, pinned_version, package_dir, baseline_batch_id, started_at, payload)
            VALUES (%s, %s, %s, %s, %s, COALESCE(%s::timestamptz, NOW()), %s)
            """,
            (
                pbid,
                str(h.get("source_id") or ""),
                str(h.get("pinned_version") or ""),
                str(h.get("package_dir") or ""),
                h.get("baseline_batch_id"),
                _ts_or_none(h.get("started_at")),
                _jsonb(h),
            ),
        )


def _save_nodes(conn: Any, nodes: list[dict[str, Any]]) -> None:
    conn.execute("DELETE FROM pdl_nodes")
    for idx, n in enumerate(nodes):
        extra = {k: v for k, v in n.items() if k not in _KNOWN_NODE_KEYS}
        conn.execute(
            """
            INSERT INTO pdl_nodes
                (node_id, name, mode, role, enabled, endpoint, proxy_url, server_hint,
                 relay_node_id, exit_node_id, capabilities, max_concurrency, rate_limit_rps,
                 extra, sort_order, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            """,
            (
                str(n["node_id"]),
                str(n.get("name") or n["node_id"]),
                str(n.get("mode") or "direct"),
                str(n.get("role") or ""),
                bool(n.get("enabled", True)),
                str(n.get("endpoint") or ""),
                str(n.get("proxy_url") or ""),
                str(n.get("server_hint") or ""),
                n.get("relay_node_id"),
                n.get("exit_node_id"),
                _jsonb(n.get("capabilities") or []),
                int(n.get("max_concurrency") or 4),
                int(n.get("rate_limit_rps") or 10),
                _jsonb(extra),
                idx,
            ),
        )


def _save_schedules(conn: Any, schedules: list[dict[str, Any]]) -> None:
    conn.execute("DELETE FROM pdl_schedules")
    for sch in schedules:
        conn.execute(
            """
            INSERT INTO pdl_schedules
                (schedule_id, source_id, name, cron, enabled, next_run_at, last_run_at, last_exit_code, last_error, created_at)
            VALUES (%s, %s, %s, %s, %s, %s::timestamptz, %s::timestamptz, %s, %s, COALESCE(%s::timestamptz, NOW()))
            """,
            (
                str(sch["schedule_id"]),
                str(sch.get("source_id") or ""),
                str(sch.get("name") or sch["schedule_id"]),
                str(sch.get("cron") or "0 9 * * *"),
                bool(sch.get("enabled", True)),
                _ts_or_none(sch.get("next_run_at")),
                _ts_or_none(sch.get("last_run_at")),
                sch.get("last_exit_code"),
                sch.get("last_error"),
                _ts_or_none(sch.get("created_at")),
            ),
        )


def _save_agent_invocations(conn: Any, invocations: list[dict[str, Any]]) -> None:
    existing_inv_cnt = int(
        conn.execute("SELECT COUNT(*) AS cnt FROM pdl_agent_invocations").fetchone()["cnt"]
    )
    if len(invocations) < existing_inv_cnt:
        conn.execute("DELETE FROM pdl_agent_invocations")
        existing_inv_cnt = 0
    for inv in invocations[existing_inv_cnt:]:
        conn.execute(
            """
            INSERT INTO pdl_agent_invocations
                (session_id, source_id, batch_id, trigger, initiated_by, invoked_at)
            VALUES (%s, %s, %s, %s, %s, COALESCE(%s::timestamptz, NOW()))
            """,
            (
                str(inv.get("session_id") or ""),
                str(inv.get("source_id") or ""),
                str(inv.get("batch_id") or ""),
                str(inv.get("trigger") or "manual_revision"),
                str(inv.get("initiated_by") or "human"),
                _ts_or_none(inv.get("at")),
            ),
        )


class _PostgresSyncMixin:
    """Snapshot persistence, clean-record ingest, session sync, and disk import helpers."""

    @contextmanager
    def _transaction(self, conn):
        if conn is not None:
            yield conn
        else:
            with self._lock, self._connect() as owned:
                yield owned

    @staticmethod
    def _snapshot_revision(conn: Any) -> int:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('plain_data_layer.snapshot'), 1)")
        row = conn.execute("SELECT value FROM pdl_schema_meta WHERE key = 'state_revision'").fetchone()
        return int(row["value"]) if row else 0

    def save_state_snapshot(
        self, state: dict[str, Any], *, batch_records=None, expected_revision=None, _conn=None
    ) -> int:
        """Transactionally upsert canonical platform state into PostgreSQL."""
        sources: dict[str, Any] = state.get("sources") or {}
        batches: dict[str, Any] = state.get("batches") or {}
        in_flight: dict[str, Any] = state.get("in_flight") or {}
        nodes: list[dict[str, Any]] = state.get("nodes") or []
        schedules: list[dict[str, Any]] = state.get("schedules") or []
        invocations: list[dict[str, Any]] = state.get("agent_invocations") or []

        with self._transaction(_conn) as conn:
            revision = self._snapshot_revision(conn)
            if expected_revision is not None and expected_revision != revision:
                raise RuntimeError("PostgreSQL state revision conflict")
            _save_sources_and_versions(conn, sources)
            _save_batches(conn, batches, sources)
            _save_in_flight(conn, in_flight)
            _save_nodes(conn, nodes)
            _save_schedules(conn, schedules)
            _save_agent_invocations(conn, invocations)
            if batch_records is not None:
                self.ingest_batch_clean_records(*batch_records, _conn=conn)
            conn.execute(
                """INSERT INTO pdl_schema_meta (key, value) VALUES ('state_revision', %s)
                   ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()""",
                (_jsonb(revision + 1),),
            )
            if _conn is None:
                self._tables = self._refresh_table_counts(conn)
            return revision + 1

    def load_state_snapshot(self, *, _conn=None) -> dict[str, Any]:
        """Load canonical state dict matching state.json format."""
        with self._transaction(_conn) as conn:
            revision = self._snapshot_revision(conn)
            sources: dict[str, Any] = {}
            for r in conn.execute("SELECT * FROM pdl_sources ORDER BY source_id").fetchall():
                extra = r.get("meta") if isinstance(r.get("meta"), dict) else {}
                sources[r["source_id"]] = {
                    **extra,
                    "source_id": r["source_id"],
                    "name": r["name"],
                    "domain": r["domain"],
                    "url": r["url"],
                    "active_version": r["active_version"],
                    "active_batch_id": r["active_batch_id"],
                    "versions": {},
                    "version_history": r.get("version_history") or [],
                }
            for vr in conn.execute("SELECT * FROM pdl_source_versions ORDER BY source_id, registered_at").fetchall():
                src = sources.get(vr["source_id"])
                if not src:
                    continue
                src["versions"][vr["version"]] = {
                    "version": vr["version"],
                    "target_version": vr["target_version"],
                    "package_dir": vr["package_dir"],
                    "manifest_sha256": vr["manifest_sha256"],
                    "required_capabilities": vr.get("required_capabilities") or ["http"],
                    "template_versions": vr.get("template_versions") or {},
                    "dual_verify": vr.get("dual_verify"),
                    "status": vr["status"],
                    "note": vr["note"],
                    "registered_at": _iso_from_db(vr.get("registered_at")),
                }

            batches: dict[str, Any] = {}
            for br in conn.execute("SELECT * FROM pdl_batches ORDER BY started_at DESC").fetchall():
                payload = dict(br["run_payload"]) if isinstance(br.get("run_payload"), dict) else {}
                payload.setdefault("run_id", br["run_id"])
                payload.setdefault("source_id", br["source_id"])
                payload.setdefault("flow_version", br["flow_version"])
                payload.setdefault("pinned_version", br["pinned_version"])
                payload.setdefault("mode", br["mode"])
                payload.setdefault("batch_label", br.get("batch_label"))
                payload.setdefault("batch_dir", br["batch_dir"])
                payload.setdefault("exit_code", br["exit_code"])
                payload.setdefault("gate_decision", br["gate_decision"])
                payload.setdefault("duration_ms", br["duration_ms"])
                payload.setdefault("site_requests", br["site_requests"])
                payload.setdefault("model_calls", br["model_calls"])
                payload.setdefault("started_at", _iso_from_db(br.get("started_at")))
                if br.get("finished_at") is not None:
                    payload.setdefault("finished_at", _iso_from_db(br.get("finished_at")))
                payload["quality_summary"] = br.get("quality_summary") or payload.get("quality_summary") or {}
                batches[br["run_id"]] = payload

            in_flight: dict[str, Any] = {}
            for ir in conn.execute("SELECT * FROM pdl_in_flight ORDER BY started_at").fetchall():
                in_flight[ir["platform_batch_id"]] = ir.get("payload") or {
                    "platform_batch_id": ir["platform_batch_id"],
                    "source_id": ir["source_id"],
                    "pinned_version": ir["pinned_version"],
                    "package_dir": ir["package_dir"],
                    "baseline_batch_id": ir.get("baseline_batch_id"),
                    "started_at": _iso_from_db(ir.get("started_at")),
                }

            nodes: list[dict[str, Any]] = []
            for nr in conn.execute("SELECT * FROM pdl_nodes ORDER BY sort_order, node_id").fetchall():
                extra = dict(nr["extra"]) if isinstance(nr.get("extra"), dict) else {}
                item: dict[str, Any] = {
                    **extra,
                    "node_id": nr["node_id"],
                    "name": nr["name"],
                    "mode": nr["mode"],
                    "enabled": bool(nr["enabled"]),
                    "capabilities": nr.get("capabilities") or [],
                    "max_concurrency": int(nr["max_concurrency"]),
                    "rate_limit_rps": int(nr["rate_limit_rps"]),
                }
                if nr.get("role"):
                    item["role"] = nr["role"]
                if nr.get("endpoint"):
                    item["endpoint"] = nr["endpoint"]
                if nr.get("proxy_url"):
                    item["proxy_url"] = nr["proxy_url"]
                if nr.get("server_hint"):
                    item["server_hint"] = nr["server_hint"]
                if nr.get("relay_node_id"):
                    item["relay_node_id"] = nr["relay_node_id"]
                if nr.get("exit_node_id"):
                    item["exit_node_id"] = nr["exit_node_id"]
                nodes.append(item)

            schedules: list[dict[str, Any]] = []
            for sr in conn.execute("SELECT * FROM pdl_schedules ORDER BY created_at DESC").fetchall():
                schedules.append(
                    {
                        "schedule_id": sr["schedule_id"],
                        "source_id": sr["source_id"],
                        "name": sr["name"],
                        "cron": sr["cron"],
                        "enabled": bool(sr["enabled"]),
                        "next_run_at": _iso_from_db(sr.get("next_run_at")),
                        "last_run_at": _iso_from_db(sr.get("last_run_at")),
                        "last_exit_code": sr.get("last_exit_code"),
                        **({"last_error": sr["last_error"]} if sr.get("last_error") else {}),
                        "created_at": _iso_from_db(sr.get("created_at")),
                    }
                )

            invocations: list[dict[str, Any]] = []
            for ar in conn.execute("SELECT * FROM pdl_agent_invocations ORDER BY id").fetchall():
                invocations.append(
                    {
                        "session_id": ar["session_id"],
                        "source_id": ar["source_id"],
                        "batch_id": ar["batch_id"],
                        "trigger": ar["trigger"],
                        "initiated_by": ar["initiated_by"],
                        "at": _iso_from_db(ar.get("invoked_at")),
                    }
                )

            if _conn is None:
                self._tables = self._refresh_table_counts(conn)
            return {
                "_pg_revision": revision,
                "sources": sources,
                "batches": batches,
                "in_flight": in_flight,
                "nodes": nodes,
                "schedules": schedules,
                "agent_invocations": invocations,
                "updated_at": _now_iso(),
            }

    # ---------------- Clean Records & Agent Sessions ----------------
    def ingest_batch_clean_records(
        self,
        run_id: str,
        source_id: str,
        domain: str,
        rows: list[dict[str, Any]],
        *, _conn=None,
    ) -> int:
        count = 0
        with self._transaction(_conn) as conn:
            conn.execute("DELETE FROM pdl_clean_records WHERE run_id = %s", (run_id,))
            for idx, r in enumerate(rows):
                rec_id = str(r.get("record_id") or r.get("job_id") or r.get("news_id") or f"{source_id}:{idx}")
                title = str(r.get("title") or r.get("name") or rec_id)
                cities = r.get("cities") if isinstance(r.get("cities"), list) else (
                    r.get("locations") if isinstance(r.get("locations"), list) else []
                )
                keywords = r.get("keywords") if isinstance(r.get("keywords"), list) else []
                anomalies = r.get("anomalies") if isinstance(r.get("anomalies"), list) else []
                raw_refs = r.get("raw_refs") if isinstance(r.get("raw_refs"), list) else []
                conn.execute(
                    """
                    INSERT INTO pdl_clean_records
                        (run_id, record_id, source_id, domain, title, cities, keywords,
                         has_anomalies, anomalies, raw_refs, record_json, collected_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s::timestamptz, NOW()))
                    ON CONFLICT (run_id, record_id) DO UPDATE SET
                        source_id = EXCLUDED.source_id,
                        domain = EXCLUDED.domain,
                        title = EXCLUDED.title,
                        cities = EXCLUDED.cities,
                        keywords = EXCLUDED.keywords,
                        has_anomalies = EXCLUDED.has_anomalies,
                        anomalies = EXCLUDED.anomalies,
                        raw_refs = EXCLUDED.raw_refs,
                        record_json = EXCLUDED.record_json
                    """,
                    (
                        run_id,
                        rec_id,
                        source_id,
                        domain,
                        title,
                        _jsonb(cities),
                        _jsonb(keywords),
                        bool(anomalies),
                        _jsonb(anomalies),
                        _jsonb(raw_refs),
                        _jsonb(r),
                        _ts_or_none(r.get("collected_at")),
                    ),
                )
                count += 1
            actual = conn.execute("SELECT COUNT(*) AS n FROM pdl_clean_records WHERE run_id = %s", (run_id,)).fetchone()
            if int(actual["n"]) != len(rows):
                raise ValueError(f"Incomplete clean record index for {run_id}")
            if _conn is None:
                self._tables = self._refresh_table_counts(conn)
        return count

    def sync_session(
        self,
        session_meta: dict[str, Any],
        target: dict[str, Any] | None = None,
        events: list[dict[str, Any]] | None = None,
        *,
        ticket_count: int = 0,
        decision_count: int = 0,
        _conn=None,
    ) -> None:
        sid = str(session_meta["session_id"])
        with self._transaction(_conn) as conn:
            conn.execute(
                """
                INSERT INTO pdl_agent_sessions
                    (session_id, title, kind, initiated_by, source_id, domain, status, active_role,
                     progress_message, ticket_count, decision_count, meta, target, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        COALESCE(%s::timestamptz, NOW()), COALESCE(%s::timestamptz, NOW()))
                ON CONFLICT (session_id) DO UPDATE SET
                    title = EXCLUDED.title,
                    kind = EXCLUDED.kind,
                    initiated_by = EXCLUDED.initiated_by,
                    source_id = EXCLUDED.source_id,
                    domain = EXCLUDED.domain,
                    status = EXCLUDED.status,
                    active_role = EXCLUDED.active_role,
                    progress_message = EXCLUDED.progress_message,
                    ticket_count = EXCLUDED.ticket_count,
                    decision_count = EXCLUDED.decision_count,
                    meta = EXCLUDED.meta,
                    target = EXCLUDED.target,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    sid,
                    str(session_meta.get("title") or sid),
                    str(session_meta.get("kind") or "intake"),
                    str(session_meta.get("initiated_by") or "user"),
                    str(session_meta.get("source_id") or ""),
                    str(session_meta.get("domain") or ""),
                    str(session_meta.get("status") or "idle"),
                    str(session_meta.get("active_role") or ""),
                    str(session_meta.get("progress_message") or ""),
                    int(ticket_count),
                    int(decision_count),
                    _jsonb(session_meta),
                    _jsonb(target or {}),
                    _ts_or_none(session_meta.get("created_at")),
                    _ts_or_none(session_meta.get("updated_at")),
                ),
            )
            if events is not None:
                for idx, ev in enumerate(events, start=1):
                    data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
                    role = str(data.get("role") or data.get("target_role") or data.get("active_role") or "")
                    tid = str(data.get("ticket_id") or "")
                    conn.execute(
                        """
                        INSERT INTO pdl_agent_events (session_id, seq, event_type, role, ticket_id, payload, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s, COALESCE(%s::timestamptz, NOW()))
                        ON CONFLICT (session_id, seq) DO UPDATE SET
                            event_type = EXCLUDED.event_type,
                            role = EXCLUDED.role,
                            ticket_id = EXCLUDED.ticket_id,
                            payload = EXCLUDED.payload
                        """,
                        (
                            sid,
                            idx,
                            str(ev.get("type") or "event"),
                            role,
                            tid,
                            _jsonb(ev),
                            _ts_or_none(ev.get("timestamp")),
                        ),
                    )
            if _conn is None:
                self._tables = self._refresh_table_counts(conn)

    def delete_session(self, session_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM pdl_agent_sessions WHERE session_id = %s", (session_id,))
            self._tables = self._refresh_table_counts(conn)

    def sync_from_disk(self, state, runs_dir: Path, sessions_dir: Path, *, dry_run=True, confirm_replace=False):
        from .pg_migration import migrate

        return migrate(self, state, runs_dir, sessions_dir, dry_run=dry_run, confirm_replace=confirm_replace)
