"""Wire shapes of the saved Slo settings operations (114.b.S §4.3).

Secrets: a read never carries a secret's value (``saved_value`` and ``environment_value`` are None for a
``secret`` setting); only ``slo_settings_reveal`` returns one, on the user's explicit Show. Every field that may
hold a secret is ``repr=False``, and the request DAOs set ``hide_input_in_errors`` so a ``ValidationError``
never echoes a value into a chained traceback.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

from config.settings_catalog import SETTING_VALUE_MAX_CHARS, SettingKind

__all__ = [
    "SLO_SETTINGS_CHANGES_MAX",
    "SloSettingChangeDAO",
    "SloSettingRevealPayloadDAO",
    "SloSettingRevealedDAO",
    "SloSettingViewDAO",
    "SloSettingsViewDAO",
    "SloSettingsWritePayloadDAO",
]

SLO_SETTINGS_CHANGES_MAX: int = 100
_SETTING_NAME_MAX_CHARS: int = 128
_REVISION_PATTERN: str = r"^[0-9a-f]{64}$"


class SloSettingViewDAO(BaseModel):
    """One setting as the settings page shows it: what it is, what is saved, what the environment sets."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(description="Environment variable name, e.g. SLO_KB_DIR.")
    label: str = Field(description="Short label for the page.")
    group: str = Field(description="Section of the page.")
    description: str = Field(description="One or two sentences of help.")
    kind: SettingKind = Field(description="How the value is read and edited.")
    choices: list[str] = Field(default_factory=list, description="Accepted words of a choice setting.")
    default_hint: str = Field(description="What Slo uses when nothing sets it; '' when not simple.")
    is_secret: bool = Field(description="Whether the page masks it and reads never carry it.")
    saved_value: Optional[str] = Field(
        default=None, repr=False, description="Value in the settings file; None when not saved or secret."
    )
    has_saved_value: bool = Field(description="Whether the settings file holds a value.")
    environment_value: Optional[str] = Field(
        default=None,
        repr=False,
        description="Value the helper inherited from its own environment; None when unset or secret.",
    )
    is_set_by_environment: bool = Field(
        description="Whether the helper's own environment sets the name (it wins over the saved value)."
    )


class SloSettingsViewDAO(BaseModel):
    """Response payload of ``slo_settings_read`` and ``slo_settings_write``."""

    model_config = ConfigDict(frozen=True)

    settings_file: str = Field(description="The node's settings file, shown to the user. Never logged.")
    revision: Optional[str] = Field(description="sha256 of the file's bytes; None when there is no file.")
    settings: list[SloSettingViewDAO] = Field(description="Every catalog setting, in catalog order.")


class SloSettingChangeDAO(BaseModel):
    """One change of a ``slo_settings_write``: a new value, or None to remove the saved value."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    name: str = Field(min_length=1, max_length=_SETTING_NAME_MAX_CHARS, description="Catalog setting name.")
    value: Optional[str] = Field(
        max_length=SETTING_VALUE_MAX_CHARS, repr=False, description="New value; None removes it. May be a secret."
    )


class SloSettingsWritePayloadDAO(BaseModel):
    """Payload of ``slo_settings_write``. The service checks names and values against the catalog."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    revision: Optional[str] = Field(
        pattern=_REVISION_PATTERN, description="Revision the page read; None when it read no file."
    )
    changes: list[SloSettingChangeDAO] = Field(
        min_length=1, max_length=SLO_SETTINGS_CHANGES_MAX, description="Changes to apply together."
    )


class SloSettingRevealPayloadDAO(BaseModel):
    """Payload of ``slo_settings_reveal``: the setting whose saved value the user asked to see."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1, max_length=_SETTING_NAME_MAX_CHARS, description="Catalog setting name.")


class SloSettingRevealedDAO(BaseModel):
    """Response payload of ``slo_settings_reveal``. Carries a secret: never log or repr it."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(description="Catalog setting name.")
    value: Optional[str] = Field(repr=False, description="The saved value; None when nothing is saved.")
