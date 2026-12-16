"""pytest configuration for the DHL test suite."""

import sys
from unittest.mock import AsyncMock, patch

from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.plugins import hass  # noqa: F401

from custom_components.dhl.account.countries import de, pl
from custom_components.dhl.account.countries.de import letters, session
from custom_components.dhl.tracking import ecommerce_uk, iberia


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Make ``custom_components.dhl`` loadable from config-flow / setup tests."""


@pytest.fixture(autouse=True)
def reset_one_shot_warnings():
    """Clear the "already warned this session" flags between tests.

    They are module-level by design -- a user must not be told about the
    same unmapped status or unconfirmed field on every poll -- but that also
    makes them leak across tests, so whether a warning fires would otherwise
    depend on test order.
    """
    de._unexpected_body_logged = False
    de._sendungsliste_values_logged.clear()
    de._unmapped_fortschritt_logged.clear()
    de._maximal_fortschritt_logged = False
    de._unexpected_keys_logged.clear()
    de._delivered_conflict_logged.clear()
    de._raw_status_kurz_status_logged = False
    de._delivery_window_keys_logged.clear()
    de._timestamp_parse_failed_logged = False
    de._live_tracking_window_logged = False
    session._client_retirement_warned = False
    letters._current_shape_logged = False
    letters._contract_states_logged.clear()
    letters._advice_keys_logged.clear()
    letters._foreign_host_logged = False
    letters._basic_auth_logged = False
    de._letters_body_logged = False
    letters._image_problem_logged.clear()
    pl._unmapped_status_logged.clear()
    iberia._warned.clear()
    ecommerce_uk._warned.clear()


@pytest.fixture(autouse=True)
def fetch_ecommerce_uk():
    """Keep DHL eCommerce UK offline; a test sets ``return_value`` to use it."""
    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_ecommerce_uk",
        AsyncMock(return_value={}),
    ) as mock:
        yield mock


@pytest.fixture(autouse=True)
def fetch_letters():
    """Keep Germany's letter announcements offline; a test sets ``return_value``."""
    with patch(
        "custom_components.dhl.account.client.DHLApiClient.async_get_letters",
        AsyncMock(return_value=None),
    ) as mock:
        yield mock


@pytest.fixture(autouse=True)
def fetch_hamta():
    """Keep the Freight fallback offline; a test sets ``return_value`` to use it."""
    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_hamta",
        AsyncMock(return_value={}),
    ) as mock:
        yield mock


@pytest.fixture(autouse=True)
def fetch_mojdhl():
    """Keep the Mój DHL fallback offline; a test sets ``return_value`` to use it."""
    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_mojdhl",
        AsyncMock(return_value={}),
    ) as mock:
        yield mock


@pytest.fixture(autouse=True)
def fetch_iberia():
    """Keep DHL Iberia offline; a test sets ``return_value`` to use it.

    Root-level like the other keyless backends: every one that accepts a code
    is asked, so any tracking entry in any test would otherwise reach them.
    """
    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_iberia",
        AsyncMock(return_value={}),
    ) as mock:
        yield mock


@pytest.fixture(autouse=True)
def fetch_paket():
    """Keep DHL Paket Germany offline; a test sets ``return_value`` to use it."""
    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_paket",
        AsyncMock(return_value={}),
    ) as mock:
        yield mock


if sys.platform == "win32":
    # pytest-homeassistant-custom-component blocks socket *creation*
    # (``disable_socket(allow_unix_socket=True)``) in its per-test setup hook.
    # That is fine on Linux, where asyncio's self-pipe is an AF_UNIX
    # socketpair — but Windows event loops build theirs from AF_INET sockets,
    # so every async test dies with ``SocketBlockedError`` while the event
    # loop fixture is being created. Neutralise the creation block on Windows
    # and keep the network guard as the plugin's connect-time allowlist
    # (``socket_allow_hosts(["127.0.0.1"])``, applied right before the
    # ``disable_socket`` call we swallow here).
    import pytest_socket

    pytest_socket.disable_socket = lambda allow_unix_socket=False: None

    # HA's aiohttp helper hardcodes aiohttp's AsyncResolver, whose aiodns
    # backend refuses the Proactor loop the suite runs on under Windows.
    # Swap in the threaded resolver for the tests — no test resolves DNS.
    from aiohttp.resolver import ThreadedResolver
    import homeassistant.helpers.aiohttp_client as _ha_aiohttp_client

    _ha_aiohttp_client.AsyncResolver = ThreadedResolver


@pytest.fixture
def amsterdam():
    """Make Home Assistant's own zone Amsterdam for a pure normaliser test."""
    zone = dt_util.get_time_zone("Europe/Amsterdam")
    with patch.object(dt_util, "get_default_time_zone", return_value=zone):
        yield zone
