"""Interactive session config: the single owner of ``SessionConfigDAO`` assembly for interactive runs.

The TUI and headless runs build their config through ``InteractiveSessionConfig.build``, so a
resumed session keeps the same model, workspace and plugins whichever entry point reopens it
(113.a.2.4 §3.2). Moved out of ``TyperDispatch``; the logic is unchanged.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from config.cfg import cfg
from config.logger import log_info, log_warning
from config.model_pool_config import parse_model_pool_config
from src.agents.model_catalog.service import ModelCatalogService
from src.agents.slo_agent.history.dao import SessionHistoryMetadataDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.preferences.dao import UserPreferencesDAO, UserPreferencesStoreCorruptError
from src.agents.slo_agent.preferences.service import UserPreferencesStore
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.auth.provider_for_model import OPENROUTER_PREFIX

if TYPE_CHECKING:
    from src.agents.providers.model_pool import ModelPoolDAO

__all__ = ["InteractiveSessionConfig"]


class InteractiveSessionConfig:
    """Assemble the ``SessionConfigDAO`` for an interactive session.

    WHAT: applies one resolution order for model, reasoning, pool and plugins, reading preferences,
    the model catalog and the resumed session's saved route.
    WHO: ``TyperDispatch.tui`` and ``TyperDispatch.run_headless`` call ``build``; the session host
    (113.a.2.4) uses the same owner so both processes resolve identically.
    WHEN: before a session is constructed, on every interactive boot.
    """

    @classmethod
    def build(
        cls,
        *,
        workdir: Path,
        workspace_file: Optional[Path] = None,
        resume_session_id: Optional[str] = None,
        resumed_model_name: Optional[str] = None,
        plugin_paths: Optional[list[Path]] = None,
        model: Optional[str] = None,
    ) -> SessionConfigDAO:
        """Assemble session config from preferences, then env, then cfg defaults.

        An explicit model bypasses configured pool parsing and default fallback.
        Otherwise configured pools precede saved and cfg model defaults.

        Resolution order for reasoning level:
            1. ``UserPreferencesStore`` saved value.
            2. Model default (resolved later in ``SloAgentSession``).

        A corrupt preferences file is treated as absent so a stale or
        hand-edited file never prevents the TUI from booting.

        The caller decides whether a saved route applies: it reads the route with
        ``resolve_resumed_model_name`` and passes the result here.

        Args:
            workdir (Path): Resolved absolute workdir.
            resume_session_id (Optional[str]): Optional explicit session
                id to reopen; becomes ``SessionConfigDAO.session_id``.
            workspace_file (Optional[Path]): Optional resolved workspace file.
            resumed_model_name (Optional[str]): Persisted route read at the
                caller's async boundary. ``None`` denotes no resumed metadata.
            plugin_paths (Optional[list[Path]]): Plugin roots threaded into the config.
            model (Optional[str]): Explicit route, resolved before configured pools.

        Returns:
            SessionConfigDAO: A validated session-config DAO.
        """
        prefs: UserPreferencesDAO = cls._load_preferences()
        if model is not None:
            return cls._apply_model_override(
                config=SessionConfigDAO(
                    workdir=workdir,
                    workspace_file=workspace_file,
                    reasoning_level=prefs.default_reasoning_level,
                    session_id=resume_session_id,
                    plugin_paths=list(plugin_paths or []),
                ),
                model=model,
            )

        model_pool_dao: Optional[ModelPoolDAO] = parse_model_pool_config(
            preference_value=prefs.default_model_pool
        )
        default_model_name: str = prefs.default_model_name or cfg("DEFAULT_MODEL_NAME") or "gpt-5.4"
        resolved_model_name: str
        fallback_notice: Optional[str]
        resolved_model_name, fallback_notice = cls._resolve_model_name(
            resumed_model_name=resumed_model_name, default_model_name=default_model_name
        )
        return SessionConfigDAO(
            workdir=workdir,
            workspace_file=workspace_file,
            model_name=resolved_model_name,
            model_pool_dao=model_pool_dao,
            reasoning_level=prefs.default_reasoning_level,
            session_id=resume_session_id,
            fallback_notice=fallback_notice,
            plugin_paths=list(plugin_paths or []),
        )

    @staticmethod
    def _load_preferences() -> UserPreferencesDAO:
        """Load the saved preferences, treating a corrupt file as absent.

        Returns:
            UserPreferencesDAO: The saved preferences, or the defaults when the file is corrupt.
        """
        try:
            return UserPreferencesStore.load()
        except UserPreferencesStoreCorruptError:
            log_info(msg="preferences_file_corrupt_falling_back_to_defaults")
            return UserPreferencesDAO()

    @classmethod
    def _resolve_model_name(
        cls, *, resumed_model_name: Optional[str], default_model_name: str
    ) -> tuple[str, Optional[str]]:
        """Choose the session's model: a usable resumed route, otherwise the default.

        A resumed route this version cannot use is logged and explained in the notice.

        Args:
            resumed_model_name (Optional[str]): Saved route of the resumed session, or ``None``.
            default_model_name (str): Preferred or configured default model.

        Returns:
            tuple[str, Optional[str]]: The model name and the startup notice explaining any fallback.
        """
        from config.ai_model_config import resolve_model_name_with_fallback

        resumable_model_name: Optional[str] = cls._resumable_model_name(resumed_model_name=resumed_model_name)
        if resumable_model_name is not None:
            return resumable_model_name, None
        resolved_model_name: str
        default_notice: Optional[str]
        resolved_model_name, default_notice = resolve_model_name_with_fallback(model_name=default_model_name)
        if resumed_model_name is None:
            return resolved_model_name, default_notice
        log_warning(msg="session_resume_model_unavailable", resumed_model=resumed_model_name)
        return resolved_model_name, cls._resume_fallback_notice(
            resumed_model_name=resumed_model_name, default_notice=default_notice
        )

    @classmethod
    def _resumable_model_name(cls, *, resumed_model_name: Optional[str]) -> Optional[str]:
        """Keep a saved route that this version can build or prepare.

        The CLI config builder calls this before TUI or headless construction.
        OpenRouter routes keep their existing deferred preparation path; direct
        models need a catalog entry, not merely a compatible provider prefix.

        Args:
            resumed_model_name (Optional[str]): Saved model, or None without metadata.

        Returns:
            Optional[str]: Saved route to keep, or None to use the default.
        """
        if resumed_model_name is None or resumed_model_name.startswith((OPENROUTER_PREFIX, "claude-bridge:")):
            return resumed_model_name
        if cls._is_catalog_model(model_name=resumed_model_name):
            return resumed_model_name
        return None

    @staticmethod
    def _is_catalog_model(*, model_name: str) -> bool:
        """Check the published catalog during direct-model resume selection.

        Args:
            model_name (str): Saved name or alias checked by _resumable_model_name.

        Returns:
            bool: True when the catalog resolves the saved name.
        """
        try:
            ModelCatalogService.entry_for_model(model_name=model_name)
        except ValueError:
            return False
        return True

    @staticmethod
    def _resume_fallback_notice(*, resumed_model_name: str, default_notice: Optional[str]) -> str:
        """Compose the resume explanation without logging or changing state.

        The CLI config builder calls this after logging the fallback warning.
        Keep any default-model explanation on the same line for the startup block.

        Args:
            resumed_model_name (str): Saved model this version cannot use.
            default_notice (Optional[str]): Existing default fallback explanation.

        Returns:
            str: Startup notice; the following tip names the active pool or model.
        """
        notice: str = (
            f"Model '{resumed_model_name}' from the resumed session is not available in this "
            "version; using the default model instead."
        )
        if default_notice is None:
            return notice
        return f"{notice} {default_notice}"

    @classmethod
    def resolve_resumed_model_name(cls, *, session_id: Optional[str]) -> Optional[str]:
        """Resolve resumed metadata for a caller with no running event loop (the TUI boot path).

        Delegates to ``read_resumed_model_name`` through ``asyncio.run``. Async callers must
        await ``read_resumed_model_name`` instead: ``asyncio.run`` fails inside a running loop.

        Args:
            session_id (Optional[str]): Canonical resumed session identity, or ``None`` for no resume.

        Returns:
            Optional[str]: Persisted exact route, or ``None`` without a resume.
        """
        return asyncio.run(cls.read_resumed_model_name(session_id=session_id))

    @classmethod
    async def read_resumed_model_name(cls, *, session_id: Optional[str]) -> Optional[str]:
        """Resolve resumed metadata at an async boundary (the session host's build path).

        Callers pass ``None`` unless the user asked to resume. A canonical id that is not a
        resume request (a fresh or ``--session-id`` identity) must not be passed, because it would
        pull that session's saved route into model selection.

        Args:
            session_id (Optional[str]): Canonical resumed session identity, or ``None`` for no resume.

        Returns:
            Optional[str]: Persisted exact route, or ``None`` without a resume.
        """
        if session_id is None:
            return None
        return await cls._read_resumed_model(session_id=session_id)

    @classmethod
    async def _read_resumed_model(cls, *, session_id: str) -> Optional[str]:
        """Read the shared tree/flat metadata contract without creating history.

        Args:
            session_id (str): Materialized session identity, possibly new.

        Returns:
            Optional[str]: Persisted exact route, or None for a new identity.
        """
        store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore()
        if not await store.session_exists(session_id=session_id):
            return None
        metadata: SessionHistoryMetadataDAO = await store.read_metadata(session_id=session_id)
        return metadata.model_name

    @classmethod
    def _apply_model_override(
        cls,
        *,
        config: SessionConfigDAO,
        model: Optional[str],
    ) -> SessionConfigDAO:
        """Return a copy of *config* with the model name overridden if supplied.

        Args:
            config (SessionConfigDAO): Existing config to copy.
            model (Optional[str]): Model name override; ``None`` returns *config*
                unchanged.

        Returns:
            SessionConfigDAO: Updated config, or the original when *model* is ``None``.
        """
        if model is None:
            return config
        return config.model_copy(
            update={"model_name": model, "model_pool_dao": None, "fallback_notice": None}
        )
