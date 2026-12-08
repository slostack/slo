"""``CompactionChecker`` — stateless compaction-trigger decision (sub-spec 01.a.6).

Answers one question: given the current event log and the active model,
is it time to compact? The check is a pure local computation — no LLM
call, no I/O. All cost comes from summing a list.

Per-model context windows resolve through ``ModelCatalogService`` first,
including canonical names, aliases, and discovered models. The legacy
``MODEL_DEFAULTS`` mapping remains only as a compatibility fallback, so the
compaction trigger stays aligned with the rest of the harness.
"""

from __future__ import annotations

from typing import Optional

from src.agents.model_catalog.dao import ModelCatalogEntryDAO, ModelCatalogSnapshotDAO
from config.ai_model_config import defaults_for_model
from src.agents.model_catalog.service import ModelCatalogService
from src.agents.slo_agent.compaction.constants import DEFAULT_CONTEXT_WINDOW
from src.agents.slo_agent.history.dao import SessionHistoryEventDAO

__all__ = ["CompactionChecker"]

_KIMI_K3_MODEL_NAME: str = "kimi-k3"
"""Canonical catalog name that receives the narrower 45% trigger (spec 117.a.1)."""

_DEFAULT_TRIGGER_FRACTION: float = 0.70
"""Automatic compaction triggers at 70% of the resolved context window."""

_KIMI_K3_TRIGGER_FRACTION: float = 0.45
"""K3 triggers at 45% of its operator-supplied 1,048,576-token window."""


def _resolve_trigger_fraction(
    *, model_name: str, snapshot: Optional[ModelCatalogSnapshotDAO] = None
) -> float:
    """Return the auto-compaction trigger fraction for the canonical model.

    Resolves ``model_name`` (name or alias) to a catalog entry in the supplied
    snapshot and returns 45% only when that entry is exactly ``kimi-k3`` —
    never a ``kimi-`` prefix rule, which would also narrow the K2 models.
    A name the snapshot does not know keeps the default 70% fraction, even
    when the literal name is ``kimi-k3``.

    Args:
        model_name (str): Routed model name, alias, or unknown identifier.
        snapshot (Optional[ModelCatalogSnapshotDAO]): Pinned catalog view;
            the fraction follows this snapshot, not the live catalog.

    Returns:
        float: Trigger fraction in the inclusive range (0, 1].
    """
    try:
        entry: ModelCatalogEntryDAO = ModelCatalogService.entry_for_model(
            model_name=model_name, snapshot=snapshot
        )
    except ValueError:
        return _DEFAULT_TRIGGER_FRACTION
    if entry.model_name == _KIMI_K3_MODEL_NAME:
        return _KIMI_K3_TRIGGER_FRACTION
    return _DEFAULT_TRIGGER_FRACTION


def _get_context_window(*, model_name: str, snapshot: Optional[ModelCatalogSnapshotDAO] = None) -> int:
    """Return the input context-window token limit for ``model_name``.

    Resolved from ``ModelCatalogService`` first, including aliases and
    discovered models, then from legacy ``MODEL_DEFAULTS`` for compatibility.
    This keeps the compaction trigger aligned with the routed model catalog.

    Args:
        model_name (str): Model identifier as used by the session
            configuration (e.g. ``"gpt-5.4"``, ``"claude-sonnet-4-6"``).

    Returns:
        int: Context-window size in tokens. Falls back to
            ``DEFAULT_CONTEXT_WINDOW`` when the model is unlisted
            or carries no explicit ``context_window``.
    """
    try:
        return defaults_for_model(model_name=model_name, snapshot=snapshot)["context_window"]
    except ValueError:
        return DEFAULT_CONTEXT_WINDOW


class CompactionChecker:
    """Stateless service that decides whether compaction should run.

    All logic is encapsulated in the ``should_compact`` classmethod.
    The class carries no instance state and is never instantiated.
    """

    @classmethod
    async def should_compact(
        cls,
        *,
        events: list[SessionHistoryEventDAO],
        model_name: str,
        context_window: Optional[int] = None,
        snapshot: Optional[ModelCatalogSnapshotDAO] = None,
    ) -> bool:
        """Return ``True`` when the event log has crossed the compaction threshold.

        Sums ``event.payload.token_usage`` across all events (treating
        ``None`` as ``0``), resolves the effective context window for
        ``model_name``, and compares the total against
        ``context_window - RESERVED_TOKEN_LIMIT``.

        Args:
            events (list[SessionHistoryEventDAO]): Full event log for the
                session, as returned by the history store.
            model_name (str): Active model identifier. Used to look up the
                context-window size when ``context_window`` is not supplied.
            context_window (Optional[int]): Override catalog resolution. Pass
                an explicit value in tests or when the caller already knows
                the window size. Defaults to ``None`` (resolve the catalog).
                The override replaces capacity only; the trigger fraction
                still follows the canonical model from ``snapshot``.

        Returns:
            bool: ``True`` when total token usage exceeds the threshold
                and the compaction pipeline should be invoked.
        """
        total_tokens: int = sum(event.payload.token_usage or 0 for event in events)

        effective_window: int = (
            context_window
            if context_window is not None
            else _get_context_window(model_name=model_name, snapshot=snapshot)
        )

        fraction: float = _resolve_trigger_fraction(model_name=model_name, snapshot=snapshot)
        threshold: int = int(effective_window * fraction)

        return total_tokens >= threshold
