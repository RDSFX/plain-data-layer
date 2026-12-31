"""7-role LLM channel configuration loader, validator, and API-key masker."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

CORE_AGENT_ROLES = ("controller", "probe", "build", "schedule", "execute", "clean", "inspect")
OPTIONAL_AGENT_ROLES = ("js_reverse", "repair", "template_curator")
AGENT_ROLES = CORE_AGENT_ROLES + OPTIONAL_AGENT_ROLES
SPECIALIST_ROLES = (
    "probe",
    "js_reverse",
    "build",
    "schedule",
    "execute",
    "clean",
    "inspect",
    "repair",
    "template_curator",
)
LOCAL_DETERMINISTIC_ROLES = ("schedule", "execute")
ROLE_EXECUTION_MODE = {
    role: ("local" if role in LOCAL_DETERMINISTIC_ROLES else "llm") for role in AGENT_ROLES
}
VALID_REASONING_EFFORTS = {"minimal", "low", "medium", "high", "xhigh"}

ROLE_LABELS = {
    "controller": "主控 Agent",
    "probe": "站点探测 Agent",
    "js_reverse": "JS 逆向 Agent（可选）",
    "build": "采集开发 Agent",
    "schedule": "分页决策 Agent",
    "execute": "采集实施 Agent",
    "clean": "清洗处理 Agent",
    "inspect": "数据体检 Agent",
    "repair": "质检修复 Agent（可选）",
    "template_curator": "模板沉淀 Agent（可选）",
}


def mask_api_key(key: str) -> str:
    s = (key or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}...{s[-4:]}"


def _resolve_api_key(entry: dict[str, Any]) -> str:
    raw = str(entry.get("api_key") or "").strip()
    if raw:
        return raw
    env_name = str(entry.get("api_key_env") or "").strip()
    if env_name:
        return str(os.environ.get(env_name, "")).strip()
    return ""


def _is_valid_http_url(url: str) -> bool:
    u = url.strip()
    if not u:
        return False
    parsed = urlparse(u)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def load_llm_config(config_path: str | Path, *, extra_roles: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    p = Path(config_path)
    raw_agents: dict[str, Any] = {}
    if p.exists():
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        raw_agents = data.get("agents") or {}

    all_role_ids: list[str] = list(AGENT_ROLES)
    extra_map: dict[str, dict[str, Any]] = {}
    for ex in extra_roles or []:
        rid = str(ex.get("role_id") or "").strip()
        if rid and rid not in all_role_ids:
            all_role_ids.append(rid)
            extra_map[rid] = ex

    normalized: dict[str, Any] = {}
    for role in all_role_ids:
        entry = dict(raw_agents.get(role) or {})
        ex = extra_map.get(role)
        default_name = ex.get("name", role) if ex else ROLE_LABELS[role]
        entry.setdefault("name", default_name)
        entry.setdefault("base_url", "")
        entry.setdefault("api_key", "")
        entry.setdefault("model", "")
        entry.setdefault("timeout_sec", 120)
        entry.setdefault("max_steps", 24 if role != "controller" else 32)
        normalized[role] = entry
    return {"agents": normalized}


def validate_llm_config(
    cfg: dict[str, Any],
    roles: list[str] | tuple[str, ...] | None = None,
    *,
    custom_agents: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate required fields per role; optional/local/custom-inherited roles never break global validity."""
    agents = cfg.get("agents") or {}
    explicit = roles is not None
    custom_map = {str(a["role_id"]): a for a in (custom_agents or []) if a.get("role_id")}
    if roles is not None:
        check_roles: list[str] = list(roles)
    else:
        check_roles = list(AGENT_ROLES) + [rid for rid in custom_map if rid not in AGENT_ROLES]

    errors: list[dict[str, str]] = []
    role_status: dict[str, dict[str, Any]] = {}

    for role in check_roles:
        entry = agents.get(role) or {}
        custom_meta = custom_map.get(role)
        is_custom = custom_meta is not None
        is_optional = (not explicit) and (role in OPTIONAL_AGENT_ROLES or is_custom)
        exec_mode = (
            str(custom_meta.get("execution_mode") or "llm")
            if is_custom
            else ROLE_EXECUTION_MODE.get(role, "llm")
        )
        is_local = (not explicit) and (role in LOCAL_DETERMINISTIC_ROLES or (is_custom and exec_mode == "local"))
        inherit_from = str(custom_meta.get("inherit_llm_from") or "controller").strip() if is_custom else ""
        role_errors: list[dict[str, str]] = []

        base_url = str(entry.get("base_url") or "").strip()
        api_key = _resolve_api_key(entry)
        model = str(entry.get("model") or "").strip()

        inherited_from = ""
        if is_custom and exec_mode != "local" and not base_url and not api_key and not model and inherit_from:
            parent = agents.get(inherit_from) or {}
            if str(parent.get("base_url") or "").strip() and _resolve_api_key(parent) and str(parent.get("model") or "").strip():
                inherited_from = inherit_from

        if not inherited_from:
            if not base_url:
                if not is_local:
                    role_errors.append({"role": role, "field": "base_url", "message": f"{role}.base_url is required"})
            elif not _is_valid_http_url(base_url):
                role_errors.append({"role": role, "field": "base_url", "message": f"{role}.base_url must be a valid http(s) URL"})

            if not api_key and not is_local:
                role_errors.append({"role": role, "field": "api_key", "message": f"{role}.api_key is required (direct value or api_key_env)"})

            if not model and not is_local:
                role_errors.append({"role": role, "field": "model", "message": f"{role}.model is required"})

        effort = str(entry.get("reasoning_effort") or "").strip()
        if effort and effort.lower() not in VALID_REASONING_EFFORTS:
            role_errors.append(
                {
                    "role": role,
                    "field": "reasoning_effort",
                    "message": f"{role}.reasoning_effort '{effort}' is invalid (allowed: {sorted(VALID_REASONING_EFFORTS)})",
                }
            )

        if not is_optional and not is_local:
            errors.extend(role_errors)

        status_obj: dict[str, Any] = {
            "role": role,
            "name": (
                custom_meta.get("name", role)
                if is_custom
                else (ROLE_LABELS.get(role, entry.get("name", role)) if role == "schedule" else entry.get("name", ROLE_LABELS.get(role, role)))
            ),
            "optional": role in OPTIONAL_AGENT_ROLES or is_custom,
            "custom": is_custom,
            "execution_mode": exec_mode,
            "llm_required": exec_mode != "local",
            "configured": True if ((is_local or inherited_from) and len(role_errors) == 0) else (len(role_errors) == 0),
            "base_url": base_url,
            "model": model,
            "api_key_masked": mask_api_key(api_key),
            "api_key_env": entry.get("api_key_env", ""),
            "reasoning_effort": effort or None,
            "timeout_sec": int(entry.get("timeout_sec", 120)),
            "max_steps": int(entry.get("max_steps", 24)),
            "errors": role_errors,
        }
        if is_custom:
            status_obj.update(
                {
                    "inherit_llm_from": inherit_from,
                    "inherited_from": inherited_from or None,
                    "tool_profile": custom_meta.get("tool_profile", "readonly_data"),
                    "hook_stage": custom_meta.get("hook_stage", "manual"),
                    "short_label": custom_meta.get("short_label", ""),
                    "enabled": bool(custom_meta.get("enabled", True)),
                }
            )
        role_status[role] = status_obj

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "roles": role_status,
    }


def get_resolved_role_config(
    config_path: str | Path,
    role: str,
    *,
    fallback_role: str | None = None,
) -> dict[str, Any]:
    cfg = load_llm_config(config_path)
    # Try direct role first; if custom role has no overrides, allow fallback_role
    if role in cfg["agents"]:
        validation = validate_llm_config(cfg, roles=[role])
        if validation["valid"]:
            entry = cfg["agents"][role]
            out = {
                "role": role,
                "base_url": str(entry["base_url"]).strip().rstrip("/"),
                "api_key": _resolve_api_key(entry),
                "model": str(entry["model"]).strip(),
                "timeout_sec": int(entry.get("timeout_sec", 120)),
                "max_steps": int(entry.get("max_steps", 24)),
            }
            effort = str(entry.get("reasoning_effort") or "").strip()
            if effort:
                out["reasoning_effort"] = effort.lower()
            return out
    if fallback_role and fallback_role in cfg["agents"]:
        fb_val = validate_llm_config(cfg, roles=[fallback_role])
        if fb_val["valid"]:
            entry = cfg["agents"][fallback_role]
            out = {
                "role": role,
                "inherited_from": fallback_role,
                "base_url": str(entry["base_url"]).strip().rstrip("/"),
                "api_key": _resolve_api_key(entry),
                "model": str(entry["model"]).strip(),
                "timeout_sec": int(entry.get("timeout_sec", 120)),
                "max_steps": int(entry.get("max_steps", 24)),
            }
            effort = str(entry.get("reasoning_effort") or "").strip()
            if effort:
                out["reasoning_effort"] = effort.lower()
            return out
    validation = validate_llm_config(cfg, roles=[role])
    errs = "; ".join(e["message"] for e in validation["errors"])
    raise ValueError(f"Invalid LLM config for role '{role}': {errs}")


def save_llm_config(
    config_path: str | Path,
    updates: dict[str, dict[str, Any]],
    *,
    extra_roles: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Update per-role LLM config while preserving existing api_key when UI sends masked/blank placeholder."""
    p = Path(config_path)
    cur = load_llm_config(p, extra_roles=extra_roles)
    agents = cur["agents"]
    allowed_roles = set(AGENT_ROLES) | {str(a["role_id"]) for a in (extra_roles or []) if a.get("role_id")}
    for role, patch in updates.items():
        if role not in allowed_roles:
            continue
        entry = dict(agents.get(role) or {})
        for k in ("base_url", "model", "reasoning_effort", "api_key_env", "timeout_sec", "max_steps", "name"):
            if k in patch:
                entry[k] = patch[k]
        if "api_key" in patch:
            new_key = str(patch["api_key"] or "")
            # Allow explicit clearing via empty string when clear_api_key=True; ignore masked placeholder
            if patch.get("clear_api_key"):
                entry["api_key"] = ""
            elif new_key and "..." not in new_key and set(new_key) != {"*"}:
                entry["api_key"] = new_key.strip()
        agents[role] = entry

    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump({"agents": agents}, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return validate_llm_config({"agents": agents}, custom_agents=extra_roles)
