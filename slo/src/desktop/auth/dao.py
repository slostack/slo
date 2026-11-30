"""Data contracts for desktop provider sign-in (113.a.2.8 §9.3).

ProviderAuthenticationListDAO answers list_provider_authentications. SignInUpdateDAO is the
payload of each authentication_update event. Neither carries a secret: the API key, the pasted
authorization response and the browser authorize URL never reach these models' repr or the wire,
except that the authorize URL travels inside SignInUpdateDAO to main only.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.auth.credential_dao import AuthType, CredentialSource, ProviderName
from src.auth.oauth_failure import OAuthFailureCode
from src.desktop.protocol import SignInMethod

__all__ = [
    "AuthenticationState",
    "ProviderAuthenticationDAO",
    "ProviderAuthenticationListDAO",
    "SignInFailureCode",
    "SignInMethod",
    "SignInStage",
    "SignInUpdateDAO",
]

AuthenticationState = Literal["signed_in", "signed_out", "expired"]
"""Sign-in status of one provider, as §4.1 defines it."""

SignInStage = Literal[
    "browser_authorization",
    "device_authorization",
    "callback_unavailable",
    "verifying",
    "succeeded",
    "failed",
]
"""One step of a sign-in attempt. ``succeeded`` and ``failed`` are terminal."""

SignInFailureCode = Literal[OAuthFailureCode, "openrouter_not_verified", "credential_store_unavailable"]
"""Failure code of a failed sign-in: the §5 OAuth codes plus the two desktop-only codes."""


class ProviderAuthenticationDAO(BaseModel):
    """Sign-in status of one provider. Never carries the credential or its secret."""

    model_config = ConfigDict(frozen=True)

    provider: ProviderName = Field(description="Provider this status describes.")
    display_name: str = Field(description="Label shown to the person, from PROVIDER_DISPLAY_NAMES.")
    methods: list[SignInMethod] = Field(
        description="Sign-in methods offered, browser and device first, api_key last."
    )
    state: AuthenticationState = Field(description="signed_in, signed_out or expired.")
    source: Optional[CredentialSource] = Field(default=None, description="Where the credential came from.")
    auth_type: Optional[AuthType] = Field(default=None, description="How the credential was obtained.")
    subject: Optional[str] = Field(default=None, description="Email or user id of an OAuth credential.")
    expires_at: Optional[datetime] = Field(default=None, description="Expiry of the access token, if any.")
    notice: Optional[str] = Field(default=None, description="Fixed operator notice, if any.")


class ProviderAuthenticationListDAO(BaseModel):
    """Sign-in status of every provider, in PROVIDER_DISPLAY_NAMES order."""

    model_config = ConfigDict(frozen=True)

    providers: list[ProviderAuthenticationDAO] = Field(description="One row per provider.")


class SignInUpdateDAO(BaseModel):
    """One event about a sign-in attempt: an instruction to show, progress, or its outcome."""

    model_config = ConfigDict(frozen=True)

    attempt_id: UUID = Field(description="Renderer-generated id of the attempt this update belongs to.")
    provider: ProviderName = Field(description="Provider the attempt signs in to.")
    method: SignInMethod = Field(description="Method the attempt uses.")
    stage: SignInStage = Field(description="Step this update reports.")
    authorization_page_url: Optional[str] = Field(
        default=None,
        repr=False,
        description="Authorize or verification page. Main only: never forwarded to the renderer.",
    )
    redirect_uri: Optional[str] = Field(default=None, description="Loopback redirect shown as text.")
    user_code: Optional[str] = Field(default=None, description="Device user code to type on the page.")
    verification_uri: Optional[str] = Field(default=None, description="Device verification page.")
    expires_in_seconds: Optional[int] = Field(
        default=None,
        ge=1,
        description="Lifetime of the device code. At least 1: the desktop drops a frame with 0 or less.",
    )
    subject: Optional[str] = Field(default=None, description="Subject of the saved OAuth credential.")
    message: Optional[str] = Field(default=None, description="Fixed, safe message for the person.")
    failure_code: Optional[SignInFailureCode] = Field(default=None, description="Set on a failed stage only.")
