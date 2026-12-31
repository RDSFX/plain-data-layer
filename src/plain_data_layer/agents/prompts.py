"""Designer-only prompt version governance and ticket-level version pinning (A16)."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from ..runner.utils import read_json, sha256_bytes, utc_now_iso, write_json
from .config import AGENT_ROLES
from .sandbox import SandboxPermissionError


class PromptManager:
    """Manages agents/{role}/system_prompt.md and versioned snapshots in prompt_versions/."""

    def __init__(self, project_root: str | Path) -> None:
        self.root = Path(project_root).resolve()
        self.agents_dir = self.root / "agents"

    def _role_dir(self, role: str) -> Path:
        if role not in AGENT_ROLES:
            from .custom_agents import CustomAgentRegistry

            if not CustomAgentRegistry(self.root).is_custom_role(role):
                raise ValueError(f"Unknown agent role: {role}")
        return self.agents_dir / role

    def bootstrap_from_handoff(self, handoff_agents_dir: str | Path) -> None:
        """Initialize agents/{role}/system_prompt.md and v1 snapshot from design handoff package."""
        src_root = Path(handoff_agents_dir).resolve()
        for role in AGENT_ROLES:
            rdir = self._role_dir(role)
            rdir.mkdir(parents=True, exist_ok=True)
            (rdir / "work").mkdir(parents=True, exist_ok=True)
            (rdir / "work" / ".gitkeep").write_text("", encoding="utf-8")
            prompt_file = rdir / "system_prompt.md"
            src_prompt = src_root / role / "system_prompt.md"
            if src_prompt.exists() and not prompt_file.exists():
                shutil.copy2(src_prompt, prompt_file)
            self._ensure_meta(role)

    def _ensure_meta(self, role: str) -> dict[str, Any]:
        rdir = self._role_dir(role)
        vdir = rdir / "prompt_versions"
        vdir.mkdir(parents=True, exist_ok=True)
        meta_file = vdir / "meta.json"
        prompt_file = rdir / "system_prompt.md"
        if not meta_file.exists():
            text = prompt_file.read_text(encoding="utf-8") if prompt_file.exists() else f"# {role}\n"
            v1_path = vdir / "v1.md"
            v1_path.write_text(text, encoding="utf-8")
            meta = {
                "role": role,
                "active_version": "v1",
                "versions": [
                    {
                        "version": "v1",
                        "file": "v1.md",
                        "sha256": sha256_bytes(text.encode("utf-8")),
                        "updated_by": "designer",
                        "updated_at": utc_now_iso(),
                        "note": "Initial v0.5 design handoff prompt",
                    }
                ],
            }
            write_json(meta_file, meta)
            return meta
        return read_json(meta_file)

    def get_active_prompt(self, role: str) -> dict[str, Any]:
        meta = self._ensure_meta(role)
        active = meta["active_version"]
        vfile = self._role_dir(role) / "prompt_versions" / f"{active}.md"
        content = vfile.read_text(encoding="utf-8")
        return {
            "role": role,
            "version": active,
            "content": content,
            "sha256": sha256_bytes(content.encode("utf-8")),
            "versions": meta["versions"],
        }

    def get_prompt_version(self, role: str, version: str) -> str:
        self._ensure_meta(role)
        vfile = self._role_dir(role) / "prompt_versions" / f"{version}.md"
        if not vfile.exists():
            raise FileNotFoundError(f"Prompt version {version} not found for role {role}")
        return vfile.read_text(encoding="utf-8")

    def save_and_enable_prompt(
        self,
        role: str,
        content: str,
        *,
        actor_role: str,
        note: str = "",
        enable: bool = True,
    ) -> dict[str, Any]:
        """Save a new prompt version. ONLY designer is authorized (A16)."""
        if actor_role != "designer":
            raise SandboxPermissionError(
                f"Role '{actor_role}' is not permitted to edit or enable system_prompt.md for '{role}' (designer only)."
            )
        meta = self._ensure_meta(role)
        next_num = len(meta["versions"]) + 1
        version = f"v{next_num}"
        rdir = self._role_dir(role)
        vdir = rdir / "prompt_versions"
        (vdir / f"{version}.md").write_text(content, encoding="utf-8")

        rec = {
            "version": version,
            "file": f"{version}.md",
            "sha256": sha256_bytes(content.encode("utf-8")),
            "updated_by": actor_role,
            "updated_at": utc_now_iso(),
            "note": note,
        }
        meta["versions"].append(rec)
        if enable:
            meta["active_version"] = version
            (rdir / "system_prompt.md").write_text(content, encoding="utf-8")
        write_json(vdir / "meta.json", meta)
        return {
            "role": role,
            "version": version,
            "active_version": meta["active_version"],
            "enabled": enable,
        }

    def enable_version(self, role: str, version: str, *, actor_role: str) -> dict[str, Any]:
        if actor_role != "designer":
            raise SandboxPermissionError(f"Role '{actor_role}' cannot enable prompt versions (designer only).")
        meta = self._ensure_meta(role)
        vfile = self._role_dir(role) / "prompt_versions" / f"{version}.md"
        if not vfile.exists():
            raise FileNotFoundError(f"Prompt version {version} does not exist for role {role}")
        meta["active_version"] = version
        (self._role_dir(role) / "system_prompt.md").write_text(vfile.read_text(encoding="utf-8"), encoding="utf-8")
        write_json(self._role_dir(role) / "prompt_versions" / "meta.json", meta)
        return {"role": role, "active_version": version}
