"""Folder check journeys through a real helper and temp dirs only (08.a.1 §8, A5–A8).

``project_folder_check`` asks the node whether a typed absolute path is an existing folder it can
work in. It reads; it never creates. An older helper answers ``unknown_operation``, and
``project_folder_create`` keeps its exact pre-extraction behaviour: the extraction moves the rule
into ``ExistingFolderRule``, it does not change it.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from uuid import uuid4

from tests.desktop.conftest import desktop_helper_process

SHAPE_MESSAGE: str = "Enter the full path of an existing folder, starting with /. ~ is not expanded."
"""The existing project-home shape message (``create_folder`` shared it before the extraction)."""

MISSING_MESSAGE: str = "That folder does not exist on this node."
NOT_A_FOLDER_MESSAGE: str = "That path is not a folder."
UNREADABLE_MESSAGE: str = "That folder cannot be read."
OLD_HELPER_CHECK_REPLY: dict = {
    "protocol_version": 1,
    "outcome": "error",
    "payload": None,
    "error": {"code": "unknown_operation", "message": "This helper does not serve that operation."},
}
"""Recorded once: the reply of the real helper at Slo ``26a58496`` (before 08.a.1) to
``project_folder_check {"path": "/tmp"}``, its ``request_id`` removed. Recorded by running that
commit's ``tests.desktop.project_folder_helper`` from a ``git archive`` export."""

CREATE_UNCHANGED_MESSAGE: str = "That project folder does not exist on this node, or is not a folder."
"""``create_folder`` keeps its single project-home message after the extraction."""


def helper_argv(*, desktop_home: Path) -> tuple[str, ...]:
    """Build the argv of the real helper with a disposable project folder service.

    Args:
        desktop_home (Path): The helper's disposable desktop home.

    Returns:
        tuple[str, ...]: The module argv ``desktop_helper_process`` runs.
    """
    return (
        sys.executable,
        "-m",
        "tests.desktop.project_folder_helper",
        "--desktop-home",
        str(desktop_home),
    )


async def test_check_folder_returns_the_canonical_path(tmp_path: Path) -> None:
    """1·A5: a typed folder through a symlink answers ok with the resolved path; nothing is created."""
    real: Path = tmp_path / "real" / "atlas"
    real.mkdir(parents=True)
    (real / "notes.txt").write_text("keep\n", encoding="utf-8")
    alias: Path = tmp_path / "alias"
    alias.symlink_to(real.parent, target_is_directory=True)
    desktop_home: Path = tmp_path / "desktop"
    async with desktop_helper_process(
        argv=helper_argv(desktop_home=desktop_home), stderr_path=tmp_path / "check.stderr"
    ) as helper:
        reply = await helper.request(operation="project_folder_check", payload={"path": str(alias / "atlas")})
        assert reply["outcome"] == "ok", reply
        assert reply["payload"] == {"folder_path": str(real.resolve())}
        # Surrounding whitespace is stripped before the shape rule runs.
        padded = await helper.request(
            operation="project_folder_check", payload={"path": f"  {alias}/atlas  "}
        )
        assert padded["outcome"] == "ok", padded
        assert padded["payload"]["folder_path"] == str(real.resolve())
        helper.close_stdin()
        assert await helper.wait() == 0
    assert not (real / ".slo-desktop").exists()
    assert not desktop_home.exists()


async def test_check_folder_refusals(tmp_path: Path) -> None:
    """1·A6: missing, not a folder and unreadable refuse with their fixed texts; bad shape is invalid_request."""
    project: Path = tmp_path / "atlas"
    project.mkdir()
    a_file: Path = project / "notes.txt"
    a_file.write_text("not a folder\n", encoding="utf-8")
    unreadable: Path = tmp_path / "unreadable"
    unreadable.mkdir()
    unreadable.chmod(0)
    desktop_home: Path = tmp_path / "desktop"
    try:
        async with desktop_helper_process(
            argv=helper_argv(desktop_home=desktop_home), stderr_path=tmp_path / "refusals.stderr"
        ) as helper:
            missing = await helper.request(
                operation="project_folder_check", payload={"path": str(tmp_path / "missing")}
            )
            assert missing["outcome"] == "error", missing
            assert missing["error"] == {"code": "project_folder_unavailable", "message": MISSING_MESSAGE}

            not_a_folder = await helper.request(
                operation="project_folder_check", payload={"path": str(a_file)}
            )
            assert not_a_folder["error"] == {
                "code": "project_folder_unavailable",
                "message": NOT_A_FOLDER_MESSAGE,
            }

            if os.geteuid() != 0:  # a root test run can read anything
                unreadable_reply = await helper.request(
                    operation="project_folder_check", payload={"path": str(unreadable)}
                )
                assert unreadable_reply["error"] == {
                    "code": "project_folder_unavailable",
                    "message": UNREADABLE_MESSAGE,
                }

            # Python 3.11 reports a symlink loop as RuntimeError from Path.resolve; it is "missing".
            looped: Path = tmp_path / "looped"
            looped.symlink_to(looped)
            loop_reply = await helper.request(operation="project_folder_check", payload={"path": str(looped)})
            assert loop_reply["outcome"] == "error", loop_reply
            assert loop_reply["error"] == {
                "code": "project_folder_unavailable",
                "message": MISSING_MESSAGE,
            }

            for bad in ("relative/path", str(project) + "\x00"):
                refused = await helper.request(operation="project_folder_check", payload={"path": bad})
                assert refused["error"] == {"code": "invalid_request", "message": SHAPE_MESSAGE}, (
                    bad,
                    refused,
                )

            # An empty path is refused by the payload DAO (min_length=1) before the rule runs.
            empty = await helper.request(operation="project_folder_check", payload={"path": ""})
            assert empty["error"]["code"] == "invalid_request", empty

            # The wire shape is strict: no extra keys, and no path appears in any refusal.
            extra = await helper.request(
                operation="project_folder_check", payload={"path": str(project), "folder_path": "/etc"}
            )
            assert extra["error"]["code"] == "invalid_request"
            for payload in (missing, not_a_folder, loop_reply):
                assert str(tmp_path) not in payload["error"]["message"]

            still_serving = await helper.request(
                operation="project_folder_check", payload={"path": str(project)}
            )
            assert still_serving["outcome"] == "ok", still_serving
            assert still_serving["payload"]["folder_path"] == str(project.resolve())
            helper.close_stdin()
            assert await helper.wait() == 0
        stderr_text: str = (tmp_path / "refusals.stderr").read_text(encoding="utf-8", errors="replace")
        assert str(looped) not in stderr_text
    finally:
        unreadable.chmod(0o700)
    assert not desktop_home.exists()


async def test_create_folder_uses_the_same_rule(tmp_path: Path) -> None:
    """1·A7: ``project_folder_create`` answers the same bad paths exactly as before the extraction."""
    project: Path = tmp_path / "atlas"
    project.mkdir()
    a_file: Path = project / "notes.txt"
    a_file.write_text("not a folder\n", encoding="utf-8")
    desktop_home: Path = tmp_path / "desktop"
    argv: tuple[str, ...] = helper_argv(desktop_home=desktop_home)
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "create.stderr") as helper:

        async def create(*, project_home: str) -> dict:
            return await helper.request(
                operation="project_folder_create",
                payload={
                    "request_id": str(uuid4()),
                    "kind": "workspace",
                    "project_home": project_home,
                    "name": "Launch notes",
                },
            )

        missing = await create(project_home=str(tmp_path / "missing"))
        assert missing["error"] == {"code": "project_folder_unavailable", "message": CREATE_UNCHANGED_MESSAGE}
        not_a_folder = await create(project_home=str(a_file))
        assert not_a_folder["error"] == {
            "code": "project_folder_unavailable",
            "message": CREATE_UNCHANGED_MESSAGE,
        }
        for bad in ("relative/path", "~/atlas", str(project) + "\x00"):
            refused = await create(project_home=bad)
            assert refused["error"] == {"code": "invalid_request", "message": SHAPE_MESSAGE}, (bad, refused)

        # A symlink loop is an unavailable folder, not an internal error that logs the path.
        looped: Path = tmp_path / "looped"
        looped.symlink_to(looped)
        loop_reply = await create(project_home=str(looped))
        assert loop_reply["error"] == {
            "code": "project_folder_unavailable",
            "message": CREATE_UNCHANGED_MESSAGE,
        }, loop_reply

        created = await create(project_home=str(project))
        assert created["outcome"] == "ok", created
        # The check itself still creates nothing for the create flow to trip over.
        checked = await helper.request(operation="project_folder_check", payload={"path": str(project)})
        assert checked["outcome"] == "ok", checked
        helper.close_stdin()
        assert await helper.wait() == 0
    stderr_text: str = (tmp_path / "create.stderr").read_text(encoding="utf-8", errors="replace")
    assert str(looped) not in stderr_text
    import sqlite3

    with sqlite3.connect(desktop_home.resolve() / "project-folders.db") as connection:
        assert len(connection.execute("SELECT folder_id FROM project_folders").fetchall()) == 1


async def test_an_old_helper_answers_unknown_operation(tmp_path: Path) -> None:
    """1·A8: the recorded pre-08.a.1 answer to ``project_folder_check`` is ``unknown_operation``, and
    today's helper still answers an operation it does not serve with exactly that frame."""
    assert OLD_HELPER_CHECK_REPLY["error"]["code"] == "unknown_operation"
    desktop_home: Path = tmp_path / "desktop"
    async with desktop_helper_process(
        argv=helper_argv(desktop_home=desktop_home), stderr_path=tmp_path / "old.stderr"
    ) as helper:
        for operation in ("folder_check", "teleport_folder"):
            refused = await helper.request(operation=operation, payload={"path": str(tmp_path)})
            assert {
                key: value for key, value in refused.items() if key != "request_id"
            } == OLD_HELPER_CHECK_REPLY, refused
        # The helper keeps serving after an unknown operation.
        still_serving = await helper.request(operation="project_folder_list")
        assert still_serving["outcome"] == "ok", still_serving
        helper.close_stdin()
        assert await helper.wait() == 0
