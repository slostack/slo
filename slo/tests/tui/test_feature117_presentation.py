"""Feature117 presentation: displayed effort follows the next request's lane.

Terra with ``/reasoning off`` sends ``none`` on an OpenAI Platform API key
and ``low`` on ChatGPT/Codex OAuth (117.c.1). These journeys prove the
startup notice, ``/reasoning`` note and usage status bar show that path's
effort, predict unbuilt sessions from the current credential, and survive a
corrupt credential store without crashing or leaking a token.
"""

import json
from pathlib import Path
from typing import Optional
from unittest.mock import patch

import pytest

from src.agents.model_catalog.service import ModelCatalogService
from src.agents.reasoning_capabilities import resolve_reasoning_config
from src.auth.credential_dao import AuthType, CredentialDAO, ProviderName
from src.auth.credential_resolver import CredentialResolver
from src.auth.credential_store import CredentialStore

_REAL_RESOLVE = CredentialResolver.resolve


@pytest.fixture(autouse=True)
def real_presentation_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo the TUI-wide auth fake so synthetic stores govern the lane."""
    monkeypatch.setattr(CredentialResolver, "resolve", _REAL_RESOLVE)


@pytest.fixture(autouse=True)
def provider_catalog_without_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep provider-only presentation independent of optional local routes."""
    monkeypatch.setenv(name="SLO_CLAUDE_BRIDGE_ENABLED", value="0")


from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.tui.app import SloTUI
from src.tui.slash_router import SlashRouter
from src.tui.widgets.usage_status_bar import UsageStatusBar
from tests.agents.providers.test_openai_codex import _build_jwt, _oauth_cred
from tests.auth.test_credential_resolver import _reload_cfg
from tests.tui.authentication._painted_output import wait_until_painted

_PLATFORM_URL = "https://api.openai.com/v1/responses"
_CODEX_URL = "https://chatgpt.com/backend-api/codex/responses"


def _persist_oauth(*, store: CredentialStore, account: str, token: str) -> None:
    """Persist a synthetic OAuth credential with a ChatGPT account claim.

    Args:
        store (CredentialStore): Real store under the test's home.
        account (str): Synthetic ``chatgpt_account_id`` claim value.
        token (str): Synthetic JWT string to persist.
    """
    store.persist(
        cred=_oauth_cred(
            access_token=(
                _build_jwt(claims={"https://api.openai.com/auth": {"chatgpt_account_id": account}})
                if token == "jwt"
                else token
            )
        )
    )


def _terra_session(*, root: Path, history: bool = False, session_id: Optional[str] = None) -> SloAgentSession:
    """Build an unbuilt Terra session at reasoning ``off``.

    Args:
        root (Path): Test-owned workdir and history parent.
        history (bool): Enable the real filesystem history store.
        session_id (Optional[str]): Explicit unique session id when supplied.

    Returns:
        SloAgentSession: Session whose OpenAI client has not been built.
    """
    return SloAgentSession.build(
        config=SessionConfigDAO(
            workdir=root,
            model_name="gpt-6.1-terra",
            reasoning_level="off",
            enable_history=history,
            history_root=root / "history",
            session_id=session_id,
        )
    )


def _assert_no_secret_leak(*, text: str) -> None:
    """Assert no synthetic credential material reached user-visible text.

    Args:
        text (str): Painted text, snapshot dumps, transcripts or logs.
    """
    for sentinel in ("fixture-117-key", "fixture-117-account", "rt-test", "Bearer "):
        assert sentinel not in text


@pytest.mark.parametrize("size", [(60, 20), (120, 40)])
@pytest.mark.parametrize("lane", ["api_key", "oauth"])
async def test_terra_off_startup_and_status_bar_show_path_effort(
    isolated_slo_home: Path,
    isolated_catalog: CredentialStore,
    size: tuple[int, int],
    lane: str,
) -> None:
    """117.d.1 A1: startup notice and status bar show the next request's effort."""
    oauth = lane == "oauth"
    token = _build_jwt(claims={"https://api.openai.com/auth": {"chatgpt_account_id": "fixture-117-account"}})
    if oauth:
        _persist_oauth(store=isolated_catalog, account="fixture-117-account", token=token)
    else:
        isolated_catalog.persist(
            cred=CredentialDAO(
                provider=ProviderName.OPENAI, auth_type=AuthType.API_KEY, access_token="fixture-117-key"
            )
        )
    session = _terra_session(root=isolated_slo_home, history=True, session_id=f"117-a1-{lane}")
    app = SloTUI(session=session)
    async with app.run_test(size=size) as pilot:
        effort = "low" if oauth else "none"
        painted = await wait_until_painted(pilot=pilot, text=f"Provider detail: effort {effort}.")
        snapshot = session.usage_snapshot()
        assert snapshot.provider_effort == effort
        rendered = UsageStatusBar._render_snapshot(snapshot=snapshot)
        assert f"effort {effort}" in rendered
        _assert_no_secret_leak(text=painted)
        _assert_no_secret_leak(text=snapshot.model_dump_json())
        marker = isolated_slo_home / "history" / session.session_id / "session.json"
        assert marker.resolve().is_relative_to(isolated_slo_home.resolve())
        assert json.loads(marker.read_text())["startup_notice_shown_at"] is not None


@pytest.mark.parametrize("lane", ["none", "api_key", "oauth"])
async def test_terra_off_reasoning_note_follows_credential_path(
    isolated_slo_home: Path,
    isolated_catalog: CredentialStore,
    lane: str,
) -> None:
    """117.d.1 A2: the /reasoning note matches the current credential path."""
    if lane == "oauth":
        _persist_oauth(store=isolated_catalog, account="fixture-117-account", token="jwt")
    elif lane == "api_key":
        isolated_catalog.persist(
            cred=CredentialDAO(
                provider=ProviderName.OPENAI, auth_type=AuthType.API_KEY, access_token="fixture-117-key"
            )
        )
    session = _terra_session(root=isolated_slo_home, session_id=f"117-a2-{lane}")
    note = "low (reasoning required)" if lane == "oauth" else "none (disabled)"
    result = await SlashRouter.dispatch(line="/reasoning", session=session)
    assert result.rendered is not None
    assert "reasoning: off" in result.rendered
    assert f"effective provider effort: {note}" in result.rendered

    result = await SlashRouter.dispatch(line="/reasoning medium", session=session)
    assert session.active_reasoning_level == "medium"
    assert result.rendered is not None
    assert "effective provider effort" not in result.rendered

    result = await SlashRouter.dispatch(line="/reasoning off", session=session)
    assert session.active_reasoning_level == "off"
    assert result.rendered is not None
    assert f"effective provider effort: {note}" in result.rendered

    result = await SlashRouter.dispatch(line="/reasoning off", session=session)
    assert result.rendered is not None
    assert "reasoning already off" in result.rendered
    assert f"effective provider effort: {note}" in result.rendered
    _assert_no_secret_leak(text=result.rendered)


async def test_unbuilt_display_predicts_next_build_from_current_credential(
    isolated_slo_home: Path,
    isolated_catalog: CredentialStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """117.d.1 A3: an unbuilt display tracks env-over-store credential changes."""
    # Env-var API key first: the environment wins over any stored row,
    # exactly the precedence the factory's build-time capture uses.
    monkeypatch.setenv("SLO_OPENAI_API_KEY", "fixture-117-key")
    _reload_cfg()
    session = _terra_session(root=isolated_slo_home, session_id="117-a3-unbuilt")
    from src.agents.base import LLMFactory

    with patch.object(
        LLMFactory, "create", side_effect=AssertionError("no build while presenting")
    ) as create:
        assert session.refresh_usage_snapshot().provider_effort == "none"

        # Delete the env var and persist OAuth: the store now governs, so
        # the display predicts the Codex lane.
        monkeypatch.delenv("SLO_OPENAI_API_KEY", raising=False)
        _reload_cfg()
        _persist_oauth(store=isolated_catalog, account="fixture-117-account", token="jwt")
        assert session.refresh_usage_snapshot().provider_effort == "low"

        # Persist an API-key row over the OAuth row: same-provider store
        # precedence returns the display to the Platform lane.
        isolated_catalog.persist(
            cred=CredentialDAO(
                provider=ProviderName.OPENAI, auth_type=AuthType.API_KEY, access_token="fixture-117-key"
            )
        )
        assert session.refresh_usage_snapshot().provider_effort == "none"

        assert create.call_count == 0
    snapshot_text = session.usage_snapshot().model_dump_json()
    _assert_no_secret_leak(text=snapshot_text)


async def test_effective_reasoning_changes_only_codex_off_records(
    isolated_slo_home: Path,
    isolated_catalog: CredentialStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """117.d.1 A4: only Terra off differs on OAuth; non-OpenAI never reads credentials."""
    _persist_oauth(store=isolated_catalog, account="fixture-117-account", token="jwt")
    session = _terra_session(root=isolated_slo_home, session_id="117-a4-records")

    luna = session.resolve_effective_reasoning(model_name="gpt-6-luna")
    assert luna.enabled is False
    assert luna.provider_effort == "none"
    sol = session.resolve_effective_reasoning(model_name="gpt-6.2-sol")
    assert sol.enabled is True
    assert sol.provider_effort == "low"
    gpt5 = session.resolve_effective_reasoning(model_name="gpt-5.4", reasoning_level="high")
    assert gpt5 == resolve_reasoning_config(model_name="gpt-5.4", requested_level="high")

    with patch.object(CredentialResolver, "resolve", side_effect=AssertionError("no credential read")):
        kimi = session.resolve_effective_reasoning(model_name="kimi-k3")
        assert kimi == resolve_reasoning_config(model_name="kimi-k3", requested_level="off")
        claude = session.resolve_effective_reasoning(model_name="claude-sonnet-4-6")
        assert claude == resolve_reasoning_config(model_name="claude-sonnet-4-6", requested_level="off")


async def test_unreadable_credentials_do_not_break_presentation(
    isolated_slo_home: Path,
    isolated_catalog: CredentialStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """117.d.1 A7: a corrupt store degrades to model-only display with one warning."""
    isolated_catalog.path.parent.mkdir(parents=True, exist_ok=True)
    isolated_catalog.path.write_text("not-json", encoding="utf-8")
    session = _terra_session(root=isolated_slo_home, session_id="117-a7-corrupt")

    # One refresh resolves the routed model twice internally (the usage
    # snapshot's own build plus the committed sync), so it performs two
    # credential lookups. The contract is one fixed, secret-free warning per
    # lookup, and only that fixed event key is ever logged.
    snapshot = session.refresh_usage_snapshot()
    assert snapshot.provider_effort == "none"
    warnings = [
        record
        for record in caplog.records
        if "openai_credential_store_unreadable_reasoning_display" in record.getMessage()
    ]
    assert len(warnings) == 2
    assert all(
        record.getMessage() == "openai_credential_store_unreadable_reasoning_display" for record in warnings
    )
    _assert_no_secret_leak(text=caplog.text)

    caplog.clear()
    resolved = session.resolve_effective_reasoning()
    assert resolved.provider_effort == "none"
    assert resolved.enabled is False
    warnings = [
        record
        for record in caplog.records
        if "openai_credential_store_unreadable_reasoning_display" in record.getMessage()
    ]
    assert len(warnings) == 1

    caplog.clear()
    result = await SlashRouter.dispatch(line="/reasoning", session=session)
    assert result.rendered is not None
    assert "effective provider effort: none (disabled)" in result.rendered
    warnings = [
        record
        for record in caplog.records
        if "openai_credential_store_unreadable_reasoning_display" in record.getMessage()
    ]
    assert len(warnings) == 1
    _assert_no_secret_leak(text=caplog.text)

    with patch.object(CredentialResolver, "resolve", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError, match="boom"):
            session.resolve_effective_reasoning()

    with pytest.raises(ValueError, match="Unsupported reasoning model"):
        session.resolve_effective_reasoning(model_name="gpt-6.2-future")
