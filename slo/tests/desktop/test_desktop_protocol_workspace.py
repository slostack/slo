"""The workspace payload DAOs bound what Electron main may ask the helper (114.a.4 §6.3.4)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from src.desktop.protocol import (
    WorkspaceListPayloadDAO,
    WorkspaceReadPayloadDAO,
    WorkspaceStatPayloadDAO,
)

SESSION_ID: str = str(uuid4())


class TestWorkspacePayloads:
    """Each payload forbids unknown keys and enforces its bounds."""

    def test_extra_key_is_refused(self) -> None:
        """A key the helper does not know (for example ``node_id``) is refused, not ignored."""
        with pytest.raises(ValidationError):
            WorkspaceListPayloadDAO.model_validate(
                {"session_id": SESSION_ID, "directory": "", "node_id": "local"}
            )

    def test_read_defaults_to_one_full_chunk_from_the_start(self) -> None:
        """Without offset and size, a read asks for the first 768 KiB."""
        payload: WorkspaceReadPayloadDAO = WorkspaceReadPayloadDAO(session_id=SESSION_ID, path="a.ts")

        assert (payload.offset_bytes, payload.max_bytes) == (0, 786_432)

    def test_read_accepts_binary_opt_in_and_refuses_unknown_keys(self) -> None:
        """Binary opt-in is optional; unrelated fields remain invalid."""
        payload: WorkspaceReadPayloadDAO = WorkspaceReadPayloadDAO(
            session_id=SESSION_ID, path="logo.png", include_binary=True
        )
        assert payload.include_binary is True
        assert WorkspaceReadPayloadDAO(session_id=SESSION_ID, path="logo.png").include_binary is False
        with pytest.raises(ValidationError):
            WorkspaceReadPayloadDAO.model_validate(
                {"session_id": SESSION_ID, "path": "logo.png", "include_binary": True, "unknown": True}
            )

    @pytest.mark.parametrize("max_bytes", [0, 786_433])
    def test_read_chunk_size_is_bounded(self, max_bytes: int) -> None:
        """A chunk is 1..786,432 bytes, so its base64 fits well inside one 2 MiB frame."""
        with pytest.raises(ValidationError):
            WorkspaceReadPayloadDAO(session_id=SESSION_ID, path="a.ts", max_bytes=max_bytes)

    def test_read_offset_is_not_negative(self) -> None:
        """A negative offset is refused."""
        with pytest.raises(ValidationError):
            WorkspaceReadPayloadDAO(session_id=SESSION_ID, path="a.ts", offset_bytes=-1)

    @pytest.mark.parametrize("path_count", [0, 33])
    def test_stat_takes_one_to_thirty_two_paths(self, path_count: int) -> None:
        """One stat asks for 1..32 paths."""
        with pytest.raises(ValidationError):
            WorkspaceStatPayloadDAO(
                session_id=SESSION_ID, paths=[f"f{index}.ts" for index in range(path_count)]
            )
