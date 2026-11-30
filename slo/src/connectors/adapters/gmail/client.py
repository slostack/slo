"""Single-attempt Gmail REST transport with bounded responses and truthful write uncertainty."""

from __future__ import annotations

import json
from typing import Optional

import httpx
from pydantic import ValidationError

from src.connectors.adapters.gmail.dao import (
    MAX_GMAIL_RESPONSE_BYTES,
    MAX_GMAIL_THREAD_MESSAGES,
    MAX_GMAIL_THREAD_METADATA_MESSAGES,
    DecodedGmailMessageDAO,
    GmailProfileDAO,
    GmailSearchMessagesInputDAO,
    GmailSearchResultDAO,
    GmailMessageSummaryDAO,
    GmailMessageDetailDAO,
    GmailThreadDetailDAO,
    GmailThreadHeaderMessageDAO,
    GmailThreadMetadataDAO,
    GmailWireDraftResponseDAO,
    GmailWireSendResponseDAO,
    validate_gmail_id,
)
from src.connectors.adapters.gmail.mime import GmailMimeCodec
from src.connectors.adapters.google_auth import validate_https_or_localhost_url
from src.connectors.errors import (
    ConnectorConfigError,
    ConnectorReauthRequiredError,
    ConnectorScopeError,
    ConnectorTransportError,
    ConnectorUncertainWriteError,
)

_PREFIX: str = "/gmail/v1/users/me"
_METADATA_HEADERS: tuple[str, ...] = ("From", "To", "Subject", "Date")
_REPLY_HEADERS: tuple[str, ...] = ("From", "To", "Cc", "Reply-To", "Subject", "Message-ID", "References")


class GmailUncertainWriteError(ConnectorUncertainWriteError):
    """Preserve a frozen Message-ID when Gmail may have accepted a write."""

    def __init__(self, *, error_code: str, client_message_id: str) -> None:
        """Attach reconciliation guidance without retaining message bytes or credentials."""
        super().__init__(error_code=error_code)
        self.client_message_id: str = client_message_id
        self.reconciliation_ids: dict[str, str] = {"client_message_id": client_message_id}
        self.verification_hint: str = (
            "Do not blindly resend; check Sent mail with gmail_search_messages "
            "using in:sent rfc822msgid:<id>, or check Drafts first."
        )


class GmailAPIClient:
    """Own Gmail HTTP only; authentication and persistence belong to their existing owners."""

    def __init__(
        self,
        *,
        base_url: str = "https://gmail.googleapis.com",
        timeout_seconds: float = 30.0,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        """Capture configuration without opening connections; allocate owned HTTP lazily.

        Args:
            base_url (str): Gmail origin, or loopback HTTP in tests. Defaults to Google.
            timeout_seconds (float): Per-request timeout in seconds. Defaults to 30.0.
            http_client (Optional[httpx.AsyncClient]): Borrowed pool, never closed here.
                Defaults to None, allocating a pool on the first request.

        Raises:
            ValueError: The origin is unsafe or the timeout is not positive.
        """
        self._base_url: str = validate_https_or_localhost_url(value=base_url).rstrip("/")
        if timeout_seconds <= 0:
            raise ValueError("Timeout must be positive")
        self._timeout_seconds: float = timeout_seconds
        self._borrowed_client: Optional[httpx.AsyncClient] = http_client
        self._owned_client: Optional[httpx.AsyncClient] = None

    async def close(self) -> None:
        """Close only an owned client; borrowed clients remain usable."""
        if self._owned_client is not None:
            await self._owned_client.aclose()
            self._owned_client = None

    def _http_client(self) -> httpx.AsyncClient:
        """Return the borrowed client or allocate the single owned client on first use."""
        if self._borrowed_client is not None:
            return self._borrowed_client
        if self._owned_client is None:
            self._owned_client = httpx.AsyncClient(timeout=self._timeout_seconds)
        return self._owned_client

    async def _request(
        self,
        *,
        access_token: str,
        path: str,
        params: Optional[list[tuple[str, str]]] = None,
        payload: Optional[dict[str, object]] = None,
        write_kind: Optional[str] = None,
        client_message_id: Optional[str] = None,
    ) -> dict[str, object]:
        """Perform one bounded request without redirects or retries.

        Raises:
            ConnectorUncertainWriteError: A submitted write lacks a trustworthy acknowledgement.
            ConnectorTransportError: A read fails or its response is malformed or oversized.
            ConnectorReauthRequiredError: Gmail rejects authentication.
            ConnectorScopeError: Gmail refuses the granted scopes.
            ConnectorConfigError: Gmail rejects a write request.
        """
        try:
            async with self._http_client().stream(
                method="POST" if write_kind else "GET",
                url=f"{self._base_url}{_PREFIX}{path}",
                headers={"Authorization": f"Bearer {access_token}"},
                params=httpx.QueryParams(tuple(params)) if params is not None else None,
                json=payload,
                timeout=self._timeout_seconds,
                follow_redirects=False,
            ) as response:
                self._ensure_status(
                    status=response.status_code,
                    write_kind=write_kind,
                    client_message_id=client_message_id,
                    path=path,
                )
                content: bytearray = bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content) > MAX_GMAIL_RESPONSE_BYTES:
                        self._raise_response_error(
                            code="response_too_large",
                            write_kind=write_kind,
                            client_message_id=client_message_id,
                        )
                parsed: object = json.loads(content)
                if not isinstance(parsed, dict):
                    raise ValueError("Expected object")
                return parsed
        except httpx.HTTPError:
            if write_kind:
                raise GmailUncertainWriteError(
                    error_code=f"uncertain_{write_kind}_outcome", client_message_id=client_message_id or ""
                ) from None
            raise ConnectorTransportError("gmail_transport_error") from None
        except (ValueError, UnicodeError):
            self._raise_response_error(
                code="malformed_provider_response", write_kind=write_kind, client_message_id=client_message_id
            )
        raise AssertionError("Response error must raise")

    @staticmethod
    def _raise_response_error(
        *, code: str, write_kind: Optional[str], client_message_id: Optional[str]
    ) -> None:
        """Give post-write uncertainty precedence over generic response validation errors."""
        if write_kind:
            raise GmailUncertainWriteError(
                error_code=f"uncertain_{write_kind}_malformed_response",
                client_message_id=client_message_id or "",
            ) from None
        raise ConnectorTransportError(code) from None

    @staticmethod
    def _ensure_status(
        *, status: int, write_kind: Optional[str], client_message_id: Optional[str], path: str
    ) -> None:
        """Translate status without copying provider bodies or replaying requests."""
        if status == 200:
            return
        if status == 401:
            raise ConnectorReauthRequiredError("invalid_grant")
        if status == 403:
            raise ConnectorScopeError("insufficient_permissions")
        if write_kind and status >= 500:
            raise GmailUncertainWriteError(
                error_code=f"uncertain_{write_kind}_outcome", client_message_id=client_message_id or ""
            )
        if write_kind and status == 400:
            raise ConnectorConfigError("invalid_gmail_request")
        if status == 429:
            raise ConnectorTransportError("rate_limited")
        if path == "/profile" and status in {400, 404}:
            raise ConnectorTransportError("mailbox_unavailable")
        raise ConnectorTransportError("not_found" if status == 404 else "gmail_http_error")

    async def get_profile(self, *, access_token: str) -> GmailProfileDAO:
        """Read optional mailbox metadata, never OIDC account identity.

        Args:
            access_token (str): Current credential, used only for this request.

        Returns:
            GmailProfileDAO: Mailbox counts and address; not verified account identity.

        Raises:
            ConnectorReauthRequiredError: Google rejects the credential.
            ConnectorScopeError: Google denies access.
            ConnectorTransportError: Mailbox unavailable, HTTP failure or invalid response.
        """
        response: dict[str, object] = await self._request(access_token=access_token, path="/profile")
        try:
            return GmailProfileDAO.model_validate(
                {
                    "email_address": response.get("emailAddress"),
                    "messages_total": response.get("messagesTotal"),
                    "threads_total": response.get("threadsTotal"),
                    "history_id": response.get("historyId"),
                }
            )
        except ValidationError:
            raise ConnectorTransportError("malformed_provider_response") from None

    async def search_messages(
        self,
        *,
        access_token: str,
        query: str,
        max_results: int,
        page_token: Optional[str],
        include_spam_trash: bool,
    ) -> GmailSearchResultDAO:
        """Validate every returned ID before fetching bounded metadata sequentially.

        Args:
            access_token (str): Current credential, never retained on the client.
            query (str): Gmail search expression.
            max_results (int): Maximum metadata reads, from 1 through 50.
            page_token (Optional[str]): Opaque continuation token, or None for the first page.
            include_spam_trash (bool): Whether to search Spam and Trash.

        Returns:
            GmailSearchResultDAO: Metadata, continuation token and provider estimate.

        Raises:
            ValidationError: Search inputs violate the action schema.
            ConnectorReauthRequiredError: Google rejects the credential.
            ConnectorScopeError: Google denies access.
            ConnectorTransportError: HTTP, size, JSON, schema or returned-ID failure.
        """
        search: GmailSearchMessagesInputDAO = GmailSearchMessagesInputDAO(
            query=query, max_results=max_results, page_token=page_token, include_spam_trash=include_spam_trash
        )
        params: list[tuple[str, str]] = [
            ("q", search.query),
            ("maxResults", str(search.max_results)),
            ("includeSpamTrash", str(search.include_spam_trash).lower()),
        ]
        if search.page_token:
            params.append(("pageToken", search.page_token))
        response: dict[str, object] = await self._request(
            access_token=access_token, path="/messages", params=params
        )
        identifiers: list[dict[str, object]] = self._message_objects(response=response)
        summaries: list[GmailMessageSummaryDAO] = []
        for message in identifiers[:max_results]:
            metadata: dict[str, object] = await self._request(
                access_token=access_token,
                path=f"/messages/{message['id']}",
                params=self._metadata_params(headers=_METADATA_HEADERS),
            )
            summaries.append(self._summary(response=metadata))
        try:
            return GmailSearchResultDAO.model_validate(
                {
                    "messages": summaries,
                    "next_page_token": response.get("nextPageToken"),
                    "result_size_estimate": response.get("resultSizeEstimate", 0),
                }
            )
        except ValidationError:
            raise ConnectorTransportError("malformed_provider_response") from None

    async def get_message(
        self, *, access_token: str, message_id: str, max_body_chars: int
    ) -> GmailMessageDetailDAO:
        """Read a validated message and decode its bounded body.

        Args:
            access_token (str): Current credential, never cached.
            message_id (str): Gmail message identifier, not an RFC Message-ID.
            max_body_chars (int): Maximum decoded body characters admitted by the action schema.

        Returns:
            GmailMessageDetailDAO: Headers, bounded body, attachment metadata and warnings.

        Raises:
            ValueError: The requested ID is invalid.
            ConnectorReauthRequiredError: Google rejects the credential.
            ConnectorScopeError: Google denies access.
            ConnectorTransportError: HTTP, response validation or MIME decoding failure.
        """
        validate_gmail_id(message_id)
        response: dict[str, object] = await self._request(
            access_token=access_token, path=f"/messages/{message_id}", params=[("format", "full")]
        )
        return self._detail(response=response, max_body_chars=max_body_chars)

    async def get_thread(
        self, *, access_token: str, thread_id: str, max_body_chars_per_message: int
    ) -> GmailThreadDetailDAO:
        """Read up to 100 messages while retaining the provider's total conversation length.

        Args:
            access_token (str): Current credential, never cached.
            thread_id (str): Gmail conversation identifier.
            max_body_chars_per_message (int): Per-message decoded character cap.

        Returns:
            GmailThreadDetailDAO: Conversation-order messages and truthful truncation counts.

        Raises:
            ValueError: The requested ID is invalid.
            ConnectorReauthRequiredError: Google rejects the credential.
            ConnectorScopeError: Google denies access.
            ConnectorTransportError: HTTP, response validation or MIME decoding failure.
        """
        validate_gmail_id(thread_id)
        response: dict[str, object] = await self._request(
            access_token=access_token, path=f"/threads/{thread_id}", params=[("format", "full")]
        )
        messages: list[dict[str, object]] = self._message_objects(response=response)
        try:
            return GmailThreadDetailDAO.model_validate(
                {
                    "thread_id": response.get("id"),
                    "history_id": response.get("historyId"),
                    "message_count": min(len(messages), MAX_GMAIL_THREAD_MESSAGES),
                    "total_messages_in_thread": len(messages),
                    "messages_truncated": len(messages) > MAX_GMAIL_THREAD_MESSAGES,
                    "messages": tuple(
                        self._detail(response=message, max_body_chars=max_body_chars_per_message)
                        for message in messages[:MAX_GMAIL_THREAD_MESSAGES]
                    ),
                }
            )
        except ValidationError:
            raise ConnectorTransportError("malformed_provider_response") from None

    async def get_thread_metadata(self, *, access_token: str, thread_id: str) -> GmailThreadMetadataDAO:
        """Read bounded reply metadata, refusing oversized conversations before preparation.

        Args:
            access_token (str): Current credential, never cached.
            thread_id (str): Gmail conversation identifier.

        Returns:
            GmailThreadMetadataDAO: At most 500 messages with reply-routing headers.

        Raises:
            ValueError: The requested ID is invalid.
            ConnectorReauthRequiredError: Google rejects the credential.
            ConnectorScopeError: Google denies access.
            ConnectorTransportError: HTTP, schema or size failure, including over 500 messages.
        """
        validate_gmail_id(thread_id)
        response: dict[str, object] = await self._request(
            access_token=access_token,
            path=f"/threads/{thread_id}",
            params=self._metadata_params(headers=_REPLY_HEADERS),
        )
        messages: list[dict[str, object]] = self._message_objects(response=response)
        if len(messages) > MAX_GMAIL_THREAD_METADATA_MESSAGES:
            raise ConnectorTransportError("thread_too_large")
        try:
            return GmailThreadMetadataDAO.model_validate(
                {
                    "thread_id": response.get("id"),
                    "messages": tuple(
                        GmailThreadHeaderMessageDAO.model_validate(self._header_values(response=message))
                        for message in messages
                    ),
                }
            )
        except ValidationError:
            raise ConnectorTransportError("malformed_provider_response") from None

    async def create_draft(
        self, *, access_token: str, raw_b64url: str, client_message_id: str
    ) -> GmailWireDraftResponseDAO:
        """Submit frozen MIME once; malformed acknowledgement means uncertain draft outcome.

        Args:
            access_token (str): Current credential, used only for this request.
            raw_b64url (str): Previously prepared RFC message bytes encoded as base64url.
            client_message_id (str): Frozen RFC Message-ID for manual reconciliation.

        Returns:
            GmailWireDraftResponseDAO: Validated provider acknowledgement, not a delivery receipt.

        Raises:
            GmailUncertainWriteError: Dispatch lacks a valid acknowledgement; never retry blindly.
            ConnectorReauthRequiredError: Google rejects the credential.
            ConnectorScopeError: Google denies access.
            ConnectorConfigError: Google rejects the submitted message.
            ConnectorTransportError: Other explicit HTTP rejection, including rate limits.
            asyncio.CancelledError: Cancellation propagates without retry after possible dispatch.
        """
        response: dict[str, object] = await self._request(
            access_token=access_token,
            path="/drafts",
            payload={"message": {"raw": raw_b64url}},
            write_kind="draft",
            client_message_id=client_message_id,
        )
        try:
            message: object = response.get("message")
            if not isinstance(message, dict):
                raise ValueError("Missing message")
            return GmailWireDraftResponseDAO.model_validate(
                {
                    "draft_id": response.get("id"),
                    "message_id": message.get("id"),
                    "thread_id": message.get("threadId"),
                }
            )
        except (ValidationError, ValueError):
            raise GmailUncertainWriteError(
                error_code="uncertain_draft_malformed_response", client_message_id=client_message_id
            ) from None

    async def send_message(
        self, *, access_token: str, raw_b64url: str, client_message_id: str, thread_id: Optional[str] = None
    ) -> GmailWireSendResponseDAO:
        """Submit frozen standalone or threaded MIME once, never retrying uncertainty.

        Args:
            access_token (str): Current credential, used only for this request.
            raw_b64url (str): Previously prepared RFC message bytes encoded as base64url.
            client_message_id (str): Frozen RFC Message-ID for manual reconciliation.
            thread_id (Optional[str]): Existing conversation, or None for standalone mail.
                Defaults to None.

        Returns:
            GmailWireSendResponseDAO: Validated provider acknowledgement.

        Raises:
            ValueError: The supplied thread ID is invalid before dispatch.
            GmailUncertainWriteError: Dispatch lacks a valid acknowledgement; never retry blindly.
            ConnectorReauthRequiredError: Google rejects the credential.
            ConnectorScopeError: Google denies access.
            ConnectorConfigError: Google rejects the submitted message.
            ConnectorTransportError: Other explicit HTTP rejection, including rate limits.
            asyncio.CancelledError: Cancellation propagates without retry after possible dispatch.
        """
        payload: dict[str, object] = {"raw": raw_b64url}
        if thread_id is not None:
            payload["threadId"] = validate_gmail_id(thread_id)
        response: dict[str, object] = await self._request(
            access_token=access_token,
            path="/messages/send",
            payload=payload,
            write_kind="send",
            client_message_id=client_message_id,
        )
        try:
            return GmailWireSendResponseDAO.model_validate(
                {
                    "message_id": response.get("id"),
                    "thread_id": response.get("threadId"),
                    "label_ids": response.get("labelIds", []),
                }
            )
        except ValidationError:
            raise GmailUncertainWriteError(
                error_code="uncertain_send_malformed_response", client_message_id=client_message_id
            ) from None

    @staticmethod
    def _metadata_params(*, headers: tuple[str, ...]) -> list[tuple[str, str]]:
        """Build repeated metadataHeaders query parameters without collapsing their values."""
        return [("format", "metadata"), *(("metadataHeaders", header) for header in headers)]

    @staticmethod
    def _message_objects(*, response: dict[str, object]) -> list[dict[str, object]]:
        """Validate every returned message and thread ID before any follow-up URL."""
        messages: object = response.get("messages", [])
        if not isinstance(messages, list):
            raise ConnectorTransportError("malformed_provider_response")
        validated: list[dict[str, object]] = []
        try:
            for message in messages:
                if not isinstance(message, dict):
                    raise ValueError("Invalid message")
                for key in ("id", "threadId"):
                    value: object = message.get(key)
                    if not isinstance(value, str):
                        raise ValueError("Missing ID")
                    validate_gmail_id(value)
                validated.append(message)
        except ValueError:
            raise ConnectorTransportError("malformed_provider_response") from None
        return validated

    @staticmethod
    def _header_values(*, response: dict[str, object]) -> dict[str, object]:
        """Normalize provider headers into the shared message vocabulary."""
        payload: object = response.get("payload", {})
        if not isinstance(payload, dict):
            raise ConnectorTransportError("malformed_provider_response")
        headers: dict[str, str] = GmailMimeCodec.read_headers(payload=payload)
        return {
            "message_id": response.get("id"),
            "thread_id": response.get("threadId"),
            "rfc822_message_id": headers.get("message-id"),
            "references": headers.get("references"),
            "sender": headers.get("from"),
            "to": headers.get("to"),
            "cc": headers.get("cc"),
            "reply_to": headers.get("reply-to"),
            "subject": headers.get("subject"),
        }

    @classmethod
    def _detail(cls, *, response: dict[str, object], max_body_chars: int) -> GmailMessageDetailDAO:
        """Normalize and decode a full message without exposing raw schema failures."""
        try:
            decoded: DecodedGmailMessageDAO = GmailMimeCodec.decode_message_payload(
                raw_message=response, max_body_chars=max_body_chars
            )
            return GmailMessageDetailDAO.model_validate(
                {
                    **cls._header_values(response=response),
                    **decoded.model_dump(),
                    "date": cls._message_date(response=response),
                    "snippet": response.get("snippet", ""),
                    "label_ids": response.get("labelIds", []),
                }
            )
        except ValidationError:
            raise ConnectorTransportError("malformed_provider_response") from None

    @staticmethod
    def _message_date(*, response: dict[str, object]) -> Optional[str]:
        """Preserve the provider Date header without adding fields to reply metadata."""
        payload: object = response.get("payload", {})
        if not isinstance(payload, dict):
            raise ConnectorTransportError("malformed_provider_response")
        return GmailMimeCodec.read_headers(payload=payload).get("date")

    @classmethod
    def _summary(cls, *, response: dict[str, object]) -> GmailMessageSummaryDAO:
        """Normalize search metadata without downloading or returning a message body."""
        values: dict[str, object] = cls._header_values(response=response)
        try:
            return GmailMessageSummaryDAO.model_validate(
                {
                    "message_id": values["message_id"],
                    "thread_id": values["thread_id"],
                    "sender": values["sender"],
                    "recipients": values["to"],
                    "subject": values["subject"],
                    "date": cls._message_date(response=response),
                    "snippet": response.get("snippet", ""),
                    "label_ids": response.get("labelIds", []),
                }
            )
        except ValidationError:
            raise ConnectorTransportError("malformed_provider_response") from None
