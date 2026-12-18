"""Config for the pinned sidebar session: a normal config derived from its parent."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from src.agents.slo_agent.history.dao import SidebarSessionDAO
from src.agents.slo_agent.sessions.dao import SessionConfigDAO, SidebarModelDAO

if TYPE_CHECKING:
    from src.agents.slo_agent.sessions.service import SloAgentSession


class SidebarModelDriftError(RuntimeError):
    """The built sidebar's route or effective reasoning differs from the pinned values; no fallback."""


class SidebarSessionConfig:
    """Builds the config of a sidebar session from its parent and its pinned model."""

    @staticmethod
    def build(
        *,
        parent: "SloAgentSession",
        sidebar_session_id: str,
        sidebar: SidebarSessionDAO,
        sidebar_model: SidebarModelDAO,
        history_root: Path,
    ) -> SessionConfigDAO:
        """Return the config for a pinned child of ``parent`` that runs like a normal session.

        The system prompt and extra tools stay unset: the orchestrator bootstrap fills them exactly
        as for the main session. The parent's own ``extra_tools`` are never copied; they are bound
        to the parent's identity.

        Args:
            parent (SloAgentSession): Primary session the sidebar belongs to.
            sidebar_session_id (str): Canonical UUID of the sidebar session.
            sidebar (SidebarSessionDAO): Sidebar facts persisted with the session metadata.
            sidebar_model (SidebarModelDAO): Route and effective reasoning pinned at open.
            history_root (Path): Root the sidebar history is written under.

        Returns:
            SessionConfigDAO: Config with no fallback pool, the parent's workspace and plugin paths.
        """
        return SessionConfigDAO(
            workdir=parent.workdir,
            model_name=sidebar_model.settings.model_name,
            model_pool_dao=None,
            reasoning_level=sidebar_model.settings.reasoning_level,
            workspace_file=parent.configured_workspace_file,
            session_id=sidebar_session_id,
            history_root=history_root,
            enable_history=True,
            plugin_paths=parent.configured_plugin_paths,
            session_role="sub_agent",
            parent_session_id=parent.session_id,
            sidebar=sidebar,
        )
