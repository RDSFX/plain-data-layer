"""Platform service: source versions, dual-entry verify, switch/rollback, run, provenance, manual revision."""

from __future__ import annotations

import subprocess  # noqa: F401 - re-exported for mock.patch compatibility
from pathlib import Path

from ..agents.custom_agents import CustomAgentRegistry
from ..agents.orchestrations import OrchestrationRegistry
from ..agents.prompts import PromptManager
from ..agents.templates import TemplateLibrary
from ..agents.workbench import Workbench
from ..runner.engine import replay, run  # noqa: F401 - re-exported for mock.patch compatibility
from ..runner.packager import export_package_zip, verify_package_manifest  # noqa: F401
from .cron import CronScheduler
from .pg_store import save_db_config  # noqa: F401 - kept for backward import compatibility
from .service_execution import _PlatformExecutionMixin, _strip_volatile_clean_fields
from .service_ops import _PlatformOpsMixin
from .service_queries import _PlatformQueryMixin
from .singbox import SingBoxManager
from .store import PlatformStore

__all__ = ["PlatformService", "_strip_volatile_clean_fields"]


class PlatformService(_PlatformExecutionMixin, _PlatformQueryMixin, _PlatformOpsMixin):
    """Core platform operations adhering strictly to B-stage boundaries (A01-A20)."""

    def __init__(
        self,
        project_root: str | Path,
        data_dir: str | Path | None = None,
        *,
        pg_dsn: str | None = None,
        enable_pg: bool | None = None,
    ) -> None:
        self.root = Path(project_root).resolve()
        self.data_dir = Path(data_dir).resolve() if data_dir else (self.root / "data")
        self.store = PlatformStore(self.root, self.data_dir, pg_dsn=pg_dsn, enable_pg=enable_pg)
        self.workbench = Workbench(self.root, self.data_dir)
        self.prompts = PromptManager(self.root)
        self.custom_agents = CustomAgentRegistry(self.root)
        self.orchestrations = OrchestrationRegistry(self.root)
        self.templates = TemplateLibrary(self.root)
        self.singbox = SingBoxManager(self.data_dir)
        self.llm_config_path = self.root / "config" / "agents" / "llm.yaml"
        self.scheduler = CronScheduler(
            get_schedules=lambda: self.store.read().get("schedules", []),
            on_trigger=self._trigger_schedule,
        )
