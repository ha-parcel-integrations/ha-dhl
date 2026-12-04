"""Tests for the DHL config and options flow — the browser-paste OIDC dance."""

import base64
import json
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import SOURCE_USER
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.dhl.account.countries.de.session import (
    DHLDeAuthError,
    DHLDeSessionError,
)
from custom_components.dhl.config_flow import DHLConfigFlow
from custom_components.dhl.const import (
    CONF_ACCOUNT_SUBJECT,
    CONF_COUNTRY,
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    CONF_DIRECTION,
    CONF_INCLUDE_HISTORY,
    CONF_LIVE_TRACKING,
    CONF_PARCELS,
    CONF_REFRESH_TOKEN,
    CONF_SOURCE,
    CONF_TRACKED_CODES,
    CONF_TRACKING_CODE,
    DOMAIN,
    SOURCE_TRACKING,
)

AUTH_URL = "https://login.dhl.de/x/login/authorize?client_id=x&state=state123"
REDIRECT = "dhllogin://de.dhl.paket/login?code=abc123&state=state123"

SESSION_CLASS = "custom_components.dhl.config_flow.DHLDeSession"


def _fake_session(
    *,
    url: str = AUTH_URL,
    verifier: str = "verifier",
    state: str = "state123",
    exchange_side_effect=None,
    refresh_token: str = "the-refresh-token",  # noqa: S107 - fake test value
    id_token: str = "the-id-token",  # noqa: S107 - fake test value
) -> MagicMock:
    session = MagicMock()
    session.async_authorization_url = AsyncMock(return_value=(url, verifier, state))
    session.async_exchange_code = AsyncMock(side_effect=exchange_side_effect)
    session.refresh_token = refresh_token
    session.id_token = id_token
    return session


def _entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="DHL (DE)",
        unique_id="DE:subject-abc",
        data={
            CONF_COUNTRY: "DE",
            CONF_REFRESH_TOKEN: "old-refresh-token",
            CONF_ACCOUNT_SUBJECT: "subject-abc",
        },
        options={
            CONF_DELIVERED_FILTER_TYPE: "days",
            CONF_DELIVERED_FILTER_AMOUNT: 7,
            CONF_INCLUDE_HISTORY: False,
            CONF_TRACKED_CODES: ["EXISTING000001"],
        },
    )


def _jwt_for(sub: str) -> str:

    encoded = base64.urlsafe_b64encode(json.dumps({"sub": sub}).encode()).rstrip(b"=")
    return f"h.{encoded.decode()}.s"


async def _start_de_flow(hass):
    """Init the flow, pick the account menu entry, then Germany."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["step_id"] == "user"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "account"}
    )
    assert result["step_id"] == "account"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"country": "de"}
    )


# ---------------------------------------------------------------------------
# user step — source menu, then the account step's country picker
# ---------------------------------------------------------------------------


async def test_user_flow_shows_source_menu(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    assert result["step_id"] == "user"
    assert result["type"] == "menu"
    assert set(result["menu_options"]) == {"account", "tracking", "api"}


async def test_user_flow_account_shows_country_picker(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "account"}
    )

    assert result["step_id"] == "account"
    assert result["type"] == "form"


async def test_user_flow_dispatches_to_de(hass):
    with patch(SESSION_CLASS, return_value=_fake_session()):
        result = await _start_de_flow(hass)

    assert result["step_id"] == "de"
    assert result["description_placeholders"]["authorize_url"] == AUTH_URL


async def test_user_flow_rejects_unsupported_country(hass):
    flow = DHLConfigFlow()
    flow.hass = hass

    result = await flow.async_step_account({"country": "fr"})

    assert result["type"] == "abort"
    assert result["reason"] == "unsupported_country"


# ---------------------------------------------------------------------------
# de step
# ---------------------------------------------------------------------------


async def test_user_flow_shows_authorize_url(hass):
    with patch(SESSION_CLASS, return_value=_fake_session()):
        result = await _start_de_flow(hass)

    assert result["step_id"] == "de"
    assert result["description_placeholders"]["authorize_url"] == AUTH_URL


async def test_user_flow_creates_entry(hass):
    session = _fake_session(id_token=_jwt_for("subject-1"))
    with patch(SESSION_CLASS, return_value=session):
        result = await _start_de_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"redirect_url": REDIRECT}
        )

    assert result["type"] == "create_entry"
    assert result["data"][CONF_COUNTRY] == "DE"
    assert result["data"][CONF_REFRESH_TOKEN] == "the-refresh-token"
    assert result["data"][CONF_ACCOUNT_SUBJECT] == "subject-1"
    assert result["options"][CONF_TRACKED_CODES] == []
    session.async_exchange_code.assert_awaited_once_with("abc123", "verifier")


async def test_user_flow_pasted_url_with_whitespace_and_extra_params(hass):
    """Users paste messily — leading/trailing whitespace and extra query params."""
    messy = f"  {REDIRECT}&extra=1&another=two \n"
    session = _fake_session()
    with patch(SESSION_CLASS, return_value=session):
        result = await _start_de_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"redirect_url": messy}
        )

    assert result["type"] == "create_entry"


async def test_user_flow_state_mismatch_is_invalid_redirect(hass):
    session = _fake_session(state="expected-state")
    with patch(SESSION_CLASS, return_value=session):
        result = await _start_de_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"redirect_url": "dhllogin://x/login?code=abc&state=wrong-state"},
        )

    assert result["errors"] == {"base": "invalid_redirect"}
    session.async_exchange_code.assert_not_called()


async def test_user_flow_missing_code_is_invalid_redirect(hass):
    session = _fake_session()
    with patch(SESSION_CLASS, return_value=session):
        result = await _start_de_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"redirect_url": "dhllogin://x/login?state=state123"}
        )

    assert result["errors"] == {"base": "invalid_redirect"}


async def test_user_flow_surfaces_auth_error(hass):
    session = _fake_session(exchange_side_effect=DHLDeAuthError("rejected"))
    with patch(SESSION_CLASS, return_value=session):
        result = await _start_de_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"redirect_url": REDIRECT}
        )

    assert result["errors"] == {"base": "invalid_auth"}


async def test_user_flow_surfaces_connection_error(hass):
    session = _fake_session(exchange_side_effect=DHLDeSessionError("outage"))
    with patch(SESSION_CLASS, return_value=session):
        result = await _start_de_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"redirect_url": REDIRECT}
        )

    assert result["errors"] == {"base": "cannot_connect"}


async def test_user_flow_aborts_when_discovery_fails(hass):
    session = _fake_session()
    session.async_authorization_url = AsyncMock(
        side_effect=DHLDeSessionError("discovery unreachable")
    )
    with patch(SESSION_CLASS, return_value=session):
        result = await _start_de_flow(hass)

    assert result["type"] == "abort"
    assert result["reason"] == "cannot_connect"


async def test_user_flow_aborts_on_duplicate_account(hass):
    _entry().add_to_hass(hass)
    session = _fake_session(id_token=_jwt_for("subject-abc"))

    with patch(SESSION_CLASS, return_value=session):
        result = await _start_de_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"redirect_url": REDIRECT}
        )

    assert result["type"] == "abort"
    assert result["reason"] == "already_configured"


async def test_authorize_url_generated_once_per_flow(hass):
    """A retry after an error must not invalidate the URL the user already opened."""
    session = _fake_session(state="expected-state")
    with patch(SESSION_CLASS, return_value=session):
        result = await _start_de_flow(hass)
        await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"redirect_url": "dhllogin://x/login?code=abc&state=wrong"},
        )
        await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"redirect_url": "dhllogin://x/login?code=abc&state=wrong-again"},
        )

    session.async_authorization_url.assert_awaited_once()


# ---------------------------------------------------------------------------
# reauth
# ---------------------------------------------------------------------------


async def test_reauth_updates_the_refresh_token(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    session = _fake_session(
        refresh_token="rotated-refresh-token", id_token=_jwt_for("subject-abc")
    )

    with patch(SESSION_CLASS, return_value=session):
        result = await entry.start_reauth_flow(hass)
        assert result["step_id"] == "reauth_confirm"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"redirect_url": REDIRECT}
        )
        await hass.async_block_till_done()

    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == "rotated-refresh-token"


async def test_reauth_rejects_a_different_account(hass):
    """Reauthorizing as another DHL account must not silently rebind the entry."""
    entry = _entry()
    entry.add_to_hass(hass)
    session = _fake_session(id_token=_jwt_for("someone-else"))

    with patch(SESSION_CLASS, return_value=session):
        result = await entry.start_reauth_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"redirect_url": REDIRECT}
        )

    assert result["type"] == "abort"
    assert result["reason"] == "wrong_account"
    assert entry.data[CONF_REFRESH_TOKEN] == "old-refresh-token"


async def test_reauth_surfaces_invalid_auth(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    session = _fake_session(exchange_side_effect=DHLDeAuthError("rejected"))

    with patch(SESSION_CLASS, return_value=session):
        result = await entry.start_reauth_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"redirect_url": REDIRECT}
        )

    assert result["errors"] == {"base": "invalid_auth"}


async def test_reauth_aborts_when_discovery_fails(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    session = _fake_session()
    session.async_authorization_url = AsyncMock(side_effect=DHLDeSessionError("outage"))

    with patch(SESSION_CLASS, return_value=session):
        result = await entry.start_reauth_flow(hass)

    assert result["type"] == "abort"
    assert result["reason"] == "cannot_connect"


# ---------------------------------------------------------------------------
# options
# ---------------------------------------------------------------------------


async def test_options_flow_saves_and_reloads(hass):
    entry = _entry()
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"

    seen = []
    with patch.object(
        hass.config_entries,
        "async_schedule_reload",
        side_effect=lambda entry_id: seen.append(dict(entry.options)),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "delivered": {
                    CONF_DELIVERED_FILTER_TYPE: "parcels",
                    CONF_DELIVERED_FILTER_AMOUNT: 5,
                },
                "history": {CONF_INCLUDE_HISTORY: True},
            },
        )

    assert result["type"] == "create_entry"
    assert result["data"] == {
        CONF_DELIVERED_FILTER_TYPE: "parcels",
        CONF_DELIVERED_FILTER_AMOUNT: 5,
        CONF_INCLUDE_HISTORY: True,
        # Not part of the form — carried through untouched.
        CONF_TRACKED_CODES: ["EXISTING000001"],
    }
    # The reload must see the saved options, not the ones from before the form.
    assert seen == [result["data"]]


async def test_options_flow_live_tracking_is_saved(hass):
    entry = _entry()
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert CONF_LIVE_TRACKING in result["data_schema"].schema

    with patch.object(hass.config_entries, "async_schedule_reload"):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "delivered": {
                    CONF_DELIVERED_FILTER_TYPE: "days",
                    CONF_DELIVERED_FILTER_AMOUNT: 7,
                },
                "history": {CONF_INCLUDE_HISTORY: False},
                CONF_LIVE_TRACKING: {CONF_LIVE_TRACKING: True},
            },
        )
    assert result["data"][CONF_LIVE_TRACKING] is True

    # A later save without the section keeps the choice.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    with patch.object(hass.config_entries, "async_schedule_reload"):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "delivered": {
                    CONF_DELIVERED_FILTER_TYPE: "days",
                    CONF_DELIVERED_FILTER_AMOUNT: 7,
                },
                "history": {CONF_INCLUDE_HISTORY: False},
            },
        )
    assert result["data"][CONF_LIVE_TRACKING] is True


# ---------------------------------------------------------------------------
# tracking source
# ---------------------------------------------------------------------------


def _tracking_entry(codes: list[str] | None = None) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="DHL tracking",
        unique_id=SOURCE_TRACKING,
        data={CONF_SOURCE: SOURCE_TRACKING},
        options={
            CONF_DELIVERED_FILTER_TYPE: "days",
            CONF_DELIVERED_FILTER_AMOUNT: 7,
            CONF_INCLUDE_HISTORY: False,
            CONF_PARCELS: [{CONF_TRACKING_CODE: c} for c in (codes or [])],
        },
    )


async def test_tracking_flow_creates_entry(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "tracking"}
    )

    assert result["type"] == "create_entry"
    assert result["data"] == {CONF_SOURCE: SOURCE_TRACKING}
    assert result["options"][CONF_PARCELS] == []


async def test_tracking_flow_is_a_singleton(hass):
    _tracking_entry().add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "tracking"}
    )

    assert result["type"] == "abort"
    assert result["reason"] == "already_configured"


async def test_tracking_options_flow_shows_menu(hass):
    entry = _tracking_entry()
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == "menu"
    assert set(result["menu_options"]) == {
        "incoming_parcels",
        "outgoing_parcels",
        "settings",
    }


async def test_tracking_options_parcels_add_and_dedupe(hass):
    entry = _tracking_entry(["3SBPB0010367741"])
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "incoming_parcels"}
    )
    assert result["step_id"] == "incoming_parcels"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"tracking_codes": ["lx200352688de", " lx200352688de ", "8929341455"]},
    )

    assert result["type"] == "create_entry"
    assert result["data"][CONF_PARCELS] == [
        {CONF_TRACKING_CODE: "LX200352688DE", CONF_DIRECTION: "incoming"},
        {CONF_TRACKING_CODE: "8929341455", CONF_DIRECTION: "incoming"},
    ]


async def test_tracking_options_outgoing_list_leaves_incoming_alone(hass):
    entry = _tracking_entry(["3SBPB0010367741", "8929341455"])
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "outgoing_parcels"}
    )
    assert result["step_id"] == "outgoing_parcels"
    assert result["data_schema"]({}) == {}

    # Re-filing an incoming code as outgoing moves it rather than duplicating.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"tracking_codes": ["8929341455", "JVGL0001"]}
    )

    assert result["type"] == "create_entry"
    assert result["data"][CONF_PARCELS] == [
        {CONF_TRACKING_CODE: "3SBPB0010367741"},
        {CONF_TRACKING_CODE: "8929341455", CONF_DIRECTION: "outgoing"},
        {CONF_TRACKING_CODE: "JVGL0001", CONF_DIRECTION: "outgoing"},
    ]


async def test_tracking_options_settings_applies_live_without_reload(hass):
    entry = _tracking_entry(["3SBPB0010367741"])
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    assert result["step_id"] == "settings"

    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "delivered": {
                    CONF_DELIVERED_FILTER_TYPE: "parcels",
                    CONF_DELIVERED_FILTER_AMOUNT: 3,
                },
                "history": {CONF_INCLUDE_HISTORY: True},
            },
        )

    assert result["type"] == "create_entry"
    assert result["data"] == {
        CONF_DELIVERED_FILTER_TYPE: "parcels",
        CONF_DELIVERED_FILTER_AMOUNT: 3,
        CONF_INCLUDE_HISTORY: True,
        CONF_PARCELS: [{CONF_TRACKING_CODE: "3SBPB0010367741"}],
    }
    schedule_reload.assert_not_called()
