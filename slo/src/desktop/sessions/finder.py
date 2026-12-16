"""LiveSessionFinder: the one owner of the session state rule (113.a.2.1 §5.2, 113.a.2.3 §2.1 and §6.2).

The finder only reads. It never acquires or renews a lease, never writes a participant
row and never writes history.
"""

from __future__ import annotations

import asyncio
import os
import socket
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Optional

from config.logger import log_warning
from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session
from src.agents.slo_agent.history.dao import SessionHistoryMetadataDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.orchestrator.process_probe import ProcessProbe
from src.agents.slo_agent.sessions.lineage import SessionLineageDAO
from src.agents.slo_agent.sessions.ownership import (
    OwnerKind,
    SessionOwnershipLeaseDAO,
    SessionOwnershipLeaseStore,
)
from src.channels.dao import ParticipantDAO, utc_now
from src.channels.gateway import ChannelGateway
from src.desktop.history.dao import SessionActivity
from src.desktop.history.reader import SessionHistoryReader
from src.desktop.sessions.dao import (
    LocalSessionSummaryDAO,
    SessionAvailability,
    is_canonical_session_id,
)

__all__ = ["LIVE_PARTICIPANT_FRESHNESS_SECONDS", "MAX_LISTED_SESSIONS", "LiveSessionFinder"]

LIVE_PARTICIPANT_FRESHNESS_SECONDS: float = 15.0
"""An agent participant must have heartbeated within this window: three poller heartbeats of 5 s."""

FIRST_MESSAGE_SCAN_MAX_BYTES: int = 65_536
FIRST_MESSAGE_READS_PER_LISTING: int = 16

MAX_LISTED_SESSIONS: int = 200
"""Upper bound on the sessions one list_sessions response carries."""


class LiveSessionFinder:
    """Reports every local session's state, and which sessions a running window is working on.

    WHAT: Each session's state comes from three signals: a live lease (its process runs on
        this host and is alive), a fresh open agent participant, and a readable session.json.
        A live lease plus a fresh participant is ``live``; a fresh participant alone is
        ``headless``; anything else is ``stopped``. Only running sessions get an activity.
    WHO: The helper router serves list_sessions, and the prompt sender asks for one live
        session with find_live_session. Callers never inspect leases or participants themselves.
    WHEN: On every request. Results are not cached, so a session that stops changes state on
        the next request.
    """

    def __init__(
        self,
        *,
        lease_store: SessionOwnershipLeaseStore,
        gateway: ChannelGateway,
        history_store: FilesystemSessionHistoryStore,
        history_reader: SessionHistoryReader,
        process_probe: type[ProcessProbe] = ProcessProbe,
        clock: Callable[[], datetime] = utc_now,
        include_sidebars: bool = False,
    ) -> None:
        """Bind the finder to its read-only collaborators.

        Args:
            lease_store (SessionOwnershipLeaseStore): Source of lease files.
            gateway (ChannelGateway): Open gateway holding the agent participant rows.
            history_store (FilesystemSessionHistoryStore): Source of session.json.
            history_reader (SessionHistoryReader): Describes each running session's activity.
            process_probe (type[ProcessProbe], optional): Liveness probe for the lease pid.
                Defaults to ProcessProbe.
            clock (Callable[[], datetime], optional): Source of the reference instant.
                Defaults to utc_now; tests inject a stub.
            include_sidebars (bool, optional): Deletion-only view: list sidebar discussions and report
                each as running while its parent runs (118.a.2 §4). Defaults to False, which hides them.
        """
        self._lease_store: SessionOwnershipLeaseStore = lease_store
        self._gateway: ChannelGateway = gateway
        self._history_store: FilesystemSessionHistoryStore = history_store
        self._history_reader: SessionHistoryReader = history_reader
        self._process_probe: type[ProcessProbe] = process_probe
        self._clock: Callable[[], datetime] = clock
        self._include_sidebars: bool = include_sidebars
        self._first_message_memo: dict[str, tuple[int, Optional[str]]] = {}

    def with_sidebar_lineage(self) -> "LiveSessionFinder":
        """Return a deletion-only view of this finder that includes sidebar discussions.

        The view lists each sidebar under its parent and reports it as running while the parent
        runs, so the unchanged SessionDeleter refuses and cascades correctly. The public
        listing keeps hiding sidebars.

        Returns:
            LiveSessionFinder: A new finder over the same collaborators with sidebars included.
        """
        return LiveSessionFinder(
            lease_store=self._lease_store,
            gateway=self._gateway,
            history_store=self._history_store,
            history_reader=self._history_reader,
            process_probe=self._process_probe,
            clock=self._clock,
            include_sidebars=True,
        )

    async def list_sessions(self) -> list[LocalSessionSummaryDAO]:
        """Return the newest local sessions, each with its state, newest first.

        The listing covers the MAX_LISTED_SESSIONS most recently updated sessions, live,
        headless and stopped alike. Activity is read only for live and headless sessions.
        Sessions whose id is not a canonical UUID are left out, because the desktop cannot
        address them. The legacy children index is built once for the whole listing.

        Returns:
            list[LocalSessionSummaryDAO]: One summary per session, ordered by ``updated_at``, newest first.
        """
        now: datetime = self._clock()
        metadata_items: list[SessionHistoryMetadataDAO] = await self._history_store.list_session_metadata(
            limit=MAX_LISTED_SESSIONS,
            sidebar_scope="include" if self._include_sidebars else "omit",
        )
        live_leases_by_session_id: dict[str, SessionOwnershipLeaseDAO] = (
            await self._live_leases_by_session_id(now=now)
        )
        legacy_parent_by_child_id: dict[str, str] = await self._legacy_parent_by_child_id()
        summaries: list[LocalSessionSummaryDAO] = []
        listable = self._listable_metadata(metadata_items=metadata_items)
        listed_ids = {str(item.session_id) for item in listable}
        self._first_message_memo = {
            key: value for key, value in self._first_message_memo.items() if key in listed_ids
        }
        reads_remaining = FIRST_MESSAGE_READS_PER_LISTING
        for metadata in listable:
            memo_key: str = str(metadata.session_id)
            memo = self._first_message_memo.get(memo_key)
            if (
                not metadata.session_name
                and not metadata.topic_name
                and reads_remaining
                and (memo is None or (memo[1] is None and memo[0] != metadata.latest_sequence))
            ):
                text = await self._history_store.find_first_user_message_text(
                    session_id=memo_key, max_bytes=FIRST_MESSAGE_SCAN_MAX_BYTES
                )
                self._first_message_memo[memo_key] = (metadata.latest_sequence, text)
                reads_remaining -= 1
            session_id: str = str(metadata.session_id)
            live_lease: Optional[SessionOwnershipLeaseDAO] = live_leases_by_session_id.get(session_id)
            availability: SessionAvailability = await self._availability_for(
                session_id=session_id,
                live_lease=live_lease,
                now=now,
                sidebar_parent_session_id=(
                    metadata.parent_session_id if metadata.sidebar is not None else None
                ),
                live_leases_by_session_id=live_leases_by_session_id,
            )
            summaries.append(
                await self._summary_for(
                    metadata=metadata,
                    availability=availability,
                    live_lease=live_lease,
                    legacy_parent_by_child_id=legacy_parent_by_child_id,
                )
            )
        return summaries

    async def list_live_sessions(self) -> list[LocalSessionSummaryDAO]:
        """Return the live sessions from list_sessions, newest first.

        Returns:
            list[LocalSessionSummaryDAO]: Live sessions; empty when no window is running.
        """
        sessions: list[LocalSessionSummaryDAO] = await self.list_sessions()
        return [session for session in sessions if session.availability == "live"]

    async def find_live_session(self, *, session_id: str) -> Optional[LocalSessionSummaryDAO]:
        """Return one session's summary when it is live, else None.

        Args:
            session_id (str): Canonical session id.

        Returns:
            Optional[LocalSessionSummaryDAO]: The live summary, or None when any signal fails.
        """
        live_lease: Optional[SessionOwnershipLeaseDAO] = await self.find_live_lease(session_id=session_id)
        if live_lease is None:
            return None
        metadata: Optional[SessionHistoryMetadataDAO] = await self._read_metadata_or_none(
            session_id=session_id
        )
        if metadata is None:
            return None
        memo = self._first_message_memo.get(session_id)
        if (
            not metadata.session_name
            and not metadata.topic_name
            and (memo is None or (memo[1] is None and memo[0] != metadata.latest_sequence))
        ):
            text = await self._history_store.find_first_user_message_text(
                session_id=session_id, max_bytes=FIRST_MESSAGE_SCAN_MAX_BYTES
            )
            self._first_message_memo[session_id] = (metadata.latest_sequence, text)
        return await self._summary_for(
            metadata=metadata,
            availability="live",
            live_lease=live_lease,
            legacy_parent_by_child_id=await self._legacy_parent_by_child_id(),
        )

    async def find_live_lease(self, *, session_id: str) -> Optional[SessionOwnershipLeaseDAO]:
        """Return the lease of a session that satisfies the live availability rule.

        Args:
            session_id (str): Canonical session id.

        Returns:
            Optional[SessionOwnershipLeaseDAO]: The live lease, or None when any signal fails.
        """
        return await self._live_lease_for(session_id=session_id, now=self._clock())

    async def _live_lease_for(self, *, session_id: str, now: datetime) -> Optional[SessionOwnershipLeaseDAO]:
        """Check the lease and participant at the same reference instant."""
        live_leases: dict[str, SessionOwnershipLeaseDAO] = await self._live_leases_by_session_id(now=now)
        live_lease: Optional[SessionOwnershipLeaseDAO] = live_leases.get(session_id)
        if live_lease is None:
            return None
        availability: SessionAvailability = await self._availability_for(
            session_id=session_id, live_lease=live_lease, now=now
        )
        return live_lease if availability == "live" else None

    @staticmethod
    def _listable_metadata(
        *,
        metadata_items: list[SessionHistoryMetadataDAO],
    ) -> list[SessionHistoryMetadataDAO]:
        """Keep the sessions whose ids the desktop can address, and log the id of each one skipped.

        WHAT: A session started with a slug id (``slo run --session-id my-run``) has a session id
            that is not a canonical UUID. The desktop contract accepts only canonical UUIDs, so
            such a session is left out instead of failing the whole listing. Only its id is logged.
        WHO: list_sessions, once per request, after the metadata scan and before any state is decided.

        Args:
            metadata_items (list[SessionHistoryMetadataDAO]): Metadata read from the history root.

        Returns:
            list[SessionHistoryMetadataDAO]: The metadata whose session id is canonical, in the same order.
        """
        listable: list[SessionHistoryMetadataDAO] = []
        for metadata in metadata_items:
            session_id: str = str(metadata.session_id)
            if is_canonical_session_id(session_id=session_id):
                listable.append(metadata)
            else:
                log_warning(msg="desktop_session_skipped_non_canonical_id", session_id=session_id)
        return listable

    async def _live_leases_by_session_id(self, *, now: datetime) -> dict[str, SessionOwnershipLeaseDAO]:
        """Index the unexpired leases that name a live process on this host, by session id.

        WHAT: Keeps each unexpired lease whose session id is canonical, whose host is this
            host and whose pid is alive. The directory scan runs in a worker thread, so a large
            lease directory does not stall the event loop that serves the helper.
        WHO: list_sessions and find_live_session. Each request builds its own index, so one
            listing reads one snapshot of the lease directory.

        Args:
            now (datetime): Reference instant shared by one request.

        Returns:
            dict[str, SessionOwnershipLeaseDAO]: Live leases keyed by session id.
        """
        scanned_leases: list[SessionOwnershipLeaseDAO] = await asyncio.to_thread(
            self._lease_store.list_live_leases,
            now=now,
        )
        live_leases_by_session_id: dict[str, SessionOwnershipLeaseDAO] = {}
        for lease in scanned_leases:
            if self._is_lease_held_by_live_process(lease=lease):
                live_leases_by_session_id[lease.session_id] = lease
        return live_leases_by_session_id

    def _is_lease_held_by_live_process(self, *, lease: SessionOwnershipLeaseDAO) -> bool:
        """Return whether a lease names a canonical session and a live process on this host.

        Args:
            lease (SessionOwnershipLeaseDAO): An unexpired lease from the store.

        Returns:
            bool: True when the session id is canonical, the host is this host and the pid is alive.
        """
        if not is_canonical_session_id(session_id=lease.session_id):
            return False
        if lease.host != socket.gethostname():
            return False
        return self._process_probe.is_alive(pid=lease.pid)

    async def _availability_for(
        self,
        *,
        session_id: str,
        live_lease: Optional[SessionOwnershipLeaseDAO],
        now: datetime,
        sidebar_parent_session_id: Optional[str] = None,
        live_leases_by_session_id: Optional[dict[str, SessionOwnershipLeaseDAO]] = None,
    ) -> SessionAvailability:
        """Apply the three-signal state rule to one session (113.a.2.3 §2.1).

        This is the only place the state rule is written. ``live`` needs a live lease and a
        fresh open participant; ``headless`` needs only the participant; anything else is
        ``stopped``.

        Args:
            session_id (str): Canonical session id.
            live_lease (Optional[SessionOwnershipLeaseDAO]): The session's live lease, or None.
            now (datetime): Reference instant shared by one request.
            sidebar_parent_session_id (Optional[str]): Parent of a sidebar discussion in the
                deletion view; the sidebar is running while its parent is (118.a.2 §4).
            live_leases_by_session_id (Optional[dict[str, SessionOwnershipLeaseDAO]]): Leases of
                the same request, used to find the parent's lease.

        Returns:
            SessionAvailability: live, headless or stopped.
        """
        own: SessionAvailability = await self._own_availability_for(
            session_id=session_id, live_lease=live_lease, now=now
        )
        if own != "stopped" or not sidebar_parent_session_id or not self._include_sidebars:
            return own
        return await self._own_availability_for(
            session_id=sidebar_parent_session_id,
            live_lease=(live_leases_by_session_id or {}).get(sidebar_parent_session_id),
            now=now,
        )

    async def _own_availability_for(
        self,
        *,
        session_id: str,
        live_lease: Optional[SessionOwnershipLeaseDAO],
        now: datetime,
    ) -> SessionAvailability:
        """Apply the three signals to one session alone."""
        if not await self._is_participant_open_and_fresh(session_id=session_id, now=now):
            return "stopped"
        return "live" if live_lease is not None else "headless"

    async def _is_participant_open_and_fresh(self, *, session_id: str, now: datetime) -> bool:
        """Return whether the session's agent participant is open and heartbeated recently.

        Args:
            session_id (str): Canonical session id.
            now (datetime): Reference instant shared by one request.

        Returns:
            bool: True when the participant is open and its last heartbeat is at most
                LIVE_PARTICIPANT_FRESHNESS_SECONDS old.
        """
        participant: Optional[ParticipantDAO] = await self._gateway.find_participant(
            participant_id=channel_participant_id_for_session(session_id=session_id),
        )
        if participant is None or participant.status != "open":
            return False
        heartbeat_age_seconds: float = (now - participant.last_seen_at).total_seconds()
        return heartbeat_age_seconds <= LIVE_PARTICIPANT_FRESHNESS_SECONDS

    async def _summary_for(
        self,
        *,
        metadata: SessionHistoryMetadataDAO,
        availability: SessionAvailability,
        live_lease: Optional[SessionOwnershipLeaseDAO],
        legacy_parent_by_child_id: dict[str, str],
    ) -> LocalSessionSummaryDAO:
        """Build one session's summary from its metadata, state, lease and lineage.

        Args:
            metadata (SessionHistoryMetadataDAO): The session's readable session.json.
            availability (SessionAvailability): The state already decided for this session.
            live_lease (Optional[SessionOwnershipLeaseDAO]): The live lease, when one exists.
            legacy_parent_by_child_id (dict[str, str]): Children index of the same request.

        Returns:
            LocalSessionSummaryDAO: The sidebar summary. ``owner_kind`` is set only when live.
        """
        session_id: str = str(metadata.session_id)
        activity: SessionActivity = await self._activity_for(
            session_id=session_id,
            availability=availability,
        )
        owner_kind: Optional[OwnerKind] = (
            live_lease.owner_kind if availability == "live" and live_lease is not None else None
        )
        lineage: SessionLineageDAO = SessionLineageDAO.from_stored(
            metadata=metadata,
            legacy_parent_session_id=legacy_parent_by_child_id.get(session_id),
        )
        return LocalSessionSummaryDAO.from_metadata(
            metadata=metadata,
            availability=availability,
            activity=activity,
            owner_kind=owner_kind,
            lineage=lineage,
            first_user_message_line=self._first_message_memo.get(session_id, (0, None))[1],
        )

    async def _legacy_parent_by_child_id(self) -> dict[str, str]:
        """Index which orchestrator holds each session under ``children/`` (sessions older than 113.a.2.12).

        WHAT: Scans ``<history root>/<orchestrator>/children/<child>/`` and maps each child directory
            name to its orchestrator's directory name. A child with no stored parent is shown as that
            orchestrator's sub-agent. When two orchestrators hold the same child name, the first in
            sorted order wins. A directory that cannot be read is skipped and logged, so the scan never
            fails a request.
        WHO: list_sessions and find_live_session, once per request, before lineage is read.
        WHEN: On every request; never cached, like the other request-time reads. One pass over the
            history root per request: a directory listing of the root, one ``children`` check per session
            directory, and one listing per orchestrator. It runs in a worker thread.

        Returns:
            dict[str, str]: Child directory name to orchestrator directory name. Empty when the history
                root does not exist.
        """
        return await asyncio.to_thread(self._scan_children_directories_sync)

    def _scan_children_directories_sync(self) -> dict[str, str]:
        """Synchronously build the children index from the history root's directory layout.

        Returns:
            dict[str, str]: Child directory name to orchestrator directory name.
        """
        legacy_parent_by_child_id: dict[str, str] = {}
        for orchestrator_dir in self._subdirectories_of(directory=self._history_store.root):
            for child_dir in self._subdirectories_of(directory=orchestrator_dir / "children"):
                legacy_parent_by_child_id.setdefault(child_dir.name, orchestrator_dir.name)
        return legacy_parent_by_child_id

    @staticmethod
    def _subdirectories_of(*, directory: Path) -> list[Path]:
        """List the directories directly inside ``directory``, in name order.

        Args:
            directory (Path): Directory to list. It may be missing, a file, or unreadable.

        Returns:
            list[Path]: Its subdirectories. Empty when ``directory`` is missing or is not a directory.
                Also empty, with one warning, when it exists but cannot be listed.
        """
        try:
            with os.scandir(directory) as entries:
                names: list[str] = sorted(entry.name for entry in entries if entry.is_dir())
        except (FileNotFoundError, NotADirectoryError):
            return []
        except OSError as error:
            log_warning(msg="session_children_directory_unreadable", path=str(directory), error=str(error))
            return []
        return [directory / name for name in names]

    async def _activity_for(self, *, session_id: str, availability: SessionAvailability) -> SessionActivity:
        """Describe a session's activity, reading history only for running sessions.

        A stopped session is always idle: its history is not read, so a run that never
        finished cannot make it look busy.

        Args:
            session_id (str): Canonical session id.
            availability (SessionAvailability): The session's state.

        Returns:
            SessionActivity: idle for a stopped session; otherwise the reader's verdict.
        """
        if availability == "stopped":
            return "idle"
        return await self._history_reader.describe_activity(session_id=session_id)

    async def _read_metadata_or_none(self, *, session_id: str) -> Optional[SessionHistoryMetadataDAO]:
        """Read session.json, logging and returning None when it is missing or invalid.

        Args:
            session_id (str): Canonical session id.

        Returns:
            Optional[SessionHistoryMetadataDAO]: The metadata, or None.
        """
        try:
            return await self._history_store.read_metadata(session_id=session_id)
        except (OSError, ValueError):
            log_warning(msg="desktop_session_metadata_unreadable", session_id=session_id)
            return None
