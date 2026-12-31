"""Strict path and action permission sandbox for controller and 6 specialist roles (A04, A16)."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

from .config import AGENT_ROLES, SPECIALIST_ROLES


class SandboxPermissionError(PermissionError):
    """Raised when an agent attempts unauthorized file access, prompt edits, or direct dispatch."""


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


class Sandbox:
    """Enforces Section 03 path boundaries and dispatch/prompt authority."""

    def __init__(self, project_root: str | Path) -> None:
        self.root = Path(project_root).resolve()
        self.agents_dir = self.root / "agents"
        self.packages_dir = self.root / "packages"

    def _is_custom_role(self, role: str) -> bool:
        if role in AGENT_ROLES:
            return False
        from .custom_agents import CustomAgentRegistry

        return CustomAgentRegistry(self.root).is_custom_role(role)

    def _is_known_role(self, role: str) -> bool:
        return role in AGENT_ROLES or self._is_custom_role(role)

    def _is_specialist(self, role: str) -> bool:
        return role in SPECIALIST_ROLES or self._is_custom_role(role)

    def check_dispatch(self, actor_role: str, target_role: str) -> None:
        if actor_role != "controller":
            raise SandboxPermissionError(
                f"Direct dispatch denied: role '{actor_role}' cannot dispatch '{target_role}' (controller only)."
            )
        if not self._is_specialist(target_role):
            raise SandboxPermissionError(f"Invalid dispatch target role: '{target_role}'")

    def check_prompt_write(self, actor_role: str, target_role: str) -> None:
        if actor_role != "designer":
            raise SandboxPermissionError(
                f"Prompt edit denied: role '{actor_role}' cannot modify system_prompt.md for '{target_role}'."
            )

    def check_read(
        self,
        role: str,
        target_path: str | Path,
        *,
        ticket_id: str | None = None,
        authorized_inputs: Iterable[str | Path] = (),
    ) -> Path:
        resolved = Path(target_path).resolve()
        if not self._is_known_role(role):
            raise SandboxPermissionError(f"Unknown role: {role}")
        if role == "controller":
            if not _is_within(resolved, self.root):
                raise SandboxPermissionError(f"Path outside project root: {resolved}")
            return resolved

        # Specialist read allowlist:
        role_dir = (self.agents_dir / role).resolve()
        allowed_roots = [
            role_dir / "system_prompt.md",
            role_dir / "prompt_versions",
            role_dir / "templates",
            role_dir / "knowledge",
            self.agents_dir / "_shared",
        ]
        if role == "template_curator":
            for spec_role in SPECIALIST_ROLES:
                allowed_roots.append((self.agents_dir / spec_role / "templates").resolve())
        if ticket_id:
            allowed_roots.append(role_dir / "work" / ticket_id)
        for inp in authorized_inputs:
            allowed_roots.append(Path(inp).resolve())

        for allow in allowed_roots:
            if resolved == allow or _is_within(resolved, allow):
                return resolved

        raise SandboxPermissionError(
            f"Read denied for specialist '{role}' on '{resolved}': outside role templates, ticket workdir, and authorized inputs."
        )

    def check_write(
        self,
        role: str,
        target_path: str | Path,
        *,
        ticket_id: str | None = None,
        allow_new_template_version: bool = True,
    ) -> Path:
        resolved = Path(target_path).resolve()
        if not self._is_known_role(role):
            raise SandboxPermissionError(f"Unknown role: {role}")

        # Nobody except designer may modify system_prompt.md or prompt_versions
        roles_to_protect = list(AGENT_ROLES) + ([role] if self._is_custom_role(role) else [])
        for r in roles_to_protect:
            pfile = (self.agents_dir / r / "system_prompt.md").resolve()
            pvers = (self.agents_dir / r / "prompt_versions").resolve()
            if resolved == pfile or _is_within(resolved, pvers):
                raise SandboxPermissionError(
                    f"Write denied for '{role}': system_prompt.md and prompt_versions are read-only during execution."
                )

        if role == "controller":
            if not _is_within(resolved, self.root):
                raise SandboxPermissionError(f"Path outside project root: {resolved}")
            return resolved

        # Specialist cannot touch published packages or other roles
        if _is_within(resolved, self.packages_dir):
            raise SandboxPermissionError(f"Write denied for specialist '{role}': cannot modify published packages.")

        role_dir = (self.agents_dir / role).resolve()
        if ticket_id:
            ticket_dir = (role_dir / "work" / ticket_id).resolve()
            if _is_within(resolved, ticket_dir):
                return resolved

        # Allow writing to a NEW template version under own templates/{basic|composite}/<name>/v<N>/
        # template_curator may also admit NEW template versions into any specialist role's templates/ library.
        if allow_new_template_version:
            candidate_tpl_roots = [(role_dir / "templates").resolve()]
            if role == "template_curator":
                for spec_role in SPECIALIST_ROLES:
                    troot = (self.agents_dir / spec_role / "templates").resolve()
                    if troot not in candidate_tpl_roots:
                        candidate_tpl_roots.append(troot)
            for tpl_root in candidate_tpl_roots:
                if _is_within(resolved, tpl_root):
                    rel = resolved.relative_to(tpl_root)
                    if len(rel.parts) >= 3 and rel.parts[0] in ("basic", "composite") and rel.parts[2].startswith("v"):
                        ver_dir = tpl_root / rel.parts[0] / rel.parts[1] / rel.parts[2]
                        if ver_dir.exists() and resolved.exists():
                            raise SandboxPermissionError(
                                f"Overwrite denied for specialist '{role}': existing template version '{rel.parts[1]}/{rel.parts[2]}' is immutable."
                            )
                        return resolved

        raise SandboxPermissionError(
            f"Write denied for specialist '{role}' on '{resolved}': only current ticket work/{ticket_id} or new own template version is writable."
        )
