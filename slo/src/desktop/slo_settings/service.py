"""Reads and writes the node's saved Slo settings for the desktop settings tab (114.b.S §5.2).

The file format and where it lives belong to ``config.saved_settings``; which names exist and which values
they accept belong to ``config.settings_catalog``. This service adds what the page needs: one view row per
setting, a write that names the revision it replaces (no blind overwrite), and an explicit reveal of one secret.

Values and paths are never logged; logs carry operation names and setting names only.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Optional

from config.cfg import SAVED_SETTINGS
from config.logger import log_info, log_warning
from config.saved_settings import (
    SAVED_SETTINGS_FORMAT,
    SavedSettingsFile,
    SavedSettingsSnapshot,
    saved_settings_path,
)
from config.settings_catalog import SETTING_DEFINITIONS, SETTING_DEFINITIONS_BY_NAME, SettingDefinition
from src.desktop.protocol import DesktopRequestError
from src.desktop.slo_settings.dao import (
    SloSettingChangeDAO,
    SloSettingRevealPayloadDAO,
    SloSettingRevealedDAO,
    SloSettingViewDAO,
    SloSettingsViewDAO,
    SloSettingsWritePayloadDAO,
)
from src.desktop.workspace.atomic_write import write_text_atomically

__all__ = ["SloSettingsService"]

_SETTINGS_FILE_MODE: int = 0o600
"""The file can hold API keys: owner only, like the credential store."""
_SETTINGS_FOLDER_MODE: int = 0o700
_STALE_REVISION_MESSAGE: str = "Settings changed on this node since they were read. They were reloaded."


class SloSettingsService:
    """The settings tab's view of one node's saved settings, and the only writer of the settings file.

    WHAT: Serves ``slo_settings_read``, ``slo_settings_write`` and ``slo_settings_reveal``.
    WHO: ``DesktopHelper._dispatch`` calls one method per request.
    WHEN: For as long as the helper runs. The helper's own environment is fixed at start; a saved change applies
        to Slo processes started later, not to this one.
    """

    def __init__(
        self, *, settings_file: SavedSettingsFile, environment: Mapping[str, str], applied_names: frozenset[str]
    ) -> None:
        """Compose the service.

        Args:
            settings_file (SavedSettingsFile): The node's settings file.
            environment (Mapping[str, str]): The helper's environment (``os.environ``), read at each request.
            applied_names (frozenset[str]): Names that entered ``environment`` from the file at start
                (``config.cfg.SAVED_SETTINGS``). Every other set name came from the helper's own environment.
        """
        self._settings_file: SavedSettingsFile = settings_file
        self._environment: Mapping[str, str] = environment
        self._applied_names: frozenset[str] = applied_names

    @classmethod
    def for_this_process(cls) -> SloSettingsService:
        """Build the service over this process's settings file and environment.

        Returns:
            SloSettingsService: The production service of ``slo desktop-helper``.
        """
        return cls(
            settings_file=SavedSettingsFile(path=saved_settings_path(environ=os.environ)),
            environment=os.environ,
            applied_names=SAVED_SETTINGS.applied_names,
        )

    async def read(self) -> SloSettingsViewDAO:
        """Return every setting with its saved and environment state, and the file's revision.

        Returns:
            SloSettingsViewDAO: The page's view. Secret values are left out.
        """
        snapshot: SavedSettingsSnapshot = await asyncio.to_thread(self._settings_file.read_snapshot)
        return self._view_of(snapshot=snapshot)

    async def write(self, *, payload: SloSettingsWritePayloadDAO) -> SloSettingsViewDAO:
        """Apply the changes to the file when it is still the revision the page read.

        The file is rewritten whole, atomically, mode 0600; the revision is checked again right before the rename.
        Only valid catalog entries survive a write.

        Args:
            payload (SloSettingsWritePayloadDAO): The revision read and the changes.

        Returns:
            SloSettingsViewDAO: The view after the write.

        Raises:
            DesktopRequestError: ``invalid_request`` for an unknown or repeated name or a value its setting refuses
                (the message names the setting, never the value); ``file_changed`` when the file is not the
                revision read.
        """
        _ensure_valid_changes(changes=payload.changes)
        snapshot: SavedSettingsSnapshot = await asyncio.to_thread(self._replace_values, payload=payload)
        changed_names: str = ",".join(sorted(change.name for change in payload.changes))
        log_info(msg=f"desktop_slo_settings_saved count={len(payload.changes)} names={changed_names}")
        return self._view_of(snapshot=snapshot)

    async def reveal(self, *, payload: SloSettingRevealPayloadDAO) -> SloSettingRevealedDAO:
        """Return one saved value the user asked to see (a secret's Show button).

        Args:
            payload (SloSettingRevealPayloadDAO): The setting's name.

        Returns:
            SloSettingRevealedDAO: The saved value, or None when nothing is saved.

        Raises:
            DesktopRequestError: ``invalid_request`` for a name outside the catalog.
        """
        _ensure_known_name(name=payload.name)
        snapshot: SavedSettingsSnapshot = await asyncio.to_thread(self._settings_file.read_snapshot)
        log_info(msg=f"desktop_slo_setting_revealed name={payload.name}")
        return SloSettingRevealedDAO(name=payload.name, value=snapshot.values.get(payload.name))

    def _replace_values(self, *, payload: SloSettingsWritePayloadDAO) -> SavedSettingsSnapshot:
        """Write the changed values over the file the page read. Runs in a worker thread.

        Args:
            payload (SloSettingsWritePayloadDAO): The revision read and the validated changes.

        Returns:
            SavedSettingsSnapshot: The values written and the revision of the new bytes.

        Raises:
            DesktopRequestError: ``file_changed`` when the file is not the revision read, before or at the rename.
        """
        current: SavedSettingsSnapshot = self._settings_file.read_snapshot()
        _ensure_revision(snapshot=current, revision=payload.revision)
        values: dict[str, str] = _values_after(values=current.values, changes=payload.changes)
        document: bytes = _document_of(values=values)
        target: Path = self._settings_file.path.resolve()
        target.parent.mkdir(mode=_SETTINGS_FOLDER_MODE, parents=True, exist_ok=True)
        write_text_atomically(
            target=target,
            data=document,
            mode=_SETTINGS_FILE_MODE,
            before_replace=lambda: _ensure_revision(
                snapshot=self._settings_file.read_snapshot(), revision=payload.revision
            ),
        )
        return SavedSettingsSnapshot(values=values, revision=hashlib.sha256(document).hexdigest())

    def _view_of(self, *, snapshot: SavedSettingsSnapshot) -> SloSettingsViewDAO:
        """Build the page's view of one snapshot.

        Args:
            snapshot (SavedSettingsSnapshot): Saved values and revision.

        Returns:
            SloSettingsViewDAO: One row per catalog setting.
        """
        return SloSettingsViewDAO(
            settings_file=str(self._settings_file.path),
            revision=snapshot.revision,
            settings=[
                self._row_of(definition=definition, saved_value=snapshot.values.get(definition.name))
                for definition in SETTING_DEFINITIONS
            ],
        )

    def _row_of(self, *, definition: SettingDefinition, saved_value: Optional[str]) -> SloSettingViewDAO:
        """Build one row; a secret's values stay on the node.

        Args:
            definition (SettingDefinition): The setting.
            saved_value (Optional[str]): Its value in the file, if any.

        Returns:
            SloSettingViewDAO: The row.
        """
        environment_value: Optional[str] = (
            None if definition.name in self._applied_names else self._environment.get(definition.name)
        )
        return SloSettingViewDAO(
            name=definition.name,
            label=definition.label,
            group=definition.group,
            description=definition.description,
            kind=definition.kind,
            choices=list(definition.choices),
            default_hint=definition.default_hint,
            is_secret=definition.is_secret,
            saved_value=None if definition.is_secret else saved_value,
            has_saved_value=saved_value is not None,
            environment_value=None if definition.is_secret else environment_value,
            is_set_by_environment=environment_value is not None,
        )


def _ensure_valid_changes(*, changes: list[SloSettingChangeDAO]) -> None:
    """Raise unless every change names a distinct catalog setting with a value it accepts.

    Args:
        changes (list[SloSettingChangeDAO]): The requested changes.

    Raises:
        DesktopRequestError: ``invalid_request`` with a message that never contains a value.
    """
    names: list[str] = [change.name for change in changes]
    if len(set(names)) != len(names):
        raise DesktopRequestError(code="invalid_request", message="Each setting may be changed once per save.")
    for change in changes:
        definition: SettingDefinition = _ensure_known_name(name=change.name)
        if change.value is None:
            continue
        try:
            definition.ensure_valid_value(value=change.value)
        except ValueError as error:
            raise DesktopRequestError(code="invalid_request", message=str(error)) from None


def _ensure_revision(*, snapshot: SavedSettingsSnapshot, revision: Optional[str]) -> None:
    """Raise unless the file is still the revision the page read.

    Args:
        snapshot (SavedSettingsSnapshot): The file as it is now.
        revision (Optional[str]): The revision read; None when the page read no file.

    Raises:
        DesktopRequestError: ``file_changed`` on any difference.
    """
    if snapshot.revision == revision:
        return
    log_warning(msg="desktop_slo_settings_conflict")
    raise DesktopRequestError(code="file_changed", message=_STALE_REVISION_MESSAGE)


def _ensure_known_name(*, name: str) -> SettingDefinition:
    """Return the catalog definition of ``name``, or raise.

    Args:
        name (str): A setting name from the request.

    Returns:
        SettingDefinition: Its definition.

    Raises:
        DesktopRequestError: ``invalid_request`` for a name outside the catalog.
    """
    definition: Optional[SettingDefinition] = SETTING_DEFINITIONS_BY_NAME.get(name)
    if definition is None:
        raise DesktopRequestError(code="invalid_request", message="That is not a Slo setting.")
    return definition


def _values_after(*, values: Mapping[str, str], changes: list[SloSettingChangeDAO]) -> dict[str, str]:
    """Return the saved values with the changes applied; a None value removes the name.

    Args:
        values (Mapping[str, str]): The current valid values.
        changes (list[SloSettingChangeDAO]): The validated changes.

    Returns:
        dict[str, str]: The new values.
    """
    updated: dict[str, str] = dict(values)
    for change in changes:
        if change.value is None:
            updated.pop(change.name, None)
        else:
            updated[change.name] = change.value
    return updated


def _document_of(*, values: Mapping[str, str]) -> bytes:
    """Encode the settings document: format 1, values in name order, a final newline.

    Args:
        values (Mapping[str, str]): The values to save.

    Returns:
        bytes: The whole file.
    """
    document: dict[str, object] = {"format": SAVED_SETTINGS_FORMAT, "values": dict(sorted(values.items()))}
    return (json.dumps(document, indent=2) + "\n").encode("utf-8")
