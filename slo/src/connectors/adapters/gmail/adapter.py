"""Gmail protocol adapter composing shared authentication, REST and pure MIME owners."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Optional

import httpx
from pydantic import BaseModel, ValidationError

from src.connectors.adapters.gmail.client import GmailAPIClient
from src.connectors.adapters.gmail.dao import (
    GMAIL_SCOPE_READONLY,
    GMAIL_SCOPE_COMPOSE,
    GMAIL_SCOPE_SEND,
    GmailSearchMessagesInputDAO,
    GmailGetMessageInputDAO,
    GmailGetThreadInputDAO,
    GmailCreateDraftInputDAO,
    GmailSendMessageInputDAO,
    GmailReplyToThreadInputDAO,
    GmailDraftResultDAO,
    GmailSearchResultDAO,
    GmailMessageDetailDAO,
    GmailThreadDetailDAO,
    GmailSendResultDAO,
    EncodedGmailMessageDAO,
    ComputedReplyHeadersDAO,
    GmailThreadMetadataDAO,
    GmailThreadHeaderMessageDAO,
)
from src.connectors.adapters.gmail.mime import GmailMimeCodec
from src.connectors.adapters.google_auth import GoogleAuthHelper
from src.connectors.dao import (
    ConnectorDescriptorDAO,
    ConnectorAuthMethod,
    ConnectorTransportMode,
    ConnectorActionClass,
    ConnectorActionSpecDAO,
    AdapterAuthRequestDAO,
    AuthResultDAO,
    RefreshResultDAO,
    ConnectorExecutionContextDAO,
    AdapterPreparedActionDAO,
    PreparedActionDAO,
    ConnectorActionResultDAO,
    ActionConfirmationPreviewDAO,
    ConfirmationPreviewFieldDAO,
    ConfirmationPreviewContentSectionDAO,
    canonical_json_bytes,
)
from src.connectors.errors import ConnectorConfigError, ConnectorTransportError, UnknownConnectorActionError
from src.connectors.protocol import AuthCallbacksProtocol

_INPUTS: dict[str, type[BaseModel]] = {
    "gmail_search_messages": GmailSearchMessagesInputDAO,
    "gmail_get_message": GmailGetMessageInputDAO,
    "gmail_get_thread": GmailGetThreadInputDAO,
    "gmail_create_draft": GmailCreateDraftInputDAO,
    "gmail_send_message": GmailSendMessageInputDAO,
    "gmail_reply_to_thread": GmailReplyToThreadInputDAO,
}
_SCOPES: dict[str, tuple[str, ...]] = {
    "gmail_search_messages": (GMAIL_SCOPE_READONLY,),
    "gmail_get_message": (GMAIL_SCOPE_READONLY,),
    "gmail_get_thread": (GMAIL_SCOPE_READONLY,),
    "gmail_create_draft": (GMAIL_SCOPE_COMPOSE,),
    "gmail_send_message": (GMAIL_SCOPE_SEND,),
    "gmail_reply_to_thread": (GMAIL_SCOPE_READONLY, GMAIL_SCOPE_SEND),
}
_READ_ACTIONS: frozenset[str] = frozenset(("gmail_search_messages", "gmail_get_message", "gmail_get_thread"))
_RECONCILIATION_GUIDANCE: str = (
    "If the outcome is uncertain, Do not blindly resend: check Sent mail first with "
    "gmail_search_messages query 'in:sent rfc822msgid:<client_message_id>'."
)
_DESCRIPTIONS: dict[str, str] = {
    "gmail_search_messages": (
        "Search the connected Gmail mailbox using Gmail search syntax (for example "
        "'in:inbox is:unread newer_than:7d'). Returns up to max_results message summaries with "
        "message/thread IDs, From, To, Subject, Date and snippet; read bodies with gmail_get_message "
        "or gmail_get_thread."
    ),
    "gmail_get_message": (
        "Read one Gmail message by message_id: headers, decoded text body bounded by max_body_chars, "
        "and attachment metadata (attachments are never downloaded)."
    ),
    "gmail_get_thread": (
        "Read one Gmail conversation by thread_id in order (up to 100 decoded messages), for example to "
        "check whether the latest message was answered."
    ),
    "gmail_create_draft": (
        "Create a standalone Gmail draft from the connected account without sending it. Requires "
        "operator confirmation unless policy allows it. To answer an existing conversation use "
        "gmail_reply_to_thread."
    ),
    "gmail_send_message": (
        "Send a new standalone email from the connected account. Requires operator confirmation unless "
        "policy allows it. " + _RECONCILIATION_GUIDANCE
    ),
    "gmail_reply_to_thread": (
        "Reply inside an existing Gmail thread with correct In-Reply-To/References threading; recipients "
        "come from the target message (reply_all adds its other recipients). Requires operator "
        "confirmation unless policy allows it. " + _RECONCILIATION_GUIDANCE
    ),
}
_READ_PREVIEW_LABELS: dict[str, str] = {
    "query": "Query",
    "max_results": "Max Results",
    "page_token": "Page Token",
    "include_spam_trash": "Include Spam/Trash",
    "message_id": "Message ID",
    "max_body_chars": "Max Body Chars",
    "thread_id": "Thread ID",
    "max_body_chars_per_message": "Max Body Chars Per Message",
}


class GmailConnectorAdapter:
    """Translate the foundation adapter protocol into Gmail operations, never reading SQLite."""

    def __init__(
        self,
        *,
        google_auth: Optional[GoogleAuthHelper] = None,
        client: Optional[GmailAPIClient] = None,
        base_url: str = "https://gmail.googleapis.com",
        timeout_seconds: float = 30.0,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        """Capture inert collaborators; only defaults created here are closed here.

        Args:
            google_auth (Optional[GoogleAuthHelper]): Borrowed Google auth owner. Defaults to a new helper.
            client (Optional[GmailAPIClient]): Borrowed Gmail transport. Defaults to a new client.
            base_url (str): Default client's origin. Defaults to Google's Gmail origin.
            timeout_seconds (float): Default client's request timeout. Defaults to 30.0 seconds.
            http_client (Optional[httpx.AsyncClient]): Borrowed pool for default collaborators.
                Defaults to None, allowing each collaborator to allocate its own pool lazily.

        Raises:
            ValueError: Default client configuration is invalid.
        """
        self._owns_google_auth: bool = google_auth is None
        self._owns_client: bool = client is None
        self._google_auth: GoogleAuthHelper = google_auth or GoogleAuthHelper(http_client=http_client)
        self._client: GmailAPIClient = client or GmailAPIClient(
            base_url=base_url, timeout_seconds=timeout_seconds, http_client=http_client
        )

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Declare Gmail's shared Google account and read-only default grant."""
        return ConnectorDescriptorDAO(
            connector_id="gmail",
            display_name="Gmail",
            provider_key="google",
            supported_auth_methods=(ConnectorAuthMethod.OAUTH_PKCE,),
            default_transport_mode=ConnectorTransportMode.NATIVE,
            default_scopes=(GMAIL_SCOPE_READONLY, GMAIL_SCOPE_COMPOSE, GMAIL_SCOPE_SEND),
        )

    def actions(self) -> tuple[ConnectorActionSpecDAO, ...]:
        """Publish six strict schemas, each with one cumulative (AND) accepted scope set."""
        return tuple(
            ConnectorActionSpecDAO(
                action_id=action_id,
                description=_DESCRIPTIONS[action_id],
                action_class=(
                    ConnectorActionClass.READ if action_id in _READ_ACTIONS else ConnectorActionClass.MUTATING
                ),
                accepted_scope_sets=(_SCOPES[action_id],),
                requires_preparation_read=action_id == "gmail_reply_to_thread",
                input_json_schema=model.model_json_schema(),
            )
            for action_id, model in _INPUTS.items()
        )

    async def authenticate(
        self, *, request: AdapterAuthRequestDAO, callbacks: AuthCallbacksProtocol
    ) -> AuthResultDAO:
        """Delegate consent and verified identity to GoogleAuthHelper before service publication.

        Args:
            request (AdapterAuthRequestDAO): Foundation's cumulative-scope authentication request.
            callbacks (AuthCallbacksProtocol): Operator consent presentation and redirect input.

        Returns:
            AuthResultDAO: Verified identity, actual grants and uncommitted credential.

        Raises:
            ConnectorConfigError: Gmail config is nonempty or Google client ID is missing.
            ConnectorAuthError: Callback, exchange or identity validation fails.
            ConnectorTransportError: Token exchange fails at the network boundary.
            asyncio.CancelledError: Operator cancellation; no credential is published here.
        """
        if request.config:
            raise ConnectorConfigError("gmail_config_not_supported")
        return await self._google_auth.authenticate(request=request, callbacks=callbacks)

    async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
        """Return a new Google credential for foundation CAS publication.

        Args:
            context (ConnectorExecutionContextDAO): Current committed identity and credential.

        Returns:
            RefreshResultDAO: Next credential generation and optional updated grants/expiry.

        Raises:
            ConnectorConfigError: Google client configuration is missing.
            ConnectorReauthRequiredError: Refresh token is absent or rejected.
            ConnectorAuthError: Google returns malformed token data.
            ConnectorTransportError: The one refresh request fails.
        """
        return await self._google_auth.refresh(context=context)

    async def revoke(self, *, context: ConnectorExecutionContextDAO) -> None:
        """Revoke the shared Google token after foundation shared-account authorization.

        Args:
            context (ConnectorExecutionContextDAO): Credential selected by the teardown owner.

        Raises:
            ConnectorConfigError: Google client configuration is missing.
            ConnectorTransportError: Remote revocation fails; local cleanup belongs to the service.
        """
        await self._google_auth.revoke(context=context)

    async def close(self) -> None:
        """Release owned collaborators only, including auth if client closure raises."""
        try:
            if self._owns_client:
                await self._client.close()
        finally:
            if self._owns_google_auth:
                await self._google_auth.close()

    @staticmethod
    def _validate_arguments(*, action_id: str, arguments: Mapping[str, object]) -> BaseModel:
        """Validate strict action inputs without exposing rejected values in exceptions."""
        model: Optional[type[BaseModel]] = _INPUTS.get(action_id)
        if model is None:
            raise UnknownConnectorActionError("unknown_gmail_action")
        try:
            return model.model_validate(arguments)
        except ValidationError:
            raise ConnectorConfigError("invalid_gmail_arguments") from None

    async def prepare_action(
        self, *, context: ConnectorExecutionContextDAO, action_id: str, arguments: Mapping[str, object]
    ) -> AdapterPreparedActionDAO:
        """Freeze reads without HTTP or encode one mutation, fetching metadata only for replies.

        Args:
            context (ConnectorExecutionContextDAO): Verified sender and current credential.
            action_id (str): One of the six declared Gmail actions.
            arguments (Mapping[str, object]): Raw inputs validated against the action's strict DAO.

        Returns:
            AdapterPreparedActionDAO: Canonical inputs, immutable wire JSON and complete preview.

        Raises:
            UnknownConnectorActionError: The action is not declared.
            ConnectorConfigError: Inputs or required reply headers are invalid.
            ConnectorTransportError: Reply metadata fails or the thread is empty.
            ConnectorReauthRequiredError: Google rejects the metadata credential.
            ConnectorScopeError: Google denies the metadata read.
            ValueError: Verified sender or threading fields cannot be MIME encoded.
        """
        inputs: BaseModel = self._validate_arguments(action_id=action_id, arguments=arguments)
        if action_id in _READ_ACTIONS:
            values: dict[str, object] = inputs.model_dump(mode="json")
            return self._prepared(
                action_id=action_id,
                arguments=values,
                wire_plan={"operation": action_id.removeprefix("gmail_"), **values},
                fields={
                    _READ_PREVIEW_LABELS[key]: str(value)
                    for key, value in values.items()
                    if value is not None
                },
                body=None,
            )
        if isinstance(inputs, GmailReplyToThreadInputDAO):
            return await self._prepare_reply(context=context, inputs=inputs)
        if not isinstance(inputs, GmailCreateDraftInputDAO):
            raise ConnectorConfigError("invalid_gmail_arguments")
        encoded: EncodedGmailMessageDAO = GmailMimeCodec.build_raw_message(
            sender_email=context.connection.account_label, **inputs.model_dump()
        )
        return self._prepared_message(
            action_id=action_id,
            arguments=inputs.model_dump(mode="json"),
            encoded=encoded,
            body=inputs.body,
            body_format=inputs.body_format,
        )

    async def _prepare_reply(
        self, *, context: ConnectorExecutionContextDAO, inputs: GmailReplyToThreadInputDAO
    ) -> AdapterPreparedActionDAO:
        """Resolve one target and freeze its mandatory RFC threading headers and recipients."""
        thread: GmailThreadMetadataDAO = await self._client.get_thread_metadata(
            access_token=context.credential.access_token or "", thread_id=inputs.thread_id
        )
        if not thread.messages:
            raise ConnectorTransportError("empty_thread")
        target: GmailThreadHeaderMessageDAO = thread.messages[-1]
        if inputs.reply_to_message_id is not None:
            selected: Optional[GmailThreadHeaderMessageDAO] = next(
                (message for message in thread.messages if message.message_id == inputs.reply_to_message_id),
                None,
            )
            if selected is None:
                raise ConnectorConfigError("message_not_in_thread")
            target = selected
        headers: ComputedReplyHeadersDAO = GmailMimeCodec.build_reply_headers(
            target=target,
            authenticated_email=context.connection.account_label,
            reply_all=inputs.reply_all,
            extra_cc=inputs.cc,
            extra_bcc=inputs.bcc,
        )
        encoded: EncodedGmailMessageDAO = GmailMimeCodec.build_raw_message(
            sender_email=context.connection.account_label,
            **headers.model_dump(),
            body=inputs.body,
            body_format=inputs.body_format,
        )
        return self._prepared_message(
            action_id="gmail_reply_to_thread",
            arguments=inputs.model_dump(mode="json"),
            encoded=encoded,
            body=inputs.body,
            body_format=inputs.body_format,
            thread_id=inputs.thread_id,
            reply_to_message_id=target.message_id,
        )

    @classmethod
    def _prepared_message(
        cls,
        *,
        action_id: str,
        arguments: dict[str, object],
        encoded: EncodedGmailMessageDAO,
        body: str,
        body_format: str,
        thread_id: Optional[str] = None,
        reply_to_message_id: Optional[str] = None,
    ) -> AdapterPreparedActionDAO:
        """Freeze exact MIME bytes alongside all recipients and full canonical body."""
        plan: dict[str, object] = {
            "operation": action_id.removeprefix("gmail_"),
            "raw_b64url": encoded.raw_b64url,
            "client_message_id": encoded.client_message_id,
        }
        recipients: dict[str, tuple[str, ...]] = {"To": encoded.to, "Cc": encoded.cc, "Bcc": encoded.bcc}
        fields: dict[str, str] = {
            "From": encoded.sender_email,
            **{label: ", ".join(mailboxes) for label, mailboxes in recipients.items() if mailboxes},
            "Subject": encoded.subject,
            "Body Format": body_format,
        }
        if thread_id:
            plan["thread_id"] = thread_id
            fields["Thread ID"] = thread_id
            fields["Reply To Message ID"] = reply_to_message_id or ""
        return cls._prepared(
            action_id=action_id,
            arguments=arguments,
            wire_plan=plan,
            fields=fields,
            body=body.replace("\r\n", "\n").replace("\r", "\n"),
            body_format=body_format,
        )

    @staticmethod
    def _prepared(
        *,
        action_id: str,
        arguments: dict[str, object],
        wire_plan: dict[str, object],
        fields: dict[str, str],
        body: Optional[str],
        body_format: str = "plain",
    ) -> AdapterPreparedActionDAO:
        """Build immutable plan strings and complete previews; foundation owns approval and redaction."""
        sections: tuple[ConfirmationPreviewContentSectionDAO, ...] = ()
        if body is not None:
            sections = (
                ConfirmationPreviewContentSectionDAO(
                    title="Body",
                    content=body,
                    content_format="html" if body_format == "html" else "plain",
                    char_count=len(body),
                    byte_count=len(body.encode("utf-8")),
                    content_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
                ),
            )
        headline: str = {
            "gmail_search_messages": "Search Gmail messages",
            "gmail_get_message": "Read Gmail message",
            "gmail_get_thread": "Read Gmail thread",
            "gmail_create_draft": "Create Gmail draft",
            "gmail_send_message": "Send Gmail message",
            "gmail_reply_to_thread": "Reply to Gmail thread",
        }[action_id]
        displayed: str = (
            headline
            + "".join(key + value for key, value in fields.items())
            + ("Body" + body if body is not None else "")
        )
        return AdapterPreparedActionDAO(
            connector_id="gmail",
            action_id=action_id,
            canonical_arguments_json=canonical_json_bytes(value=arguments).decode("utf-8"),
            wire_plan_json=canonical_json_bytes(value=wire_plan).decode("utf-8"),
            audit_summary_redacted=headline,
            confirmation_preview=ActionConfirmationPreviewDAO(
                headline=headline,
                target_fields=tuple(
                    ConfirmationPreviewFieldDAO(label=key, value=value) for key, value in fields.items()
                ),
                content_sections=sections,
                total_chars=len(displayed),
                total_bytes=len(displayed.encode("utf-8")),
                is_oversized=len(displayed) > 65536,
            ),
        )

    async def execute(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Optional[Mapping[str, object]] = None,
        prepared_action: Optional[PreparedActionDAO] = None,
    ) -> ConnectorActionResultDAO:
        """Dispatch raw reads or an integrity-checked frozen plan; never re-prepare a write.

        The service owns permission, confirmation and audit. This adapter checks dispatch
        shape and integrity, not operator approval; writes are single-attempt.

        Args:
            context (ConnectorExecutionContextDAO): Current admitted credential and binding.
            action_id (str): Declared Gmail action matching any prepared plan.
            arguments (Optional[Mapping[str, object]]): Raw read inputs. Defaults to None.
            prepared_action (Optional[PreparedActionDAO]): Finalized plan, required for writes
                and mutually exclusive with arguments. Defaults to None.

        Returns:
            ConnectorActionResultDAO: Typed result, safe summary, warnings and reconciliation IDs.

        Raises:
            UnknownConnectorActionError: The action is not declared.
            ConnectorConfigError: Dispatch shape, action match or inputs are invalid.
            ConnectorStaleAuthorizationError: Prepared bytes fail integrity verification.
            ConnectorReauthRequiredError: Google rejects the credential.
            ConnectorScopeError: Google denies access.
            ConnectorTransportError: Read failure or explicit provider rejection.
            ConnectorUncertainWriteError: A write lacks a trustworthy acknowledgement.
            asyncio.CancelledError: Cancellation propagates without retrying a possible write.
        """
        if action_id not in _INPUTS:
            raise UnknownConnectorActionError("unknown_gmail_action")
        PreparedActionDAO.validate_dispatch_contract(
            action_class=(
                ConnectorActionClass.READ if action_id in _READ_ACTIONS else ConnectorActionClass.MUTATING
            ),
            arguments=arguments,
            prepared_action=prepared_action,
        )
        plan: dict[str, object] = {}
        if prepared_action is not None:
            if prepared_action.connector_id != "gmail" or prepared_action.action_id != action_id:
                raise ConnectorConfigError("prepared_action_mismatch")
            prepared_action.verify_integrity()
            plan = json.loads(prepared_action.wire_plan_json)
            if plan.pop("operation", None) != action_id.removeprefix("gmail_"):
                raise ConnectorConfigError("prepared_action_mismatch")
        if action_id in _READ_ACTIONS:
            inputs: BaseModel = self._validate_arguments(
                action_id=action_id, arguments=plan if prepared_action else arguments or {}
            )
            output: GmailSearchResultDAO | GmailMessageDetailDAO | GmailThreadDetailDAO = (
                await self._execute_read(context=context, inputs=inputs)
            )
            return ConnectorActionResultDAO(
                connector_id="gmail",
                action_id=action_id,
                summary=self._read_summary(output=output),
                data=output.model_dump(mode="json"),
                warnings=self._read_warnings(output=output),
            )
        return await self._execute_write(context=context, action_id=action_id, plan=plan)

    @staticmethod
    def _read_summary(*, output: GmailSearchResultDAO | GmailMessageDetailDAO | GmailThreadDetailDAO) -> str:
        """Describe the returned count or validated identifier without message content."""
        if isinstance(output, GmailSearchResultDAO):
            return f"Found {len(output.messages)} Gmail message(s)"
        if isinstance(output, GmailMessageDetailDAO):
            return f"Retrieved Gmail message {output.message_id}"
        return (
            f"Retrieved Gmail thread {output.thread_id} "
            f"({output.message_count}/{output.total_messages_in_thread} messages)"
        )

    @staticmethod
    def _read_warnings(
        *, output: GmailSearchResultDAO | GmailMessageDetailDAO | GmailThreadDetailDAO
    ) -> tuple[str, ...]:
        """Flatten conversation diagnostics in first-seen order without duplicating warnings."""
        if isinstance(output, GmailMessageDetailDAO):
            return output.warnings
        if isinstance(output, GmailThreadDetailDAO):
            return tuple(
                dict.fromkeys(warning for message in output.messages for warning in message.warnings)
            )
        return ()

    async def _execute_read(
        self, *, context: ConnectorExecutionContextDAO, inputs: BaseModel
    ) -> GmailSearchResultDAO | GmailMessageDetailDAO | GmailThreadDetailDAO:
        """Dispatch one validated read to the REST owner."""
        token: str = context.credential.access_token or ""
        if isinstance(inputs, GmailSearchMessagesInputDAO):
            return await self._client.search_messages(access_token=token, **inputs.model_dump())
        if isinstance(inputs, GmailGetMessageInputDAO):
            return await self._client.get_message(access_token=token, **inputs.model_dump())
        if isinstance(inputs, GmailGetThreadInputDAO):
            return await self._client.get_thread(access_token=token, **inputs.model_dump())
        raise ConnectorConfigError("invalid_gmail_arguments")

    async def _execute_write(
        self, *, context: ConnectorExecutionContextDAO, action_id: str, plan: dict[str, object]
    ) -> ConnectorActionResultDAO:
        """Transmit frozen MIME bytes once and preserve reconciliation IDs in the result."""
        raw: object = plan.get("raw_b64url")
        client_message_id: object = plan.get("client_message_id")
        thread_id: object = plan.get("thread_id")
        if (
            not isinstance(raw, str)
            or not isinstance(client_message_id, str)
            or (thread_id is not None and not isinstance(thread_id, str))
        ):
            raise ConnectorConfigError("invalid_gmail_wire_plan")
        context.reconciliation_ids["client_message_id"] = client_message_id
        token: str = context.credential.access_token or ""
        output: GmailDraftResultDAO | GmailSendResultDAO
        if action_id == "gmail_create_draft":
            draft = await self._client.create_draft(
                access_token=token, raw_b64url=raw, client_message_id=client_message_id
            )
            output = GmailDraftResultDAO(**draft.model_dump(), client_message_id=client_message_id)
            summary: str = f"Created Gmail draft {output.draft_id}"
        else:
            sent = await self._client.send_message(
                access_token=token, raw_b64url=raw, client_message_id=client_message_id, thread_id=thread_id
            )
            output = GmailSendResultDAO(**sent.model_dump(), client_message_id=client_message_id)
            summary = (
                f"Replied to Gmail thread {output.thread_id} with message {output.message_id}"
                if action_id == "gmail_reply_to_thread"
                else f"Sent Gmail message {output.message_id}"
            )
        return ConnectorActionResultDAO(
            connector_id="gmail",
            action_id=action_id,
            summary=summary,
            data=output.model_dump(mode="json"),
            reconciliation_ids={
                key: value
                for key, value in output.model_dump().items()
                if key.endswith("_id") and isinstance(value, str)
            },
        )
