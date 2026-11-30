"""Narrow libtdjson boundary: ctypes transport, process-global runtime owner and td_receive router."""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import json
import os
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import ClassVar, Final, Optional, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from src.connectors.errors import ConnectorConfigError

PINNED_TDLIB_VERSION: Final[str] = "1.8.0"
PINNED_TDLIB_SCHEMA_SHA256: Final[str] = "66f165dbc5a7ac44c699cde67fc3a2744b6255ea4aac0fc097aecbf35ab771a8"
PINNED_TDLIB_HEADER_SHA256: Final[str] = "bafb99ac3629690c77551944be2b202c8b2ed2459fc689a0cf711a70f02dd9ad"
DEFAULT_RECEIVE_TIMEOUT_SECONDS: Final[float] = 0.5
_LINUX_LIBRARY_NAMES: Final[tuple[str, ...]] = ("libtdjson.so", "libtdjson.so.1.8.0")
_MACOS_LIBRARY_NAMES: Final[tuple[str, ...]] = ("libtdjson.dylib",)
_LOG_SILENCING_REQUESTS: Final[tuple[dict[str, object], ...]] = (
    {"@type": "setLogStream", "log_stream": {"@type": "logStreamEmpty"}},
    {"@type": "setLogVerbosityLevel", "new_verbosity_level": 0},
)


@runtime_checkable
class TdlibTransportProtocol(Protocol):
    """Narrow boundary over libtdjson's modern client-id C JSON interface."""

    def create_client_id(self) -> int:
        """Create a new TDLib client identifier (``td_create_client_id``)."""
        ...

    def send(self, *, client_id: int, request_json: str) -> None:
        """Send one UTF-8 JSON request to a client (``td_send``)."""
        ...

    def receive(self, *, timeout_seconds: float) -> Optional[str]:
        """Receive the next JSON event for any client, or ``None`` on timeout (``td_receive``)."""
        ...

    def execute(self, *, request_json: str) -> Optional[str]:
        """Execute one synchronous TDLib request (``td_execute``)."""
        ...


class CtypesTdlibTransport:
    """Exact ctypes binding of the four pinned v1.8.0 ``td_json_client.h`` functions."""

    def __init__(self, *, library: ctypes.CDLL) -> None:
        """Bind argtypes and restype for every required libtdjson symbol.

        Args:
            library (ctypes.CDLL): Loaded libtdjson shared library.

        Raises:
            ConnectorConfigError: A required symbol is missing from the library.
        """
        try:
            self._td_create_client_id = library.td_create_client_id
            self._td_send = library.td_send
            self._td_receive = library.td_receive
            self._td_execute = library.td_execute
        except AttributeError:
            raise ConnectorConfigError("tdlib_library_symbols_missing") from None
        self._td_create_client_id.argtypes = []
        self._td_create_client_id.restype = ctypes.c_int
        self._td_send.argtypes = [ctypes.c_int, ctypes.c_char_p]
        self._td_send.restype = None
        self._td_receive.argtypes = [ctypes.c_double]
        self._td_receive.restype = ctypes.c_char_p
        self._td_execute.argtypes = [ctypes.c_char_p]
        self._td_execute.restype = ctypes.c_char_p

    def create_client_id(self) -> int:
        """Create a new TDLib client identifier."""
        return int(self._td_create_client_id())

    def send(self, *, client_id: int, request_json: str) -> None:
        """Send one request; TDLib copies the request string before returning."""
        self._td_send(client_id, request_json.encode("utf-8"))

    def receive(self, *, timeout_seconds: float) -> Optional[str]:
        """Receive the next event; ctypes copies the native string into owned bytes before returning."""
        raw_event: Optional[bytes] = self._td_receive(timeout_seconds)
        return raw_event.decode("utf-8") if raw_event else None

    def execute(self, *, request_json: str) -> Optional[str]:
        """Execute one synchronous request; only called before the receiver thread starts."""
        raw_response: Optional[bytes] = self._td_execute(request_json.encode("utf-8"))
        return raw_response.decode("utf-8") if raw_response else None


class TdlibReceiverRegistrationDAO(BaseModel):
    """Event-loop destination for one registered TDLib client."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)
    loop: asyncio.AbstractEventLoop = Field(description="Event loop that owns the client.")
    on_message: Callable[[dict[str, object]], None] = Field(
        description="Loop callback receiving the client's events in FIFO order."
    )
    on_receiver_error: Callable[[BaseException], None] = Field(
        description="Loop callback told that td_receive failed and no further events will arrive."
    )


class TdlibGlobalReceiver:
    """Single-thread td_receive router dispatching events in FIFO order by ``@client_id``.

    DATA FLOW: One daemon thread calls ``transport.receive`` and posts each event to the
        registered client's loop with ``call_soon_threadsafe``.
    LIFETIME: The thread starts with the first registration and is joined after the last
        unregistration; two threads never call ``td_receive`` concurrently.
    """

    def __init__(
        self,
        *,
        transport: TdlibTransportProtocol,
        receive_timeout_seconds: float = DEFAULT_RECEIVE_TIMEOUT_SECONDS,
    ) -> None:
        """Prepare an idle receiver without starting its thread.

        Args:
            transport (TdlibTransportProtocol): Transport whose ``receive`` this receiver owns.
            receive_timeout_seconds (float, optional): ``td_receive`` poll interval. Defaults to 0.5.
        """
        self._transport: TdlibTransportProtocol = transport
        self._receive_timeout_seconds: float = receive_timeout_seconds
        self._registry_lock: threading.Lock = threading.Lock()
        self._thread_state_condition: threading.Condition = threading.Condition(self._registry_lock)
        self._registrations_by_client_id: dict[int, TdlibReceiverRegistrationDAO] = {}
        self._receiver_thread: Optional[threading.Thread] = None
        self._stop_event: threading.Event = threading.Event()
        self._is_stopping: bool = False

    def register(
        self,
        *,
        client_id: int,
        loop: asyncio.AbstractEventLoop,
        on_message: Callable[[dict[str, object]], None],
        on_receiver_error: Callable[[BaseException], None],
    ) -> None:
        """Route a client's events to its loop, starting the receiver thread when idle.

        WHEN: A stopping thread is waited for first, so a new thread never overlaps the old one.
        """
        with self._thread_state_condition:
            while self._is_stopping:
                self._thread_state_condition.wait()
            self._registrations_by_client_id[client_id] = TdlibReceiverRegistrationDAO(
                loop=loop, on_message=on_message, on_receiver_error=on_receiver_error
            )
            if self._receiver_thread is not None and self._receiver_thread.is_alive():
                return
            self._stop_event = threading.Event()
            self._receiver_thread = threading.Thread(
                target=self._receive_until_stopped,
                kwargs={"stop_event": self._stop_event},
                name="tdlib-receiver",
                daemon=True,
            )
            self._receiver_thread.start()

    def unregister(self, *, client_id: int) -> None:
        """Stop routing a client's events and join the thread after the last client leaves.

        WHO: ``TdlibSessionClient`` calls this (through ``asyncio.to_thread``) after verified close.
        """
        with self._thread_state_condition:
            self._registrations_by_client_id.pop(client_id, None)
            if self._registrations_by_client_id or self._receiver_thread is None:
                return
            stopping_thread: threading.Thread = self._receiver_thread
            self._is_stopping = True
            self._stop_event.set()
        if stopping_thread is not threading.current_thread():
            stopping_thread.join()
        with self._thread_state_condition:
            self._receiver_thread = None
            self._is_stopping = False
            self._thread_state_condition.notify_all()

    def active_client_ids(self) -> frozenset[int]:
        """Return the client ids whose events are currently routed."""
        with self._registry_lock:
            return frozenset(self._registrations_by_client_id)

    def is_receiving(self) -> bool:
        """Return whether the receiver thread is currently running."""
        with self._registry_lock:
            return self._receiver_thread is not None and self._receiver_thread.is_alive()

    def _receive_until_stopped(self, *, stop_event: threading.Event) -> None:
        """Receive and route events until stopped or until ``td_receive`` fails."""
        while not stop_event.is_set():
            try:
                raw_event: Optional[str] = self._transport.receive(
                    timeout_seconds=self._receive_timeout_seconds
                )
            except Exception as error:
                self._notify_receiver_error(error=error)
                return
            if raw_event is not None:
                self._route_event(raw_event=raw_event)

    def _route_event(self, *, raw_event: str) -> None:
        """Post one parsed event to its registered client loop; unknown clients are ignored."""
        try:
            tdlib_event: object = json.loads(raw_event)
        except ValueError:
            return
        if not isinstance(tdlib_event, dict) or not isinstance(tdlib_event.get("@client_id"), int):
            return
        client_id: int = int(tdlib_event["@client_id"])
        with self._registry_lock:
            registration: Optional[TdlibReceiverRegistrationDAO] = self._registrations_by_client_id.get(
                client_id
            )
        if registration is None or registration.loop.is_closed():
            return
        try:
            registration.loop.call_soon_threadsafe(registration.on_message, tdlib_event)
        except RuntimeError:
            return

    def _notify_receiver_error(self, *, error: BaseException) -> None:
        """Tell every registered client that no further events will be routed."""
        with self._registry_lock:
            registrations: tuple[TdlibReceiverRegistrationDAO, ...] = tuple(
                self._registrations_by_client_id.values()
            )
        for registration in registrations:
            if registration.loop.is_closed():
                continue
            try:
                registration.loop.call_soon_threadsafe(registration.on_receiver_error, error)
            except RuntimeError:
                continue


class NativeTdlibRuntimeDAO(BaseModel):
    """The single loaded libtdjson transport and receiver for this process."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)
    library_identity: str = Field(description="Canonical identity of the loaded libtdjson binary.")
    transport: CtypesTdlibTransport = Field(description="ctypes transport over the loaded binary.")
    receiver: TdlibGlobalReceiver = Field(description="The process's only td_receive router.")


class TdlibNativeRuntimeRegistry:
    """Process-global owner guaranteeing one CtypesTdlibTransport and one TdlibGlobalReceiver per process."""

    _native_registry_lock: ClassVar[threading.Lock] = threading.Lock()
    _native_runtime: ClassVar[Optional[NativeTdlibRuntimeDAO]] = None

    @classmethod
    def acquire(
        cls, *, library_path: Optional[Path] = None
    ) -> tuple[CtypesTdlibTransport, TdlibGlobalReceiver]:
        """Return the process's native runtime, loading and silencing libtdjson exactly once.

        WHO: ``TelegramTdlibConnectorAdapter`` calls this when no test transport was injected.

        Args:
            library_path (Optional[Path]): Explicit libtdjson path. Defaults to platform discovery.

        Returns:
            tuple[CtypesTdlibTransport, TdlibGlobalReceiver]: The shared transport and receiver.

        Raises:
            ConnectorConfigError: The library is missing, unloadable, lacks symbols, cannot silence
                its logs, or differs from the library already loaded in this process.
        """
        with cls._native_registry_lock:
            if cls._native_runtime is not None:
                cls._ensure_same_loaded_library(native_runtime=cls._native_runtime, library_path=library_path)
                return cls._native_runtime.transport, cls._native_runtime.receiver
            library_identity, library = cls._load_library(library_path=library_path)
            transport: CtypesTdlibTransport = CtypesTdlibTransport(library=library)
            cls._silence_native_logs(transport=transport)
            cls._native_runtime = NativeTdlibRuntimeDAO(
                library_identity=library_identity,
                transport=transport,
                receiver=TdlibGlobalReceiver(transport=transport),
            )
            return cls._native_runtime.transport, cls._native_runtime.receiver

    @classmethod
    def _ensure_same_loaded_library(
        cls, *, native_runtime: NativeTdlibRuntimeDAO, library_path: Optional[Path]
    ) -> None:
        """Reject an explicit library path that differs from the binary already loaded.

        Platform discovery (no explicit path) always shares the loaded runtime; a different
        explicit binary is never loaded alongside it.
        """
        if library_path is None:
            return
        if cls._build_library_path_identity(library_path=library_path) != native_runtime.library_identity:
            raise ConnectorConfigError("multiple_tdlib_libraries_in_process")

    @staticmethod
    def _build_library_path_identity(*, library_path: Path) -> str:
        """Identify an explicit library file by device and inode, so symlinks and copies are distinct."""
        if not library_path.is_file():
            raise ConnectorConfigError("tdlib_library_not_found")
        library_stat: os.stat_result = library_path.resolve().stat()
        return f"inode:{library_stat.st_dev}:{library_stat.st_ino}"

    @classmethod
    def _load_library(cls, *, library_path: Optional[Path]) -> tuple[str, ctypes.CDLL]:
        """Load an explicit library path, or the first discoverable platform library name."""
        if library_path is not None:
            library_identity: str = cls._build_library_path_identity(library_path=library_path)
            try:
                return library_identity, ctypes.CDLL(str(library_path))
            except OSError:
                raise ConnectorConfigError("tdlib_library_load_failed") from None
        for library_name in cls._platform_library_names():
            try:
                return f"name:{library_name}", ctypes.CDLL(library_name)
            except OSError:
                continue
        raise ConnectorConfigError("tdlib_library_not_found")

    @staticmethod
    def _platform_library_names() -> tuple[str, ...]:
        """Return libtdjson names to try, starting with the dynamic loader's own match."""
        discovered_name: Optional[str] = ctypes.util.find_library("tdjson")
        platform_names: tuple[str, ...] = (
            _MACOS_LIBRARY_NAMES if sys.platform == "darwin" else _LINUX_LIBRARY_NAMES
        )
        return ((discovered_name,) if discovered_name else ()) + platform_names

    @staticmethod
    def _silence_native_logs(*, transport: CtypesTdlibTransport) -> None:
        """Send logs to the empty stream at verbosity 0 before any client or receiver exists.

        Raises:
            ConnectorConfigError: Either synchronous request did not return ``ok``.
        """
        for log_request in _LOG_SILENCING_REQUESTS:
            raw_response: Optional[str] = transport.execute(request_json=json.dumps(log_request))
            try:
                log_response: object = json.loads(raw_response or "")
            except ValueError:
                raise ConnectorConfigError("tdlib_log_configuration_failed") from None
            if not isinstance(log_response, dict) or log_response.get("@type") != "ok":
                raise ConnectorConfigError("tdlib_log_configuration_failed")
