"""Typed refusal of a sidebar request or question, carrying its fixed operator notice (118.a.2 §4)."""

from __future__ import annotations

from typing import Final, Literal, TypeAlias

__all__ = [
    "SIDEBAR_DELIVERY_NOTICES",
    "SIDEBAR_NOTICES",
    "SIDEBAR_UNBOUND_HINT",
    "SidebarAdmissionError",
    "SidebarDeliveryError",
    "SidebarDeliveryReason",
    "SidebarRefusalReason",
]

SidebarRefusalReason: TypeAlias = Literal[
    "stale_binding",
    "parent_not_canonical",
    "not_ready",
    "history_disabled",
    "busy",
    "view_unavailable",
    "invalid_local_question",
    "queue_unavailable",
]
"""Why a sidebar start or local question was refused; the first six are start reasons, in check order."""

SIDEBAR_NOTICES: Final[dict[SidebarRefusalReason, str]] = {
    "stale_binding": "This sidebar is no longer available.",
    "parent_not_canonical": "Sidebar needs a session with a UUID id; this session uses a custom id.",
    "not_ready": "Sidebar is not ready yet.",
    "history_disabled": "Sidebar needs session history.",
    "busy": "A sidebar is already open or busy.",
    "view_unavailable": "Cannot open the sidebar view right now.",
    "invalid_local_question": "Enter a nonblank sidebar question that fits the input limit.",
    "queue_unavailable": "Sidebar needs the message queue, which is unavailable.",
}
"""Exact local notice for each refusal reason; nothing is written to the transcript."""


class SidebarAdmissionError(Exception):
    """A sidebar start or question was refused locally; ``notice`` is the exact text to show."""

    def __init__(self, *, reason: SidebarRefusalReason) -> None:
        """Bind the reason and its fixed notice.

        Args:
            reason (SidebarRefusalReason): Why the request was refused.
        """
        self.reason: SidebarRefusalReason = reason
        self.notice: str = SIDEBAR_NOTICES[reason]
        super().__init__(self.notice)


SidebarDeliveryReason: TypeAlias = Literal[
    "not_eligible",
    "binding_unavailable",
    "invalid_payload",
    "id_conflict",
    "admission_refused",
    "queue_unavailable",
]
"""Why one approved sidebar answer was not delivered to the parent queue (118.a.3 Change 4)."""

SIDEBAR_UNBOUND_HINT: Final[str] = "Send unavailable: no live channel for this session"
"""Exact hint shown beside the disabled send button when the session has no live channel."""

SIDEBAR_DELIVERY_NOTICES: Final[dict[SidebarDeliveryReason, str]] = {
    "not_eligible": "This answer is not available to send",
    "binding_unavailable": SIDEBAR_UNBOUND_HINT,
    "invalid_payload": "This answer cannot be sent as reviewed",
    "id_conflict": "Send refused: message ID conflict",
    "admission_refused": "The parent queue refused this answer",
    "queue_unavailable": "Send not confirmed",
}
"""Exact local notice for each delivery failure reason."""


class SidebarDeliveryError(Exception):
    """One approved sidebar answer could not be sent or looked up; ``notice`` is the text to show."""

    def __init__(self, *, reason: SidebarDeliveryReason) -> None:
        """Bind the reason and its fixed notice.

        Args:
            reason (SidebarDeliveryReason): Why delivery was refused or unconfirmed.
        """
        self.reason: SidebarDeliveryReason = reason
        self.notice: str = SIDEBAR_DELIVERY_NOTICES[reason]
        super().__init__(self.notice)
