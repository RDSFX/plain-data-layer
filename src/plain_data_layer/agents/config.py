"""7-role LLM channel configuration loader, validator, and API-key masker."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

CORE_AGENT_ROLES = ("controller", "probe", "build", "schedule", "execute", "clean", "inspect")
OPTIONAL_AGENT_ROLES = ("js_reverse",)
AGENT_ROLES = CORE_AGENT_ROLES + OPTIONAL_AGENT_ROLES
SPECIALIST_ROLES = ("probe", "js_reverse", "build", "schedule", "execute", "clean", "inspect")
VALID_REASONING_EFFORTS = {"minimal", "low", "medium", "high", "xhigh"}

ROLE_LABELS = {
    "controller": "主控 Agent",
    "probe": "站点探测 Agent",
    "js_reverse": "JS 逆向 Agent（可选）",
    "build": "采集开发 Agent",
    "schedule": "串并决策 Agent",
    "execute": "采集实施 Agent",
    "clean": "清洗处理 Agent",
    "inspect": "数据体检 Agent",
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


def load_llm_config(config_path: str | Path) -> dict[str, Any]:
    p = Path(config_path)
    if not p.exists():
        return {"agents": {r: {"name": ROLE_LABELS[r], "base_url": "", "api_key": "", "model": ""} for r in AGENT_ROLES}}
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    agents = data.get("agents") or {}
    normalized: dict[str, Any] = {}
    for role in AGENT_ROLES:
        entry = dict(agents.get(role) or {})
        entry.setdefault("name", ROLE_LABELS[role])
        entry.setdefault("base_url", "")
        entry.setdefault("api_key", "")
        entry.setdefault("model", "")
        entry.setdefault("timeout_sec", 120)
        entry.setdefault("max_steps", 24 if role != "controller" else 32)
        normalized[role] = entry
    return {"agents": normalized}


def validate_llm_config(cfg: dict[str, Any], roles: list[str] | tuple[str, ...] | None = None) -> dict[str, Any]:
    """Validate required fields per role; optional roles (e.g. js_reverse) only fail overall validity when explicitly requested."""
    agents = cfg.get("agents") or {}
    explicit = roles is not None
    check_roles = roles or AGENT_ROLES
    errors: list[dict[str, str]] = []
    role_status: dict[str, dict[str, Any]] = {}

    for role in check_roles:
        entry = agents.get(role) or {}
        is_optional = (not explicit) and (role in OPTIONAL_AGENT_ROLES)
        role_errors: list[dict[str, str]] = []

        base_url = str(entry.get("base_url") or "").strip()
        if not base_url:
            role_errors.append({"role": role, "field": "base_url", "message": f"{role}.base_url is required"})
        elif not _is_valid_http_url(base_url):
            role_errors.append({"role": role, "field": "base_url", "message": f"{role}.base_url must be a valid http(s) URL"})

        api_key = _resolve_api_key(entry)
        if not api_key:
            role_errors.append({"role": role, "field": "api_key", "message": f"{role}.api_key is required (direct value or api_key_env)"})

        model = str(entry.get("model") or "").strip()
        if not model:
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

        if not is_optional:
            errors.extend(role_errors)
        role_status[role] = {
            "role": role,
            "name": entry.get("name", ROLE_LABELS.get(role, role)),
            "optional": role in OPTIONAL_AGENT_ROLES,
            "configured": len(role_errors) == 0,
            "base_url": base_url,
            "model": model,
            "api_key_masked": mask_api_key(api_key),
            "api_key_env": entry.get("api_key_env", ""),
            "reasoning_effort": effort or None,
            "timeout_sec": int(entry.get("timeout_sec", 120)),
            "max_steps": int(entry.get("max_steps", 24)),
            "errors": role_errors,
        }

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "roles": role_status,
    }


def get_resolved_role_config(config_path: str | Path, role: str) -> dict[str, Any]:
    cfg = load_llm_config(config_path)
    validation = validate_llm_config(cfg, roles=[role])
    if not validation["valid"]:
        errs = "; ".join(e["message"] for e in validation["errors"])
        raise ValueError(f"Invalid LLM config for role '{role}': {errs}")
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


def save_llm_config(config_path: str | Path, updates: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Update per-role LLM config while preserving existing api_key when UI sends masked/blank placeholder."""
    p = Path(config_path)
    cur = load_llm_config(p)
    agents = cur["agents"]
    for role, patch in updates.items():
        if role not in AGENT_ROLES:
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
    return validate_llm_config({"agents": agents})
