"""Multi-agent collaboration kernel: config, prompts, sandbox, templates, target, workbench, runtime."""

from .config import AGENT_ROLES, SPECIALIST_ROLES, load_llm_config, save_llm_config, validate_llm_config
from .prompts import PromptManager
from .sandbox import Sandbox, SandboxPermissionError
from .target import normalize_target
from .templates import TemplateLibrary
from .workbench import Workbench

__all__ = [
    "AGENT_ROLES",
    "SPECIALIST_ROLES",
    "load_llm_config",
    "save_llm_config",
    "validate_llm_config",
    "PromptManager",
    "Sandbox",
    "SandboxPermissionError",
    "normalize_target",
    "TemplateLibrary",
    "Workbench",
]
