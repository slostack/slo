"""DesktopModelCatalog: the models a signed-in desktop user may switch to (113.a.2.5 §5.7)."""

from __future__ import annotations

from typing import Optional

from src.agents.reasoning_capabilities import (
    default_reasoning_level_for_model,
    supported_reasoning_levels_for_model,
)
from src.desktop.settings.dao import ModelListDAO, ModelOptionDAO
from src.tui.model_catalog import ModelSuggestionEntryDAO, ModelSuggestionProjection, model_suggestion_entries

__all__ = ["DesktopModelCatalog"]


class DesktopModelCatalog:
    """Answers which models are signed in, with their reasoning levels.

    WHAT: Projects the TUI's model rows, keeps those whose provider has credentials, and
        adds each model's levels and default level.
    WHO: DesktopSettingsSender asks whether a model is on offer; the helper serves list_models.
    WHEN: Reads credentials fresh on every call. The TUI refreshes its sign-in status only on
        lifecycle events; a helper has no such event, so a sign-in or sign-out between two
        calls must show up in the next one.
    """

    def list_models(self) -> ModelListDAO:
        """Return every signed-in model, sorted by provider and then display name.

        Returns:
            ModelListDAO: The signed-in models with their levels.
        """
        ModelSuggestionProjection.refresh_authentication()
        signed_in_rows: list[ModelSuggestionEntryDAO] = [
            row for row in model_suggestion_entries(active_model_name="") if not row.requires_auth
        ]
        options: list[ModelOptionDAO] = [_option_of(row=row) for row in signed_in_rows]
        return ModelListDAO(
            models=sorted(options, key=lambda option: (option.provider.value, option.display_name))
        )

    def find_model(self, *, model_name: str) -> Optional[ModelOptionDAO]:
        """Return the signed-in model with this name, or None when it is not on offer.

        Args:
            model_name (str): Canonical model name.

        Returns:
            Optional[ModelOptionDAO]: The model, or None for an unknown or signed-out model.
        """
        return next((option for option in self.list_models().models if option.model_name == model_name), None)


def _option_of(*, row: ModelSuggestionEntryDAO) -> ModelOptionDAO:
    """Build the desktop's option for one signed-in catalog row.

    Args:
        row (ModelSuggestionEntryDAO): A catalog row whose provider is signed in.

    Returns:
        ModelOptionDAO: The row with its reasoning levels and default level.
    """
    return ModelOptionDAO(
        model_name=row.model_name,
        display_name=row.display_name,
        provider=row.provider,
        reasoning_levels=supported_reasoning_levels_for_model(model_name=row.model_name),
        default_reasoning_level=default_reasoning_level_for_model(model_name=row.model_name),
    )
