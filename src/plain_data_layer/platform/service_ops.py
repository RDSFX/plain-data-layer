"""Platform service mixin for PostgreSQL ops, manual revisions, SingBox/nodes, schedules, and LLM config."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from ..agents.config import load_llm_config, save_llm_config, validate_llm_config
from ..runner.utils import read_json, utc_now_iso
from .cron import BEIJING, next_cron
from .pg_store import save_db_config
from .singbox import make_node_id, next_free_port, parse_proxy_uris

logger = logging.getLogger(__name__)


class _PlatformOpsMixin:
    """Database, node, schedule, manual revision, and LLM configuration operations."""

    def get_db_status(self) -> dict[str, Any]:
        return self.store.db_status()

    def test_db_connection(self, cfg_override: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.store.pg.test_connection(cfg_override)

    def update_db_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        saved = save_db_config(self.store.pg.config_path, updates)
        self.store.pg._enabled_flag = bool(saved.get("enabled", True))
        connected = self.store.pg.probe(force=True)
        if connected:
            self.store._bootstrap_pg()
        return self.store.db_status()

    def sync_local_to_pg(self) -> dict[str, Any]:
        if not self.store.pg.probe(force=True):
            raise RuntimeError(self.store.pg.status().get("last_error") or "PostgreSQL 无法连接")
        disk_state = read_json(self.store.state_file)
        summary = self.store.pg.sync_from_disk(disk_state, self.store.runs_dir, self.data_dir / "sessions")
        return {"synced": summary, "database": self.store.db_status()}

    # ---------------- Manual Revision (A09) ----------------
    def initiate_manual_revision(
        self,
        *,
        source_id: str,
        batch_id: str,
        issue: str,
        initiated_by: str = "human",
    ) -> dict[str, Any]:
        """Human-initiated revision linked to a historical batch; old active version stays untouched."""
        st = self.store.read()
        src = st["sources"].get(source_id)
        if not src:
            raise KeyError(f"Source not found: {source_id}")
        batch = st["batches"].get(batch_id)
        if not batch:
            raise KeyError(f"Batch not found: {batch_id}")
        active_ver = src["active_version"]
        pkg_dir = Path(src["versions"][active_ver]["package_dir"])
        target = read_json(pkg_dir / "target.json")

        session = self.workbench.create_session(
            title=f"人工修正 · {source_id} · {batch_id}",
            target=target,
            raw_input={"issue": issue, "batch_id": batch_id, "source_id": source_id},
            kind="revision",
            linked_batch_id=batch_id,
            linked_batch_dir=batch["batch_dir"],
            base_flow_version=active_ver,
            initiated_by=initiated_by,
        )
        self.store.mutate(
            lambda s: s["agent_invocations"].append(
                {
                    "session_id": session["session_id"],
                    "source_id": source_id,
                    "batch_id": batch_id,
                    "trigger": "manual_revision",
                    "initiated_by": initiated_by,
                    "at": utc_now_iso(),
                }
            )
        )
        return session

    # ---------------- Nodes, sing-box URL Import & Chained Proxies (B2), Schedules (A6) ----------------
    def list_nodes(self) -> list[dict[str, Any]]:
        return self.store.read().get("nodes", [])

    def update_node(self, node_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            for n in st["nodes"]:
                if n["node_id"] == node_id:
                    for k in ("enabled", "max_concurrency", "rate_limit_rps", "capabilities", "name", "mode", "role", "proxy_url", "endpoint"):
                        if k in patch:
                            n[k] = patch[k]
                    return n
            raise KeyError(f"Node not found: {node_id}")

        updated = self.store.mutate(_mut)
        if updated.get("mode") in ("singbox", "chain"):
            self.singbox.reload(self.list_nodes())
        return updated

    def delete_node(self, node_id: str) -> dict[str, Any]:
        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            nodes = st["nodes"]
            target = next((n for n in nodes if n["node_id"] == node_id), None)
            if not target:
                raise KeyError(f"Node not found: {node_id}")
            # Prevent deleting a relay/exit currently referenced by a chain
            referencing = [
                n["node_id"]
                for n in nodes
                if n.get("mode") == "chain" and node_id in (n.get("relay_node_id"), n.get("exit_node_id"))
            ]
            if referencing:
                raise ValueError(f"该节点正被链式代理 {referencing} 引用，请先删除对应链式节点。")
            st["nodes"] = [n for n in nodes if n["node_id"] != node_id]
            return target

        removed = self.store.mutate(_mut)
        priv = self.singbox.load_private()
        if node_id in priv:
            priv.pop(node_id, None)
            self.singbox.save_private(priv)
        if removed.get("mode") in ("singbox", "chain"):
            self.singbox.reload(self.list_nodes())
        return {"deleted": node_id, "singbox": self.singbox.status()}

    def import_singbox_urls(
        self,
        uri_text: str,
        *,
        role: str = "relay",
        enabled: bool = True,
        start_port: int = 20801,
    ) -> dict[str, Any]:
        """Import one or more VLESS URIs into managed sing-box nodes (credentials stay private)."""
        if role not in ("relay", "exit"):
            raise ValueError("节点角色仅支持 relay（前置/直出）或 exit（落地）。")
        parsed_items = parse_proxy_uris(uri_text)
        private = self.singbox.load_private()
        imported: list[dict[str, Any]] = []

        def _mut(st: dict[str, Any]) -> list[dict[str, Any]]:
            nodes = st["nodes"]
            for label, outbound in parsed_items:
                nid = make_node_id(label, outbound)
                existing = next((n for n in nodes if n["node_id"] == nid), None)
                private[nid] = outbound
                server_hint = f"{outbound['server']}:{outbound['server_port']}"
                if existing:
                    existing["name"] = label
                    existing["role"] = role
                    existing["server_hint"] = server_hint
                    existing["enabled"] = enabled
                    imported.append(existing)
                else:
                    port = next_free_port(nodes, start_port=start_port)
                    endpoint = f"http://127.0.0.1:{port}"
                    rec = {
                        "node_id": nid,
                        "name": label,
                        "mode": "singbox",
                        "role": role,
                        "enabled": enabled,
                        "endpoint": endpoint,
                        "proxy_url": endpoint,
                        "server_hint": server_hint,
                        "capabilities": ["http", "http_session"],
                        "max_concurrency": 4,
                        "rate_limit_rps": 10,
                    }
                    nodes.append(rec)
                    imported.append(rec)
            return imported

        res_nodes = self.store.mutate(_mut)
        self.singbox.save_private(private)
        sb_status = self.singbox.reload(self.list_nodes())
        return {"imported": res_nodes, "singbox": sb_status}

    def create_chain_node(
        self,
        *,
        relay_node_id: str,
        exit_node_id: str,
        name: str = "",
        enabled: bool = True,
        start_port: int = 20801,
    ) -> dict[str, Any]:
        """Create a sing-box chained proxy node (relay -> exit via detour)."""
        if relay_node_id == exit_node_id:
            raise ValueError("前置节点与落地节点不能相同。")

        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            nodes = st["nodes"]
            relay = next((n for n in nodes if n["node_id"] == relay_node_id), None)
            exit_n = next((n for n in nodes if n["node_id"] == exit_node_id), None)
            if not relay or not exit_n:
                raise KeyError("所选前置节点或落地节点不存在。")
            if relay.get("mode") != "singbox" or exit_n.get("mode") != "singbox":
                raise ValueError("链式代理仅支持组合已通过 URL 导入的 sing-box 节点。")
            nid = f"chain_{relay_node_id}_{exit_node_id}"[:48]
            if any(n["node_id"] == nid for n in nodes):
                raise ValueError(f"链式节点 {nid} 已存在。")
            port = next_free_port(nodes, start_port=start_port)
            endpoint = f"http://127.0.0.1:{port}"
            rec = {
                "node_id": nid,
                "name": name.strip() or f"{relay['name']} → {exit_n['name']}",
                "mode": "chain",
                "role": "chain",
                "enabled": enabled,
                "endpoint": endpoint,
                "proxy_url": endpoint,
                "relay_node_id": relay_node_id,
                "exit_node_id": exit_node_id,
                "capabilities": ["http", "http_session"],
                "max_concurrency": 4,
                "rate_limit_rps": 10,
            }
            nodes.append(rec)
            return rec

        chain_rec = self.store.mutate(_mut)
        sb_status = self.singbox.reload(self.list_nodes())
        return {"node": chain_rec, "singbox": sb_status}

    def add_schedule(self, source_id: str, cron: str, name: str = "") -> dict[str, Any]:
        # Validate 5-field cron & compute next fire time in UTC+8 (A6)
        nxt = next_cron(cron.strip(), datetime.now(BEIJING))
        sched = {
            "schedule_id": f"sch_{uuid.uuid4().hex[:8]}",
            "source_id": source_id,
            "name": name or f"定时采集 · {source_id}",
            "cron": cron.strip(),
            "enabled": True,
            "next_run_at": nxt.isoformat(),
            "last_run_at": None,
            "last_exit_code": None,
            "created_at": utc_now_iso(),
        }
        self.store.mutate(lambda st: st["schedules"].append(sched))
        return sched

    def toggle_schedule(self, schedule_id: str, enabled: bool) -> dict[str, Any]:
        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            for s in st.get("schedules", []):
                if s["schedule_id"] == schedule_id:
                    s["enabled"] = bool(enabled)
                    if s["enabled"]:
                        s["next_run_at"] = next_cron(s["cron"], datetime.now(BEIJING)).isoformat()
                    return s
            raise KeyError(f"Schedule not found: {schedule_id}")

        return self.store.mutate(_mut)

    def delete_schedule(self, schedule_id: str) -> dict[str, Any]:
        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            scheds = st.get("schedules", [])
            if not any(s["schedule_id"] == schedule_id for s in scheds):
                raise KeyError(f"Schedule not found: {schedule_id}")
            st["schedules"] = [s for s in scheds if s["schedule_id"] != schedule_id]
            return {"deleted": schedule_id}

        return self.store.mutate(_mut)

    def _trigger_schedule(self, sched: dict[str, Any]) -> None:
        sched_id = sched["schedule_id"]
        pre_nxt = next_cron(sched["cron"], datetime.now(BEIJING))

        def _advance(st: dict[str, Any]) -> None:
            for s in st["schedules"]:
                if s["schedule_id"] == sched_id:
                    s["next_run_at"] = pre_nxt.isoformat()
                    break

        self.store.mutate(_advance)

        exit_code: int | None = None
        err_msg: str | None = None
        try:
            res = self.run_source(sched["source_id"], mode="run")
            exit_code = res.get("exit_code")
        except Exception as exc:
            exit_code = 3
            err_msg = str(exc).strip().splitlines()[0] if str(exc) else exc.__class__.__name__
            logger.warning(
                "Scheduled run failed for schedule_id=%s source_id=%s: %s",
                sched_id,
                sched.get("source_id"),
                err_msg,
                exc_info=True,
            )
        finally:
            post_nxt = next_cron(sched["cron"], datetime.now(BEIJING))
            final_nxt = post_nxt if post_nxt >= pre_nxt else pre_nxt

            def _upd(st: dict[str, Any]) -> None:
                for s in st["schedules"]:
                    if s["schedule_id"] == sched_id:
                        s["last_run_at"] = utc_now_iso()
                        s["last_exit_code"] = exit_code
                        s["last_error"] = err_msg
                        s["next_run_at"] = final_nxt.isoformat()
                        break

            self.store.mutate(_upd)

    def get_llm_status(self) -> dict[str, Any]:
        extras = self.custom_agents.list_agents()
        cfg = load_llm_config(self.llm_config_path, extra_roles=extras)
        val = validate_llm_config(cfg, custom_agents=extras)
        val["config_file"] = str(self.llm_config_path.relative_to(self.root).as_posix())
        return val

    def update_llm_config(self, updates: dict[str, dict[str, Any]]) -> dict[str, Any]:
        extras = self.custom_agents.list_agents()
        val = save_llm_config(self.llm_config_path, updates, extra_roles=extras)
        val["config_file"] = str(self.llm_config_path.relative_to(self.root).as_posix())
        return val
