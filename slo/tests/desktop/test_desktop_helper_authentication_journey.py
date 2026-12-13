"""Journey tests for provider sign-in through ``slo desktop-helper`` (113.a.2.8 §9.4; A4, A12-A15).

Most journeys start the real helper as a subprocess against the per-test SLO_HOME and read its frames
over pipes. Only API-key sign-in runs there: browser and device sign-in bind fixed ports or real
endpoints, so the frame-write and stdin-close journeys at the end compose the real helper in-process
with the no-network identity provider from tests/desktop/auth/conftest.py.
"""

from __future__ import annotations

import asyncio
import errno
import getpass
import json
import socket
import stat
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, Optional, TypeVar
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from pydantic import BaseModel

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseStore
from src.auth.credential_dao import CredentialDAO, ProviderName
from src.auth.credential_store import CredentialStore
from src.auth.openrouter_authentication import OpenRouterAuthenticationService
from src.channels.gateway import ChannelGateway
from src.desktop.auth.service import DesktopAuthenticationService
from src.desktop.auth.status import ProviderAuthenticationReader
from src.desktop.helper import DesktopHelper
from src.desktop.history.reader import SessionHistoryReader
from src.desktop.prompts.sender import DesktopPromptSender
from src.desktop.protocol import MAX_FRAME_BYTES, DesktopEventFrameDAO, DesktopResponseDAO
from src.desktop.sessions.finder import LiveSessionFinder
from src.desktop.settings.catalog import DesktopModelCatalog
from src.desktop.settings.sender import DesktopSettingsSender
from src.desktop.workspace.service import WorkspaceFileService
from src.desktop.workspace.session_workdir import SessionWorkdirResolver
from src.utils.json_line_stdio import FrameWriter
from tests.desktop.auth.conftest import FauxIdentityOAuthFactory
from tests.desktop.conftest import HELPER_ARGV, DesktopHelperProcess, JsonFrame, desktop_helper_process
from tests.desktop.test_model_catalog import PROVIDER_ENV_VARS

KIMI: str = "kimi_for_coding"
WAIT_SECONDS: float = 10.0
"""Upper bound for waits on the in-process helper; the faux deadlines (60 s) never fire first."""
POLL_SECONDS: float = 0.02
ResultT = TypeVar("ResultT")


@pytest.fixture
async def sign_in_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[DesktopHelperProcess]:
    """Start the helper with no provider key in its environment, so only saved credentials can sign in.

    The helper inherits os.environ, so the key variables are removed before the process starts.

    Args:
        tmp_path (Path): Per-test directory receiving the helper's stderr.
        monkeypatch (pytest.MonkeyPatch): Restores the environment after the test.

    Yields:
        DesktopHelperProcess: Client for the running helper.
    """
    for name in PROVIDER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    async with desktop_helper_process(argv=HELPER_ARGV, stderr_path=tmp_path / "helper.stderr") as helper:
        yield helper


async def request_sign_in(
    *,
    helper: DesktopHelperProcess,
    attempt_id: str,
    provider: str,
    method: str,
    event_count: int,
    api_key: Optional[str] = None,
) -> tuple[JsonFrame, list[JsonFrame]]:
    """Start one sign-in attempt and read its response and the events it produces.

    Args:
        helper (DesktopHelperProcess): Running helper.
        attempt_id (str): Renderer-generated attempt id.
        provider (str): Provider wire name.
        method (str): Sign-in method wire name.
        event_count (int): Number of authentication_update frames to wait for.
        api_key (Optional[str]): Typed key; omitted from the payload when None.

    Returns:
        tuple[JsonFrame, list[JsonFrame]]: The response frame and the event frames.
    """
    payload: dict[str, Any] = {"attempt_id": attempt_id, "provider": provider, "method": method}
    if api_key is not None:
        payload["api_key"] = api_key
    request_id: str = await helper.send_request(operation="start_provider_sign_in", payload=payload)
    return await read_response_and_events(helper=helper, request_id=request_id, event_count=event_count)


async def read_response_and_events(
    *,
    helper: DesktopHelperProcess,
    request_id: str,
    event_count: int,
) -> tuple[JsonFrame, list[JsonFrame]]:
    """Read frames until the response to one request and the expected events have arrived.

    The helper writes a sign-in event and the start response from different tasks, so either may
    arrive first. Only the response's request id and the event count are contractual.

    Args:
        helper (DesktopHelperProcess): Running helper.
        request_id (str): Request whose response is awaited.
        event_count (int): Number of authentication_update frames to collect.

    Returns:
        tuple[JsonFrame, list[JsonFrame]]: The response frame and the event frames in arrival order.
    """
    response: Optional[JsonFrame] = None
    events: list[JsonFrame] = []
    while response is None or len(events) < event_count:
        frame: JsonFrame = await helper.read_frame()
        if "event" in frame:
            events.append(frame)
            continue
        assert frame["request_id"] == request_id, "the helper answered a request this test did not send"
        response = frame
    assert response is not None
    return response, events


def provider_row(*, listing: JsonFrame, provider: str) -> JsonFrame:
    """Return the status row of one provider from a list_provider_authentications response.

    Args:
        listing (JsonFrame): The response frame.
        provider (str): Provider wire name.

    Returns:
        JsonFrame: The row for that provider.
    """
    return next(row for row in listing["payload"]["providers"] if row["provider"] == provider)


class TestListsProviderSignIn:
    """A2 and A3: the provider list offers every provider with its methods in dialog order."""

    async def test_lists_every_provider_signed_out_with_its_methods_when_no_credentials_are_saved(
        self, sign_in_helper: DesktopHelperProcess
    ) -> None:
        """WHEN no credentials are saved THEN four rows, in dialog order, are signed out."""
        listing: JsonFrame = await sign_in_helper.request(operation="list_provider_authentications")

        assert listing["outcome"] == "ok"
        rows: list[tuple[str, str, list[str], str]] = [
            (row["provider"], row["display_name"], row["methods"], row["state"])
            for row in listing["payload"]["providers"]
        ]
        assert rows == [
            (
                "anthropic",
                "Anthropic (Claude / Claude Code)",
                ["browser_authorization", "api_key"],
                "signed_out",
            ),
            (
                "openai",
                "OpenAI (ChatGPT)",
                ["browser_authorization", "device_authorization", "api_key"],
                "signed_out",
            ),
            (KIMI, "Kimi For Coding", ["api_key"], "signed_out"),
            ("openrouter", "OpenRouter", ["api_key"], "signed_out"),
        ]


class TestApiKeySignIn:
    """A4 and A13: a typed key is saved as typed, reported once, listed signed in, and its models offered."""

    async def test_api_key_sign_in_answers_with_an_empty_payload_and_one_succeeded_event_when_key_is_valid(
        self, sign_in_helper: DesktopHelperProcess
    ) -> None:
        """WHEN a valid Kimi key is sent THEN the response is {} and the one event is the succeeded frame."""
        attempt_id: str = str(uuid4())

        response, events = await request_sign_in(
            helper=sign_in_helper,
            attempt_id=attempt_id,
            provider=KIMI,
            method="api_key",
            api_key=f"kimi-{uuid4().hex}",
            event_count=1,
        )

        assert response["outcome"] == "ok"
        assert response["payload"] == {}
        assert events == [
            {
                "protocol_version": 1,
                "subscription_id": attempt_id,
                "event": "authentication_update",
                "payload": {
                    "attempt_id": attempt_id,
                    "provider": KIMI,
                    "method": "api_key",
                    "stage": "succeeded",
                    "authorization_page_url": None,
                    "redirect_uri": None,
                    "user_code": None,
                    "verification_uri": None,
                    "expires_in_seconds": None,
                    "subject": None,
                    "message": "API key saved.",
                    "failure_code": None,
                },
            }
        ]

    async def test_api_key_sign_in_writes_the_credentials_file_with_mode_0600_when_key_is_valid(
        self, sign_in_helper: DesktopHelperProcess
    ) -> None:
        """WHEN a valid Kimi key is saved THEN the released credentials file exists with mode 0600."""
        await request_sign_in(
            helper=sign_in_helper,
            attempt_id=str(uuid4()),
            provider=KIMI,
            method="api_key",
            api_key=f"kimi-{uuid4().hex}",
            event_count=1,
        )

        credentials_path: Path = CredentialStore().path
        assert credentials_path.is_file()
        assert stat.S_IMODE(credentials_path.stat().st_mode) == 0o600

    async def test_provider_is_listed_as_signed_in_from_the_store_when_key_is_saved(
        self, sign_in_helper: DesktopHelperProcess
    ) -> None:
        """WHEN the key is saved THEN the next list shows Kimi signed in from the store with an API key."""
        await request_sign_in(
            helper=sign_in_helper,
            attempt_id=str(uuid4()),
            provider=KIMI,
            method="api_key",
            api_key=f"kimi-{uuid4().hex}",
            event_count=1,
        )

        listing: JsonFrame = await sign_in_helper.request(operation="list_provider_authentications")

        row: JsonFrame = provider_row(listing=listing, provider=KIMI)
        assert (row["state"], row["source"], row["auth_type"]) == ("signed_in", "store", "api_key")

    async def test_saved_key_has_no_surrounding_whitespace_when_key_is_pasted_with_a_line_break(
        self, sign_in_helper: DesktopHelperProcess
    ) -> None:
        """WHEN a key is pasted with spaces and a trailing newline THEN the credentials file holds the bare key."""
        typed_key: str = f"kimi-{uuid4().hex}"

        await request_sign_in(
            helper=sign_in_helper,
            attempt_id=str(uuid4()),
            provider=KIMI,
            method="api_key",
            api_key=f"  {typed_key}\n",
            event_count=1,
        )

        saved: CredentialDAO = CredentialStore().load().providers[ProviderName.KIMI_FOR_CODING]
        assert saved.access_token == typed_key

    async def test_model_list_offers_the_provider_models_without_restart_when_key_is_saved(
        self, sign_in_helper: DesktopHelperProcess
    ) -> None:
        """WHEN the key is saved THEN the next model list, from the same helper, includes Kimi models."""
        await request_sign_in(
            helper=sign_in_helper,
            attempt_id=str(uuid4()),
            provider=KIMI,
            method="api_key",
            api_key=f"kimi-{uuid4().hex}",
            event_count=1,
        )

        models: JsonFrame = await sign_in_helper.request(operation="list_models")

        assert models["outcome"] == "ok"
        assert KIMI in {option["provider"] for option in models["payload"]["models"]}


class TestSecretsStayOutOfHelperOutput:
    """A12: the typed key never appears in a frame or on stderr, even in a refused request."""

    async def test_typed_key_is_absent_from_every_frame_and_stderr_when_sign_in_is_accepted_or_refused(
        self, sign_in_helper: DesktopHelperProcess, tmp_path: Path
    ) -> None:
        """WHEN a key rides a valid and a malformed request THEN neither answer nor stderr holds it."""
        key: str = f"kimi-secret-{uuid4().hex}"
        accepted, events = await request_sign_in(
            helper=sign_in_helper,
            attempt_id=str(uuid4()),
            provider=KIMI,
            method="api_key",
            api_key=key,
            event_count=1,
        )
        refused: JsonFrame = await sign_in_helper.request(
            operation="start_provider_sign_in",
            payload={
                "attempt_id": str(uuid4()),
                "provider": KIMI,
                "method": "browser_authorization",
                "api_key": key,
            },
        )

        sign_in_helper.close_stdin()
        exit_code: int = await sign_in_helper.wait()

        assert exit_code == 0
        assert refused["error"]["code"] == "invalid_request"
        frames_text: str = json.dumps([accepted, *events, refused], sort_keys=True)
        assert key not in frames_text
        assert key not in (tmp_path / "helper.stderr").read_text(encoding="utf-8")


class TestRefusedSignInRequests:
    """Refused requests answer with their stable code and start nothing."""

    async def test_browser_sign_in_is_refused_as_method_unsupported_when_provider_is_api_key_only(
        self, sign_in_helper: DesktopHelperProcess
    ) -> None:
        """WHEN Kimi is asked for browser sign-in THEN sign_in_method_unsupported and no event."""
        response, events = await request_sign_in(
            helper=sign_in_helper,
            attempt_id=str(uuid4()),
            provider=KIMI,
            method="browser_authorization",
            event_count=0,
        )

        assert response["outcome"] == "error"
        assert response["error"]["code"] == "sign_in_method_unsupported"
        assert events == []

    async def test_api_key_sign_in_is_refused_as_invalid_request_when_key_is_blank(
        self, sign_in_helper: DesktopHelperProcess
    ) -> None:
        """WHEN the key is only spaces THEN invalid_request, and nothing is saved."""
        response, events = await request_sign_in(
            helper=sign_in_helper,
            attempt_id=str(uuid4()),
            provider=KIMI,
            method="api_key",
            api_key="   ",
            event_count=0,
        )

        assert response["outcome"] == "error"
        assert response["error"]["code"] == "invalid_request"
        assert events == []

    async def test_submit_is_refused_as_sign_in_not_found_when_no_browser_attempt_runs(
        self, sign_in_helper: DesktopHelperProcess
    ) -> None:
        """WHEN a pasted response names an unknown attempt THEN sign_in_not_found with its fixed message."""
        response: JsonFrame = await sign_in_helper.request(
            operation="submit_authorization_response",
            payload={"attempt_id": str(uuid4()), "authorization_response": "code#state"},
        )

        assert response["outcome"] == "error"
        assert response["error"]["code"] == "sign_in_not_found"
        assert response["error"]["message"] == "No browser sign-in is waiting for a response."

    async def test_cancel_is_a_no_op_when_attempt_is_unknown(
        self, sign_in_helper: DesktopHelperProcess
    ) -> None:
        """WHEN cancel names an unknown attempt THEN it answers ok with {}."""
        response: JsonFrame = await sign_in_helper.request(
            operation="cancel_provider_sign_in",
            payload={"attempt_id": str(uuid4())},
        )

        assert response["outcome"] == "ok"
        assert response["payload"] == {}


class TestEndOfInputAfterSignIn:
    """A finished sign-in leaves nothing in flight, so closing stdin stops the helper with exit 0."""

    async def test_end_of_input_exits_zero_when_no_attempt_is_in_flight(
        self, sign_in_helper: DesktopHelperProcess
    ) -> None:
        """WHEN a sign-in has succeeded and stdin closes THEN the helper exits 0."""
        await request_sign_in(
            helper=sign_in_helper,
            attempt_id=str(uuid4()),
            provider=KIMI,
            method="api_key",
            api_key=f"kimi-{uuid4().hex}",
            event_count=1,
        )

        sign_in_helper.close_stdin()

        assert await sign_in_helper.wait() == 0


# ── In-process: real helper, faux identity provider, recording transport ──


_NO_DESCRIPTOR: int = -1
"""Descriptor placeholder for RecordingFrameWriter. Its write is overridden, so no descriptor is used."""


class RecordingFrameWriter(FrameWriter):
    """Frame writer that keeps every frame in memory, and can fail authentication events like a closed stdout.

    WHAT: Records each frame it is asked to write. With refuse_authentication_events set, it records an
        authentication_update event and then raises OSError, as a write to a closed descriptor does.
    WHO: Passed to DesktopHelper.serve in place of the stdout writer. It is the transport seam, so a test can
        fail one event write without closing the test process's stdout.
    WHEN: For every frame the helper writes during the test.
    """

    def __init__(self, *, refuse_authentication_events: bool) -> None:
        """Start with no frames.

        Args:
            refuse_authentication_events (bool): True to fail each event write after recording it.
        """
        super().__init__(descriptor=_NO_DESCRIPTOR, max_line_bytes=MAX_FRAME_BYTES)
        self.frames: list[BaseModel] = []
        self._refuse_authentication_events: bool = refuse_authentication_events

    async def write(self, *, frame: BaseModel) -> None:
        """Record one frame, then fail it when it is an authentication event and events are refused.

        Args:
            frame (BaseModel): The response or event frame the helper writes.

        Raises:
            OSError: EPIPE for an authentication_update event while events are refused.
        """
        self.frames.append(frame)
        is_authentication_event: bool = (
            isinstance(frame, DesktopEventFrameDAO) and frame.event == "authentication_update"
        )
        if self._refuse_authentication_events and is_authentication_event:
            raise OSError(errno.EPIPE, "stdout is closed")


def _refused_openrouter_factory() -> OpenRouterAuthenticationService:
    """Fail the test if a sign-in reaches the OpenRouter verifier, which no journey here uses.

    Returns:
        OpenRouterAuthenticationService: Never returns.

    Raises:
        AssertionError: Always.
    """
    raise AssertionError("the OpenRouter service must not run for this journey")


def build_authentication(*, store: CredentialStore) -> DesktopAuthenticationService:
    """Build the real service over a real store, with browser flows that never leave the process.

    The production factory uses the fixed callback ports 53692 and 1455, which tests must not bind, so the
    flows here are the real OAuth flows over the no-network identity provider with 60 s deadlines. A browser
    attempt then ends only when the test ends it.

    Args:
        store (CredentialStore): Real credential store under the per-test SLO_HOME.

    Returns:
        DesktopAuthenticationService: The service the in-process helper serves.
    """
    oauth_factory: FauxIdentityOAuthFactory = FauxIdentityOAuthFactory(
        callback_timeout_seconds=60.0,
        manual_timeout_seconds=60.0,
    )
    return DesktopAuthenticationService(
        store=store,
        reader=ProviderAuthenticationReader(store=store, oauth_factory=oauth_factory),
        oauth_factory=oauth_factory,
        openrouter_factory=_refused_openrouter_factory,
    )


async def build_helper(*, authentication: DesktopAuthenticationService) -> DesktopHelper:
    """Compose the real helper over the per-test SLO_HOME the way run_default_helper does.

    Args:
        authentication (DesktopAuthenticationService): The sign-in service the helper serves.

    Returns:
        DesktopHelper: A helper whose stores are the real default stores.
    """
    host_name: str = socket.gethostname()
    os_user: str = getpass.getuser()
    gateway: ChannelGateway = await ChannelGateway.default()
    history_store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore()
    history_reader: SessionHistoryReader = SessionHistoryReader(history_store=history_store)
    finder: LiveSessionFinder = LiveSessionFinder(
        lease_store=SessionOwnershipLeaseStore(history_root=history_store.root),
        gateway=gateway,
        history_store=history_store,
        history_reader=history_reader,
    )
    prompts: DesktopPromptSender = await DesktopPromptSender.create(
        gateway=gateway, finder=finder, host_name=host_name, os_user=os_user
    )
    catalog: DesktopModelCatalog = DesktopModelCatalog()
    settings: DesktopSettingsSender = await DesktopSettingsSender.create(
        gateway=gateway,
        finder=finder,
        history_store=history_store,
        catalog=catalog,
        host_name=host_name,
        os_user=os_user,
    )
    return DesktopHelper(
        finder=finder,
        reader=history_reader,
        gateway=gateway,
        prompts=prompts,
        settings=settings,
        models=catalog,
        authentication=authentication,
        workspace=WorkspaceFileService(workdirs=SessionWorkdirResolver(history_store=history_store)),
        history_store=history_store,
    )


def feed_request(*, lines: asyncio.StreamReader, operation: str, payload: dict[str, Any]) -> UUID:
    """Write one request line into the in-process helper's stdin.

    Args:
        lines (asyncio.StreamReader): The stream the helper serves.
        operation (str): Operation name.
        payload (dict[str, Any]): Operation payload.

    Returns:
        UUID: The request id of the line.
    """
    request_id: UUID = uuid4()
    envelope: dict[str, Any] = {
        "protocol_version": 1,
        "request_id": str(request_id),
        "operation": operation,
        "payload": payload,
    }
    lines.feed_data(json.dumps(envelope).encode("utf-8") + b"\n")
    return request_id


async def wait_for_value(*, description: str, find: Callable[[], Optional[ResultT]]) -> ResultT:
    """Poll until a lookup finds a value, or fail after WAIT_SECONDS.

    Args:
        description (str): What is awaited, for the failure message.
        find (Callable[[], Optional[ResultT]]): Lookup that returns None until the value exists.

    Returns:
        ResultT: The first value the lookup returns.

    Raises:
        AssertionError: When the value does not appear within WAIT_SECONDS.
    """
    try:
        async with asyncio.timeout(WAIT_SECONDS):
            while (value := find()) is None:
                await asyncio.sleep(POLL_SECONDS)
    except TimeoutError as error:
        raise AssertionError(f"timed out waiting for {description}") from error
    return value


def response_for(*, writer: RecordingFrameWriter, request_id: UUID) -> Optional[DesktopResponseDAO]:
    """Return the recorded response to one request, if the helper has written it.

    Args:
        writer (RecordingFrameWriter): Writer that recorded the frames.
        request_id (UUID): The request.

    Returns:
        Optional[DesktopResponseDAO]: The response, or None so far.
    """
    return next(
        (
            frame
            for frame in writer.frames
            if isinstance(frame, DesktopResponseDAO) and frame.request_id == request_id
        ),
        None,
    )


def authentication_events(*, writer: RecordingFrameWriter) -> list[DesktopEventFrameDAO]:
    """Return every authentication_update frame the helper has tried to write, in order.

    Args:
        writer (RecordingFrameWriter): Writer that recorded the frames.

    Returns:
        list[DesktopEventFrameDAO]: The event frames.
    """
    return [
        frame
        for frame in writer.frames
        if isinstance(frame, DesktopEventFrameDAO) and frame.event == "authentication_update"
    ]


def port_is_free(*, port: int) -> bool:
    """Return whether the loopback port can be bound, which means no callback server holds it.

    Args:
        port (int): Loopback TCP port.

    Returns:
        bool: True when a probe can bind the port.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
        return True


def callback_port_of(*, event: DesktopEventFrameDAO) -> int:
    """Return the loopback callback port that a browser instruction event names.

    Args:
        event (DesktopEventFrameDAO): An authentication_update frame in the browser_authorization stage.

    Returns:
        int: The port in its redirect_uri.
    """
    redirect_uri: str = str(event.payload["redirect_uri"])
    port: Optional[int] = urlsplit(redirect_uri).port
    assert port is not None, "a browser instruction must name its loopback port"
    return port


async def retry_kimi_start_until_accepted(
    *,
    lines: asyncio.StreamReader,
    writer: RecordingFrameWriter,
) -> DesktopResponseDAO:
    """Send Kimi API-key starts until the helper accepts one, or fail after WAIT_SECONDS.

    A start refused with sign_in_in_progress means an earlier attempt still blocks the helper. Each retry
    uses a new attempt id, so the first accepted start shows the moment the block ended.

    Args:
        lines (asyncio.StreamReader): The stream the helper serves.
        writer (RecordingFrameWriter): Writer that records the responses.

    Returns:
        DesktopResponseDAO: The accepted response, or the first other answer.

    Raises:
        AssertionError: When no start is accepted within WAIT_SECONDS.
    """
    try:
        async with asyncio.timeout(WAIT_SECONDS):
            while True:
                request_id: UUID = feed_request(
                    lines=lines,
                    operation="start_provider_sign_in",
                    payload={
                        "attempt_id": str(uuid4()),
                        "provider": KIMI,
                        "method": "api_key",
                        "api_key": f"kimi-after-{uuid4().hex}",
                    },
                )
                response: DesktopResponseDAO = await wait_for_value(
                    description="the start response",
                    find=lambda: response_for(writer=writer, request_id=request_id),
                )
                if response.error is None or response.error.code != "sign_in_in_progress":
                    return response
                await asyncio.sleep(POLL_SECONDS)
    except TimeoutError as error:
        raise AssertionError("a new sign-in start was never accepted") from error


class TestFailedEventWriteEndsTheAttempt:
    """A failed write of a sign-in event must end its attempt, or the callback port stays bound (§9.4)."""

    async def test_new_start_is_accepted_and_port_is_free_when_the_browser_instruction_cannot_be_written(
        self,
    ) -> None:
        """WHEN the browser instruction cannot be written THEN the attempt ends and a start is accepted."""
        helper: DesktopHelper = await build_helper(
            authentication=build_authentication(store=CredentialStore()),
        )
        writer: RecordingFrameWriter = RecordingFrameWriter(refuse_authentication_events=True)
        lines: asyncio.StreamReader = asyncio.StreamReader()
        serve_task: asyncio.Task[int] = asyncio.create_task(helper.serve(reader=lines, writer=writer))

        start_request: UUID = feed_request(
            lines=lines,
            operation="start_provider_sign_in",
            payload={"attempt_id": str(uuid4()), "provider": "anthropic", "method": "browser_authorization"},
        )
        start_response: DesktopResponseDAO = await wait_for_value(
            description="the browser start response",
            find=lambda: response_for(writer=writer, request_id=start_request),
        )
        instruction: DesktopEventFrameDAO = await wait_for_value(
            description="the refused browser instruction",
            find=lambda: next(iter(authentication_events(writer=writer)), None),
        )
        port: int = callback_port_of(event=instruction)
        await wait_for_value(
            description="the callback port to be released",
            find=lambda: True if port_is_free(port=port) else None,
        )
        replacement: DesktopResponseDAO = await retry_kimi_start_until_accepted(lines=lines, writer=writer)
        lines.feed_eof()
        exit_code: int = await asyncio.wait_for(serve_task, timeout=WAIT_SECONDS)

        assert start_response.outcome == "ok"
        assert instruction.payload["stage"] == "browser_authorization"
        assert replacement.outcome == "ok"
        assert replacement.payload == {}
        assert exit_code == 0


class TestClosingStdinEndsAWaitingAttempt:
    """A waiting browser attempt is cancelled when serve returns, so its callback port is free after."""

    async def test_closing_stdin_cancels_a_waiting_attempt_and_frees_its_callback_port(self) -> None:
        """WHEN stdin closes while a browser attempt waits THEN serve returns 0 and its port is free."""
        helper: DesktopHelper = await build_helper(
            authentication=build_authentication(store=CredentialStore()),
        )
        writer: RecordingFrameWriter = RecordingFrameWriter(refuse_authentication_events=False)
        lines: asyncio.StreamReader = asyncio.StreamReader()
        serve_task: asyncio.Task[int] = asyncio.create_task(helper.serve(reader=lines, writer=writer))
        start_request: UUID = feed_request(
            lines=lines,
            operation="start_provider_sign_in",
            payload={"attempt_id": str(uuid4()), "provider": "anthropic", "method": "browser_authorization"},
        )
        await wait_for_value(
            description="the browser start response",
            find=lambda: response_for(writer=writer, request_id=start_request),
        )
        instruction: DesktopEventFrameDAO = await wait_for_value(
            description="the browser instruction",
            find=lambda: next(iter(authentication_events(writer=writer)), None),
        )
        port: int = callback_port_of(event=instruction)

        lines.feed_eof()
        exit_code: int = await asyncio.wait_for(serve_task, timeout=WAIT_SECONDS)

        assert exit_code == 0
        assert port_is_free(port=port)
