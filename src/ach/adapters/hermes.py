from __future__ import annotations

import os
from pathlib import Path

from .codex import LocalSkillAgentAdapter, _absolute_path


class HermesAgentAdapter(LocalSkillAgentAdapter):
    """Map ACH Skills to Hermes' active ``~/.hermes/skills`` directory.

    Hermes supports ``HERMES_HOME`` as an environment override. An explicit
    ``skills_root`` is preferred for isolated tests and deployment manifests;
    it never changes the default target used by an unconfigured adapter.
    """

    agent_id = "hermes"
    display_name = "Hermes"
    agent_dir_name = ".hermes"

    def __init__(self, home: Path | None = None, skills_root: Path | None = None) -> None:
        self._hermes_home_override = None
        if home is None:
            configured_home = os.environ.get("HERMES_HOME", "").strip()
            if configured_home:
                self._hermes_home_override = _absolute_path(Path(configured_home))
        super().__init__(home=home, skills_root=skills_root)

    @property
    def agent_home_dir(self) -> Path:
        return self._hermes_home_override or (self.home / self.agent_dir_name)

    @property
    def hermes_dir(self) -> Path:
        """Convenience alias for the conventional Hermes home directory."""

        return self.agent_home_dir
