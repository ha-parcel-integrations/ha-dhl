"""Tests for the DHL coordinator: fetching, tracked-code merging, events."""

import base64
from datetime import UTC, datetime, timedelta
import json
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)

from custom_components.dhl.account.client import DHLApiClient
from custom_components.dhl.account.coordinator import (
    DHLCoordinator,
    compute_poll_interval,
    live_poll_interval,
)
from custom_components.dhl.account.countries.de.session import DHLDeSession
from custom_components.dhl.const import (
    CONF_COUNTRY,
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    CONF_LIVE_TRACKING,
    CONF_REFRESH_TOKEN,
    CONF_TRACKED_CODES,
    DHL_OUT_FOR_DELIVERY_STALL_HOURS,
    DOMAIN,
    DHLApiError,
    DHLAuthError,
    ParcelStatus,
)
from tests.payloads import (
    ACTIVE_CODE,
    active_sample,
    delivered_sample,
    element,
    in_transit_sample,
    letter_sample,
)


def outgoing_sample(code: str = "OUT0000000001", *, delivered: bool = False) -> dict:
    """An outgoing (AUSGEHEND) element, active or delivered."""
    return element(
        code,
        fortschritt=5 if delivered else 3,
        ist_zugestellt=delivered,
        sendungsname="Jane Doe",
        sendungsrichtung="AUSGEHEND",
    )


def _entry(**options) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="DHL (DE)",
        unique_id="DE:subject",
        data={CONF_REFRESH_TOKEN: "refresh"},
        # Keep-most-recent-100 so the delivered-retention filter never trims
        # the (old, fixed-date) sample parcels these tests assert on.
        options={
            CONF_DELIVERED_FILTER_TYPE: "parcels",
            CONF_DELIVERED_FILTER_AMOUNT: 100,
            CONF_TRACKED_CODES: [],
            **options,
        },
    )


def _client(elements=None, rate_limited: bool = False) -> AsyncMock:
    client = AsyncMock()
    client.async_get_incoming.return_value = (elements or [], rate_limited)
    client.async_get_by_number.return_value = None
    client.last_incoming_complete = True
    return client


def _coordinator(hass, entry, client) -> DHLCoordinator:
    de_session = MagicMock()
    de_session.pop_refresh_token_changed.return_value = False
    return DHLCoordinator(hass, client, entry, de_session=de_session)


# ---------------------------------------------------------------------------
# fetching + tracked-code merging
# ---------------------------------------------------------------------------


async def test_update_splits_active_and_delivered(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([active_sample(), delivered_sample()])
    coordinator = _coordinator(hass, entry, client)

    data = await coordinator._async_update_data()

    assert [parcel["barcode"] for parcel in data] == [ACTIVE_CODE]
    assert len(coordinator.delivered) == 1
    assert coordinator.last_success_time is not None


async def test_update_splits_outgoing_from_incoming(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client(
        [
            active_sample(),
            outgoing_sample("OUT1", delivered=False),
            outgoing_sample("OUT2", delivered=True),
        ]
    )
    coordinator = _coordinator(hass, entry, client)

    data = await coordinator._async_update_data()

    assert [parcel["barcode"] for parcel in data] == [ACTIVE_CODE]
    assert coordinator.delivered == []
    assert [parcel["barcode"] for parcel in coordinator.outgoing] == ["OUT1"]
    assert [parcel["barcode"] for parcel in coordinator.delivered_outgoing] == ["OUT2"]
    assert coordinator.outgoing[0]["status"] == ParcelStatus.UNKNOWN
    assert coordinator.outgoing[0]["receiver"] == "Jane Doe"


async def test_update_handles_an_empty_inbox(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry, _client([]))

    assert await coordinator._async_update_data() == []


async def test_expired_session_triggers_reauth(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = AsyncMock()
    client.async_get_incoming.side_effect = DHLAuthError("session expired")
    coordinator = _coordinator(hass, entry, client)

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_tracked_code_missing_from_inbox_is_fetched_by_number(hass):
    entry = _entry(**{CONF_TRACKED_CODES: ["MANUAL0000001"]})
    entry.add_to_hass(hass)
    client = _client([])
    client.async_get_by_number.return_value = active_sample("MANUAL0000001")
    coordinator = _coordinator(hass, entry, client)

    data = await coordinator._async_update_data()

    client.async_get_by_number.assert_awaited_once_with("MANUAL0000001")
    assert [p["barcode"] for p in data] == ["MANUAL0000001"]


async def test_tracked_code_already_in_inbox_is_not_fetched_again(hass):
    entry = _entry(**{CONF_TRACKED_CODES: [ACTIVE_CODE]})
    entry.add_to_hass(hass)
    client = _client([active_sample()])
    coordinator = _coordinator(hass, entry, client)

    await coordinator._async_update_data()

    client.async_get_by_number.assert_not_called()


async def test_tracked_code_fetch_failure_is_logged_and_skipped(hass):
    entry = _entry(**{CONF_TRACKED_CODES: ["MANUAL0000001"]})
    entry.add_to_hass(hass)
    client = _client([])
    client.async_get_by_number.side_effect = DHLApiError("boom")
    coordinator = _coordinator(hass, entry, client)

    data = await coordinator._async_update_data()

    assert data == []


async def test_tracked_code_auth_error_triggers_reauth(hass):
    entry = _entry(**{CONF_TRACKED_CODES: ["MANUAL0000001"]})
    entry.add_to_hass(hass)
    client = _client([])
    client.async_get_by_number.side_effect = DHLAuthError("expired")
    coordinator = _coordinator(hass, entry, client)

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


# ---------------------------------------------------------------------------
# rateLimited flip
# ---------------------------------------------------------------------------


async def test_rate_limited_flip_warns_once(hass, caplog):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([], rate_limited=True)
    coordinator = _coordinator(hass, entry, client)

    await coordinator._async_update_data()
    caplog.clear()
    await coordinator._async_update_data()  # stays True — no repeat warning

    assert "ratelimited" not in caplog.text.lower()


async def test_rate_limited_false_to_true_warns(hass, caplog):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([], rate_limited=False)
    coordinator = _coordinator(hass, entry, client)
    await coordinator._async_update_data()

    client.async_get_incoming.return_value = ([], True)
    await coordinator._async_update_data()

    assert "ratelimited" in caplog.text.lower()


# ---------------------------------------------------------------------------
# out-for-delivery stall warning
# ---------------------------------------------------------------------------


async def test_out_for_delivery_across_polls_does_not_warn(hass, caplog):
    """Several polls on the van is normal, not a stall (issue #27)."""
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([active_sample()])  # fortschritt=4 -> OUT_FOR_DELIVERY
    coordinator = _coordinator(hass, entry, client)

    await coordinator._async_update_data()
    await coordinator._async_update_data()
    await coordinator._async_update_data()

    assert "stayed" not in caplog.text.lower()


async def test_stalled_out_for_delivery_warns_once_past_the_threshold(hass, caplog):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([active_sample()])
    coordinator = _coordinator(hass, entry, client)

    await coordinator._async_update_data()
    assert "stayed" not in caplog.text.lower()

    coordinator._out_for_delivery_since[ACTIVE_CODE] -= timedelta(
        hours=DHL_OUT_FOR_DELIVERY_STALL_HOURS + 1
    )
    await coordinator._async_update_data()
    await coordinator._async_update_data()

    assert caplog.text.lower().count("stayed 'out for delivery'") == 1


async def test_letter_out_for_delivery_never_warns_as_stalled(hass, caplog, freezer):
    """A tracked letter ends on out for delivery (issue #53)."""
    freezer.move_to("2026-12-03T12:00:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([letter_sample(sendungsrichtung="ANKOMMEND")])
    coordinator = _coordinator(hass, entry, client)

    await coordinator._async_update_data()
    assert ACTIVE_CODE not in coordinator._out_for_delivery_since
    await coordinator._async_update_data()

    assert "stayed" not in caplog.text.lower()


async def test_out_for_delivery_clock_resets_on_status_change(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([active_sample()])
    coordinator = _coordinator(hass, entry, client)
    await coordinator._async_update_data()

    client.async_get_incoming.return_value = ([delivered_sample(ACTIVE_CODE)], False)
    await coordinator._async_update_data()

    assert ACTIVE_CODE not in coordinator._out_for_delivery_since


# ---------------------------------------------------------------------------
# refresh-token persistence
# ---------------------------------------------------------------------------


async def test_rotated_refresh_token_is_persisted(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([])
    de_session = MagicMock()
    de_session.pop_refresh_token_changed.return_value = True
    de_session.refresh_token = "new-refresh-token"
    coordinator = DHLCoordinator(hass, client, entry, de_session=de_session)

    await coordinator._async_update_data()

    assert entry.data[CONF_REFRESH_TOKEN] == "new-refresh-token"


async def test_rotated_refresh_token_survives_a_failed_inbox_fetch(hass):
    """A token refresh can rotate the refresh token and still be followed by
    a failing request in the same poll (e.g. the inbox GET times out right
    after a successful refresh). The rotated token must be persisted before
    that failure propagates, or every later attempt keeps presenting a
    refresh token DHL has already superseded.
    """
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([])
    client.async_get_incoming.side_effect = DHLApiError("timed out")
    de_session = MagicMock()
    de_session.pop_refresh_token_changed.return_value = True
    de_session.refresh_token = "rotated-refresh-token"
    coordinator = DHLCoordinator(hass, client, entry, de_session=de_session)

    with pytest.raises(DHLApiError):
        await coordinator._async_update_data()

    assert entry.data[CONF_REFRESH_TOKEN] == "rotated-refresh-token"


# ---------------------------------------------------------------------------
# dynamic polling
# ---------------------------------------------------------------------------

_NOW = "custom_components.dhl.account.coordinator.dt_util.now"
_UTCNOW = "custom_components.dhl.account.coordinator.dt_util.utcnow"


def _at(hour: int, minute: int = 0):

    return datetime(2026, 1, 15, hour, minute, tzinfo=UTC)


async def test_failed_poll_after_the_quiet_window_drops_the_overnight_interval(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([])
    client.async_get_incoming.side_effect = DHLApiError("network unreachable")
    coordinator = _coordinator(hass, entry, client)
    coordinator.update_interval = timedelta(hours=5, minutes=40)

    with (
        patch(_NOW, return_value=_at(6, 3)),
        patch(_UTCNOW, return_value=_at(6, 3)),
        pytest.raises(DHLApiError),
    ):
        await coordinator._async_update_data()

    assert coordinator.update_interval <= timedelta(minutes=36)


def test_poll_interval_quiet_window_targets_the_end_anchor():
    with patch(_NOW, return_value=_at(2, 30)):
        interval = compute_poll_interval("entry-1", [])
    # 2:30 -> 06:00 is 3h30m, plus a 0-6min stagger.
    assert timedelta(hours=3, minutes=30) <= interval <= timedelta(hours=3, minutes=36)


def test_poll_interval_mid_tier_with_no_active_parcels():
    with patch(_NOW, return_value=_at(12)), patch(_UTCNOW, return_value=_at(12)):
        interval = compute_poll_interval("entry-1", [])
    assert timedelta(minutes=30) <= interval <= timedelta(minutes=36)


def test_poll_interval_hot_tier_when_out_for_delivery_with_no_eta():
    parcels = [{"status": ParcelStatus.OUT_FOR_DELIVERY, "planned_from": None}]
    with patch(_NOW, return_value=_at(12)), patch(_UTCNOW, return_value=_at(12)):
        interval = compute_poll_interval("entry-1", parcels)
    assert timedelta(minutes=15) <= interval <= timedelta(minutes=21)


def test_poll_interval_hot_tier_within_the_lead_time():
    parcels = [
        {
            "status": ParcelStatus.OUT_FOR_DELIVERY,
            "planned_from": _at(12, 30).isoformat(),
        }
    ]
    with patch(_NOW, return_value=_at(12)), patch(_UTCNOW, return_value=_at(12)):
        interval = compute_poll_interval("entry-1", parcels)
    assert timedelta(minutes=15) <= interval <= timedelta(minutes=21)


def test_poll_interval_stays_mid_tier_well_before_the_eta():
    parcels = [
        {
            "status": ParcelStatus.OUT_FOR_DELIVERY,
            "planned_from": _at(20, 0).isoformat(),
        }
    ]
    with patch(_NOW, return_value=_at(12)), patch(_UTCNOW, return_value=_at(12)):
        interval = compute_poll_interval("entry-1", parcels)
    assert timedelta(minutes=30) <= interval <= timedelta(minutes=36)


def test_poll_interval_not_hot_for_non_out_for_delivery_statuses():
    parcels = [
        {"status": ParcelStatus.IN_TRANSIT, "planned_from": None},
        {"status": ParcelStatus.PROBLEM, "planned_from": None},
        {"status": ParcelStatus.RETURNING, "planned_from": None},
    ]
    with patch(_NOW, return_value=_at(12)), patch(_UTCNOW, return_value=_at(12)):
        interval = compute_poll_interval("entry-1", parcels)
    assert timedelta(minutes=30) <= interval <= timedelta(minutes=36)


def test_poll_interval_stagger_is_stable_per_entry():
    with patch(_NOW, return_value=_at(12)), patch(_UTCNOW, return_value=_at(12)):
        first = compute_poll_interval("same-entry", [])
        second = compute_poll_interval("same-entry", [])
    assert first == second


# ---------------------------------------------------------------------------
# events (mirrors the other suite carriers)
# ---------------------------------------------------------------------------


async def test_first_refresh_fires_nothing(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry, _client([active_sample()]))

    fired = []
    for suffix in (
        "parcel_registered",
        "parcel_status_changed",
        "parcel_delivered",
        "parcel_delivery_time_changed",
    ):
        hass.bus.async_listen(f"{DOMAIN}_{suffix}", lambda e: fired.append(e))

    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert fired == []


async def test_fires_status_changed_event(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([in_transit_sample()])
    coordinator = _coordinator(hass, entry, client)

    events = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_status_changed", lambda e: events.append(e))

    await coordinator._async_update_data()  # first refresh: suppressed
    client.async_get_incoming.return_value = ([active_sample()], False)
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["old_status"] == ParcelStatus.IN_TRANSIT
    assert events[0].data["new_status"] == ParcelStatus.OUT_FOR_DELIVERY


async def test_delivery_fires_delivered_event_and_not_status_changed(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([active_sample()])
    coordinator = _coordinator(hass, entry, client)

    delivered = []
    changed = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_delivered", lambda e: delivered.append(e))
    hass.bus.async_listen(
        f"{DOMAIN}_parcel_status_changed", lambda e: changed.append(e)
    )

    await coordinator._async_update_data()
    client.async_get_incoming.return_value = ([delivered_sample(ACTIVE_CODE)], False)
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert changed == []
    assert len(delivered) == 1
    assert delivered[0].data["status"] == ParcelStatus.DELIVERED


async def test_a_parcel_the_delivered_list_leaves_out_still_fires_delivered(hass):
    """The retention option limits the delivered sensor, never the events."""
    entry = _entry(**{CONF_DELIVERED_FILTER_AMOUNT: 1})
    entry.add_to_hass(hass)
    client = _client([active_sample(), active_sample("SECOND000001")])
    coordinator = _coordinator(hass, entry, client)

    delivered = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_delivered", lambda e: delivered.append(e))

    await coordinator._async_update_data()  # first refresh: suppressed
    older = delivered_sample(ACTIVE_CODE)
    newer = delivered_sample("SECOND000001")
    newer["sendungsdetails"]["sendungsverlauf"]["datumAktuellerStatus"] = (
        "2026-04-30T13:12:42+02:00"
    )
    client.async_get_incoming.return_value = ([older, newer], False)
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert sorted(e.data["barcode"] for e in delivered) == sorted(
        [ACTIVE_CODE, "SECOND000001"]
    )
    assert [p["barcode"] for p in coordinator.delivered] == ["SECOND000001"]


async def test_fires_registered_event_for_new_parcel(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([active_sample()])
    coordinator = _coordinator(hass, entry, client)

    events = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_registered", lambda e: events.append(e))

    await coordinator._async_update_data()  # first refresh: suppressed
    client.async_get_incoming.return_value = (
        [active_sample(), active_sample("SECOND000001")],
        False,
    )
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["barcode"] == "SECOND000001"


async def test_fires_delivery_time_changed_event(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([active_sample()])
    coordinator = _coordinator(hass, entry, client)

    events = []
    hass.bus.async_listen(
        f"{DOMAIN}_parcel_delivery_time_changed", lambda e: events.append(e)
    )

    await coordinator._async_update_data()  # first refresh: suppressed

    moved = active_sample()
    moved["sendungsdetails"]["zustellung"] = {
        "zustellzeitfensterVon": "2026-04-29T16:00:00+02:00",
        "zustellzeitfensterBis": "2026-04-29T18:00:00+02:00",
    }
    client.async_get_incoming.return_value = ([moved], False)
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["new_planned_from"] == "2026-04-29T14:00:00+00:00"


async def test_outgoing_first_refresh_fires_nothing(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry, _client([outgoing_sample("OUT1")]))

    fired = []
    for suffix in ("outgoing_parcel_status_changed", "outgoing_parcel_delivered"):
        hass.bus.async_listen(f"{DOMAIN}_{suffix}", lambda e: fired.append(e))

    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert fired == []


async def test_outgoing_delivered_fires_delivered_not_status_changed(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([outgoing_sample("OUT1", delivered=False)])
    coordinator = _coordinator(hass, entry, client)

    delivered = []
    changed = []
    hass.bus.async_listen(
        f"{DOMAIN}_outgoing_parcel_delivered", lambda e: delivered.append(e)
    )
    hass.bus.async_listen(
        f"{DOMAIN}_outgoing_parcel_status_changed", lambda e: changed.append(e)
    )

    await coordinator._async_update_data()  # first refresh: suppressed
    client.async_get_incoming.return_value = (
        [outgoing_sample("OUT1", delivered=True)],
        False,
    )
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert changed == []
    assert len(delivered) == 1
    assert delivered[0].data["barcode"] == "OUT1"


async def test_outgoing_return_flag_fires_no_status_change(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    returning = element(
        "OUT1",
        fortschritt=3,
        sendungsname="Jane Doe",
        sendungsrichtung="AUSGEHEND",
        retoure=True,
    )
    client = _client([outgoing_sample("OUT1", delivered=False)])
    coordinator = _coordinator(hass, entry, client)

    events = []
    hass.bus.async_listen(
        f"{DOMAIN}_outgoing_parcel_status_changed", lambda e: events.append(e)
    )

    await coordinator._async_update_data()  # first refresh: suppressed
    client.async_get_incoming.return_value = ([returning], False)
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert events == []


async def test_event_carries_device_id(hass):

    entry = _entry()
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
    )
    client = _client([in_transit_sample()])
    coordinator = _coordinator(hass, entry, client)

    events = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_status_changed", lambda e: events.append(e))

    await coordinator._async_update_data()
    client.async_get_incoming.return_value = ([active_sample()], False)
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert events[0].data["device_id"] == device.id


# ---------------------------------------------------------------------------
# inbox element count, for diagnostics
# ---------------------------------------------------------------------------


async def test_last_element_count_tracks_the_latest_poll(hass):
    """Diagnostics reports this, so it must follow the inbox down as well as up."""
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([active_sample()])
    coordinator = _coordinator(hass, entry, client)
    assert coordinator.last_element_count is None

    await coordinator._async_update_data()
    assert coordinator.last_element_count == 1

    client.async_get_incoming.return_value = ([], False)
    await coordinator._async_update_data()
    assert coordinator.last_element_count == 0


# ---------------------------------------------------------------------------
# a token that lost its account link
# ---------------------------------------------------------------------------


async def test_a_claimless_refresh_reaches_the_user_as_a_reauth_request(hass):
    """The whole point of the fix: no account link, no silently empty list.

    Exercises the real chain — the session raising on a refreshed token
    without `post_number`, the DE transport converting that, and the
    coordinator turning it into the request Home Assistant shows the user.
    """

    def _ctx(response):
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=response)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx

    def _response(body):
        response = AsyncMock()
        response.status = 200
        response.json = AsyncMock(return_value=body)
        response.text = AsyncMock(return_value=json.dumps(body))
        return response

    claims = base64.urlsafe_b64encode(json.dumps({"sub": "abc"}).encode()).rstrip(b"=")
    http = MagicMock()
    http.post = MagicMock(
        return_value=_ctx(
            _response(
                {
                    "access_token": "access",
                    "expires_in": 1800,
                    "id_token": f"header.{claims.decode()}.sig",
                    "refresh_token": "rotated",
                }
            )
        )
    )
    http.get = MagicMock(return_value=_ctx(_response({"sendungen": []})))

    entry = _entry()
    entry.add_to_hass(hass)
    de_session = DHLDeSession(http, refresh_token="stored-refresh")
    de_session._endpoints = {"token_endpoint": "https://login.dhl.de/x/token"}
    client = DHLApiClient(http, country="DE", de_session=de_session)
    coordinator = DHLCoordinator(hass, client, entry, de_session=de_session)

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()

    # The rotated token must have been persisted on the way out, or the next
    # sign-in starts from a refresh token DHL has already invalidated.
    assert entry.data[CONF_REFRESH_TOKEN] == "rotated"


# ---------------------------------------------------------------------------
# live tracking: van positions
# ---------------------------------------------------------------------------

_LIVE = {
    "state": "ok",
    "countdownTextKey": "CD01",
    "tourCoords": {"lat": 50.5, "lng": 6.25},
}


def _live_sample(code: str = ACTIVE_CODE, live_tracking: dict | None = None) -> dict:
    raw = active_sample(code)
    raw["sendungsdetails"]["liveTracking"] = dict(live_tracking or _LIVE)
    return raw


async def test_live_positions_only_with_the_option(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry, _client([_live_sample()]))

    await coordinator._async_update_data()

    assert coordinator.live == {}
    assert coordinator.update_interval > timedelta(minutes=2)


async def test_live_positions_follow_the_van_and_poll_faster(hass):
    entry = _entry(**{CONF_LIVE_TRACKING: True})
    entry.add_to_hass(hass)
    coordinator = _coordinator(
        hass,
        entry,
        _client(
            [_live_sample(), in_transit_sample("OTHER0000001"), delivered_sample()]
        ),
    )

    await coordinator._async_update_data()

    assert coordinator.live == {
        ACTIVE_CODE: {
            "latitude": 50.5,
            "longitude": 6.25,
            "stops_away": 1,
            "stops_away_is_minimum": False,
        }
    }
    assert coordinator.update_interval == live_poll_interval(entry.entry_id)
    assert coordinator.live_complete is True


def test_live_poll_interval_is_staggered_by_seconds_only():
    """The per-install offset spreads live polls without stretching them by minutes."""
    intervals = {live_poll_interval(f"entry{n}") for n in range(50)}
    assert len(intervals) > 1
    assert all(
        timedelta(minutes=2) <= interval < timedelta(minutes=3)
        for interval in intervals
    )


async def test_live_incomplete_when_a_tracked_code_fails(hass):
    entry = _entry(**{CONF_LIVE_TRACKING: True, CONF_TRACKED_CODES: ["TRACKED00001"]})
    entry.add_to_hass(hass)
    client = _client([_live_sample()])
    client.async_get_by_number.side_effect = DHLApiError("boom")
    coordinator = _coordinator(hass, entry, client)

    await coordinator._async_update_data()

    assert ACTIVE_CODE in coordinator.live
    assert coordinator.live_complete is False

    client.async_get_by_number.side_effect = None
    await coordinator._async_update_data()

    assert coordinator.live_complete is True


async def test_live_incomplete_when_an_inbox_stub_failed(hass):
    entry = _entry(**{CONF_LIVE_TRACKING: True})
    entry.add_to_hass(hass)
    client = _client([_live_sample()])
    client.last_incoming_complete = False
    coordinator = _coordinator(hass, entry, client)

    await coordinator._async_update_data()

    assert coordinator.live_complete is False


_DESTINATION = {**_LIVE, "destinationCoords": {"lat": 52.0, "lng": 13.0}}


async def _zones(hass, *zones: tuple[str, float, int]) -> None:
    """Set up zones by name, latitude and radius, all at longitude 13."""
    assert await async_setup_component(
        hass,
        "zone",
        {
            "zone": [
                {"name": name, "latitude": lat, "longitude": 13.0, "radius": radius}
                for name, lat, radius in zones
            ]
        },
    )


def _zone_of(parcels: list[dict]) -> str | None:
    return parcels[0]["raw"]["destination_zone"]


async def test_destination_zone_without_the_live_tracking_option(hass):
    # About 33 m apart, so both contain the destination.
    await _zones(hass, ("Mine", 52.0003, 100), ("Family", 52.0, 20))
    entry = _entry()
    entry.add_to_hass(hass)
    coordinator = _coordinator(
        hass, entry, _client([_live_sample(live_tracking=_DESTINATION)])
    )

    parcels = await coordinator._async_update_data()

    assert _zone_of(parcels) == "zone.family"
    assert "destinationCoords" not in str(parcels)
    assert coordinator.live == {}


async def test_destination_outside_every_zone_is_none(hass):
    await _zones(hass, ("Elsewhere", 53.0, 100))
    entry = _entry()
    entry.add_to_hass(hass)
    coordinator = _coordinator(
        hass, entry, _client([_live_sample(live_tracking=_DESTINATION)])
    )
    assert _zone_of(await coordinator._async_update_data()) is None


async def test_destination_zone_stays_after_delivery_until_delisted(hass):
    await _zones(hass, ("Family", 52.0, 50))
    entry = _entry()
    entry.add_to_hass(hass)
    client = _client([_live_sample(live_tracking=_DESTINATION)])
    coordinator = _coordinator(hass, entry, client)
    events = async_capture_events(hass, "dhl_parcel_delivered")
    await coordinator._async_update_data()

    client.async_get_incoming.return_value = ([delivered_sample(ACTIVE_CODE)], False)
    await coordinator._async_update_data()
    assert events[0].data["raw"]["destination_zone"] == "zone.family"

    client.last_incoming_complete = False
    client.async_get_incoming.return_value = ([], False)
    await coordinator._async_update_data()
    assert coordinator._destination_zones == {ACTIVE_CODE: "zone.family"}

    client.last_incoming_complete = True
    await coordinator._async_update_data()
    assert coordinator._destination_zones == {}


async def test_live_positions_skip_parcels_not_out_for_delivery(hass):
    entry = _entry(**{CONF_LIVE_TRACKING: True})
    entry.add_to_hass(hass)
    raw = in_transit_sample()
    raw["sendungsdetails"]["liveTracking"] = dict(_LIVE)
    coordinator = _coordinator(hass, entry, _client([raw]))

    await coordinator._async_update_data()

    assert coordinator.live == {}


async def test_live_positions_are_germany_only(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="DHL (PL)",
        unique_id="PL:subject",
        data={CONF_COUNTRY: "PL"},
        options={CONF_LIVE_TRACKING: True},
    )
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry, _client([]))

    assert coordinator._live_positions("PL", [_live_sample()], []) == {}
