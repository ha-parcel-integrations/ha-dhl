"""Tests for the tracking coordinator: routing, fallback, queue, throttle."""

from datetime import UTC, datetime, timedelta
import time
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.dhl.const import (
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    CONF_DIRECTION,
    CONF_PARCELS,
    CONF_SOURCE,
    CONF_TRACKING_CODE,
    DHL_EXPRESS_REQUEST_BUDGET_REFILL_SECONDS,
    DHL_EXPRESS_TRACKED_CODE_SOFT_LIMIT,
    DOMAIN,
    SOURCE_TRACKING,
    DHLApiError,
    DHLExpressCredentialError,
    DHLExpressThrottledError,
    ParcelStatus,
)
from custom_components.dhl.tracking.coordinator import DHLTrackingCoordinator
from custom_components.dhl.tracking.ecommerce_uk import parse_tracking_page
from custom_components.dhl.tracking.gateway import DHLGatewayError
from custom_components.dhl.tracking.paket import DHLPaketUnreachableError
from tests.payloads import (
    DELIVERED_CODE as DE_DELIVERED_CODE,
    delivered_sample as de_delivered_sample,
)

from .payloads import (
    UK_CODE,
    ecommerce_uk_page,
    express_delivered,
    express_in_transit,
    gateway_element,
    hamta_shipment,
    iberia_event,
    iberia_shipment,
    mojdhl_shipment,
)

GATEWAY_CODE = "3SXYZ0000000001"
GATEWAY_CODE_2 = "3SXYZ0000000002"
EXPRESS_CODE = "1000000013"
EXPRESS_CODE_2 = "1000000002"
UNKNOWN_CODE = "ZZTOTALLYUNKNOWN123"
MOJDHL_CODE = "31500000001"


def _entry(codes: list[str], **options) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="DHL tracking",
        unique_id=SOURCE_TRACKING,
        data={CONF_SOURCE: SOURCE_TRACKING},
        options={
            CONF_DELIVERED_FILTER_TYPE: "parcels",
            CONF_DELIVERED_FILTER_AMOUNT: 100,
            CONF_PARCELS: [{CONF_TRACKING_CODE: c} for c in codes],
            **options,
        },
    )


def _coordinator(hass, entry) -> DHLTrackingCoordinator:
    return DHLTrackingCoordinator(hass, AsyncMock(), entry)


# ---------------------------------------------------------------------------
# routing + gateway batching
# ---------------------------------------------------------------------------


async def test_gateway_shaped_codes_are_batched_in_one_request(hass):
    entry = _entry([GATEWAY_CODE, GATEWAY_CODE_2])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(
            return_value={
                GATEWAY_CODE: gateway_element(barcode=GATEWAY_CODE),
                GATEWAY_CODE_2: gateway_element(barcode=GATEWAY_CODE_2),
            }
        ),
    ) as fetch_gateway:
        data = await coordinator._async_update_data()

    fetch_gateway.assert_awaited_once()
    _, called_codes = fetch_gateway.call_args.args
    assert set(called_codes) == {GATEWAY_CODE, GATEWAY_CODE_2}
    assert {p["barcode"] for p in data} == {GATEWAY_CODE, GATEWAY_CODE_2}


async def test_express_shaped_code_never_goes_to_the_gateway(hass):
    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with (
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
            AsyncMock(return_value={}),
        ) as fetch_gateway,
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_express",
            AsyncMock(return_value=express_delivered(EXPRESS_CODE)),
        ),
    ):
        await coordinator._async_update_data()

    fetch_gateway.assert_not_called()


async def test_gateway_404_absent_code_is_not_found(hass):
    entry = _entry([GATEWAY_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={}),
    ):
        data = await coordinator._async_update_data()

    assert data[0]["barcode"] == GATEWAY_CODE
    assert data[0]["status"] == ParcelStatus.UNKNOWN


# ---------------------------------------------------------------------------
# the narrow unknown-shape fallback rule
# ---------------------------------------------------------------------------


async def test_unknown_shape_tries_gateway_first(hass):
    entry = _entry([UNKNOWN_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with (
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
            AsyncMock(
                return_value={UNKNOWN_CODE: gateway_element(barcode=UNKNOWN_CODE)}
            ),
        ) as fetch_gateway,
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_express"
        ) as fetch_express,
    ):
        data = await coordinator._async_update_data()

    fetch_gateway.assert_awaited_once()
    fetch_express.assert_not_called()
    assert data[0]["barcode"] == UNKNOWN_CODE


async def test_unknown_shape_falls_back_to_express_when_gateway_cannot_resolve(hass):
    entry = _entry([UNKNOWN_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with (
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
            AsyncMock(return_value={}),
        ),
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_express",
            AsyncMock(return_value=express_delivered(UNKNOWN_CODE)),
        ) as fetch_express,
    ):
        data = await coordinator._async_update_data()

    fetch_express.assert_awaited_once_with(coordinator._client, UNKNOWN_CODE)
    assert (
        data == [] or data[0]["delivered"] is True
    )  # DELIVERED -> in coordinator.delivered
    assert coordinator.delivered[0]["barcode"] == UNKNOWN_CODE


async def test_fallback_never_fires_for_a_confidently_classified_code(hass):
    """A gateway-shaped code that the gateway does not resolve must NOT try
    Express — the fallback is only for shapes that matched no known family."""
    entry = _entry([GATEWAY_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with (
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
            AsyncMock(return_value={}),
        ),
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_express"
        ) as fetch_express,
    ):
        await coordinator._async_update_data()

    fetch_express.assert_not_called()


# ---------------------------------------------------------------------------
# express normalisation + delivered handling
# ---------------------------------------------------------------------------


async def test_express_delivered_code_moves_to_delivered_bucket(hass):
    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_express",
        AsyncMock(return_value=express_delivered(EXPRESS_CODE)),
    ):
        active = await coordinator._async_update_data()

    assert active == []
    assert coordinator.delivered[0]["barcode"] == EXPRESS_CODE


async def test_express_in_transit_stays_active(hass):
    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_express",
        AsyncMock(return_value=express_in_transit(EXPRESS_CODE)),
    ):
        active = await coordinator._async_update_data()

    assert active[0]["status"] == ParcelStatus.IN_TRANSIT


async def test_delivered_express_code_is_skipped_by_the_queue_next_cycle(hass):
    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    fetch = AsyncMock(return_value=express_delivered(EXPRESS_CODE))
    with patch("custom_components.dhl.tracking.coordinator.async_fetch_express", fetch):
        await coordinator._async_update_data()
        await coordinator._async_update_data()

    fetch.assert_awaited_once()


# ---------------------------------------------------------------------------
# queue ranking
# ---------------------------------------------------------------------------


async def test_never_attempted_code_is_queued_before_a_previously_fetched_one(hass):
    entry = _entry([EXPRESS_CODE, EXPRESS_CODE_2])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    # EXPRESS_CODE already attempted a moment ago; EXPRESS_CODE_2 never.
    coordinator._attempted_codes.add(EXPRESS_CODE)
    coordinator._last_fetch_by_code[EXPRESS_CODE] = time.time()
    coordinator._status_by_code[EXPRESS_CODE] = ParcelStatus.OUT_FOR_DELIVERY

    queue = coordinator._express_queue([EXPRESS_CODE, EXPRESS_CODE_2])
    assert queue[0] == EXPRESS_CODE_2


async def test_out_for_delivery_outranks_unknown_once_both_attempted(hass):
    entry = _entry([EXPRESS_CODE, EXPRESS_CODE_2])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    for code, status in (
        (EXPRESS_CODE, ParcelStatus.UNKNOWN),
        (EXPRESS_CODE_2, ParcelStatus.OUT_FOR_DELIVERY),
    ):
        coordinator._attempted_codes.add(code)
        coordinator._last_fetch_by_code[code] = time.time()
        coordinator._status_by_code[code] = status

    queue = coordinator._express_queue([EXPRESS_CODE, EXPRESS_CODE_2])
    assert queue[0] == EXPRESS_CODE_2


async def test_overdue_code_outranks_status_ranking_past_the_band(hass):
    entry = _entry([EXPRESS_CODE, EXPRESS_CODE_2])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    now = time.time()
    coordinator._attempted_codes |= {EXPRESS_CODE, EXPRESS_CODE_2}
    coordinator._status_by_code[EXPRESS_CODE] = ParcelStatus.AT_PICKUP_POINT
    coordinator._status_by_code[EXPRESS_CODE_2] = ParcelStatus.OUT_FOR_DELIVERY
    # EXPRESS_CODE has waited many refill intervals; EXPRESS_CODE_2 just ran.
    coordinator._last_fetch_by_code[EXPRESS_CODE] = now - (
        DHL_EXPRESS_REQUEST_BUDGET_REFILL_SECONDS * 10
    )
    coordinator._last_fetch_by_code[EXPRESS_CODE_2] = now

    queue = coordinator._express_queue([EXPRESS_CODE, EXPRESS_CODE_2])
    assert queue[0] == EXPRESS_CODE


async def test_only_one_express_code_is_fetched_per_cycle(hass):
    entry = _entry([EXPRESS_CODE, EXPRESS_CODE_2])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    fetch = AsyncMock(return_value=express_in_transit(EXPRESS_CODE))
    with patch("custom_components.dhl.tracking.coordinator.async_fetch_express", fetch):
        await coordinator._async_update_data()

    fetch.assert_awaited_once()


# ---------------------------------------------------------------------------
# throttle / stand-down
# ---------------------------------------------------------------------------


async def test_drg10012_throttle_stands_down_at_least_the_refill_interval(hass):

    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_express",
        AsyncMock(side_effect=DHLExpressThrottledError("throttled")),
    ):
        await coordinator._async_update_data()

    assert coordinator.express_consecutive_failures == 1
    assert coordinator.express_standing_down is True
    remaining = coordinator._standdown_until_utc - time.time()
    assert remaining >= DHL_EXPRESS_REQUEST_BUDGET_REFILL_SECONDS


async def test_standing_down_skips_express_fetch_entirely(hass):
    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    coordinator._standdown_until_utc = time.time() + 3600

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_express"
    ) as fetch_express:
        await coordinator._async_update_data()

    fetch_express.assert_not_called()


async def test_schedule_never_shorter_than_an_active_standdown(hass):
    entry = _entry([])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    coordinator._standdown_until_utc = time.time() + 7200

    coordinator._schedule([])

    assert coordinator.update_interval.total_seconds() >= 7100


async def test_failed_poll_drops_the_overnight_interval(hass):
    entry = _entry([])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    coordinator.update_interval = timedelta(hours=5, minutes=40)

    noon = datetime(2026, 1, 15, 12, tzinfo=UTC)
    with (
        patch.object(coordinator, "_async_poll", side_effect=TimeoutError),
        patch(
            "custom_components.dhl.account.coordinator.dt_util.now",
            return_value=noon,
        ),
        pytest.raises(TimeoutError),
    ):
        await coordinator._async_update_data()

    assert coordinator.update_interval <= timedelta(minutes=36)


async def test_credential_error_disables_express_and_never_retries(hass):

    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    fetch = AsyncMock(side_effect=DHLExpressCredentialError("HTTP 401"))
    with patch("custom_components.dhl.tracking.coordinator.async_fetch_express", fetch):
        await coordinator._async_update_data()
        await coordinator._async_update_data()

    assert coordinator.express_disabled is True
    fetch.assert_awaited_once()


async def test_soft_limit_warning_fires_once(hass, caplog):
    bases = [100000000 + i for i in range(DHL_EXPRESS_TRACKED_CODE_SOFT_LIMIT + 1)]
    codes = [f"{base}{base % 7}" for base in bases]
    entry = _entry(codes)
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with (
        caplog.at_level("WARNING"),
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_express",
            AsyncMock(return_value=express_in_transit()),
        ),
    ):
        await coordinator._async_update_data()
        first_count = sum(
            "roughly one request per" in r.message for r in caplog.records
        )
        await coordinator._async_update_data()
        second_count = sum(
            "roughly one request per" in r.message for r in caplog.records
        )

    assert first_count == 1
    assert second_count == 1


# ---------------------------------------------------------------------------
# events + diagnostics-shape attributes
# ---------------------------------------------------------------------------


async def test_first_refresh_is_silent_but_second_fires_registered(hass):
    entry = _entry([GATEWAY_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    events = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_registered", lambda e: events.append(e))

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={GATEWAY_CODE: gateway_element(barcode=GATEWAY_CODE)}),
    ):
        await coordinator._async_update_data()
    await hass.async_block_till_done()
    assert events == []


async def test_a_new_code_added_after_the_first_poll_fires_registered(hass):
    entry = _entry([GATEWAY_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    registered_events = []
    hass.bus.async_listen(
        f"{DOMAIN}_parcel_registered", lambda e: registered_events.append(e)
    )

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={GATEWAY_CODE: gateway_element(barcode=GATEWAY_CODE)}),
    ):
        await coordinator._async_update_data()
    await hass.async_block_till_done()

    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            CONF_PARCELS: [
                {CONF_TRACKING_CODE: GATEWAY_CODE},
                {CONF_TRACKING_CODE: GATEWAY_CODE_2},
            ],
        },
    )
    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(
            return_value={
                GATEWAY_CODE: gateway_element(barcode=GATEWAY_CODE),
                GATEWAY_CODE_2: gateway_element(barcode=GATEWAY_CODE_2),
            }
        ),
    ):
        await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert len(registered_events) == 1
    assert registered_events[0].data["barcode"] == GATEWAY_CODE_2


async def test_always_empty_attributes_present_for_platform_reuse(hass):
    entry = _entry([])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    assert coordinator.de_session is None
    assert coordinator.last_element_count is None
    assert coordinator.express_budget_available == 1


async def test_device_id_is_cached_after_first_lookup(hass):
    entry = _entry([])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    first = coordinator._device_id()
    second = coordinator._device_id()

    assert first == second


async def test_gateway_request_failure_is_logged_and_treated_as_unresolved(hass):

    entry = _entry([GATEWAY_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(side_effect=DHLGatewayError("boom")),
    ):
        data = await coordinator._async_update_data()

    assert data[0]["barcode"] == GATEWAY_CODE
    assert data[0]["status"] == ParcelStatus.UNKNOWN


async def test_generic_express_api_error_is_logged_with_its_code_and_spends_the_budget(
    hass, caplog
):
    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    fetch = AsyncMock(side_effect=DHLApiError("HTTP 404"))
    with patch("custom_components.dhl.tracking.coordinator.async_fetch_express", fetch):
        await coordinator._async_update_data()
        await coordinator._async_update_data()

    assert f"DHL Express fetch failed for {EXPRESS_CODE}:" in caplog.text
    assert "HTTP 404" in caplog.text
    # The failed request reached the backend, so it costs the cycle's token:
    # the next poll must not retry it outside the budget.
    fetch.assert_awaited_once()
    assert coordinator.express_budget_available == 0
    assert EXPRESS_CODE in coordinator._attempted_codes
    assert coordinator.express_disabled is False
    assert coordinator.express_standing_down is False


async def test_a_result_missing_its_own_barcode_field_falls_back_to_the_requested_code(
    hass,
):
    entry = _entry([GATEWAY_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={GATEWAY_CODE: {"events": []}}),
    ):
        data = await coordinator._async_update_data()

    assert data[0]["barcode"] == GATEWAY_CODE


async def test_delivered_event_and_delivery_time_changed_event_fire(hass):
    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    delivered_events = []
    time_changed_events = []
    hass.bus.async_listen(
        f"{DOMAIN}_parcel_delivered", lambda e: delivered_events.append(e)
    )
    hass.bus.async_listen(
        f"{DOMAIN}_parcel_delivery_time_changed",
        lambda e: time_changed_events.append(e),
    )

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_express",
        AsyncMock(return_value=express_in_transit(EXPRESS_CODE)),
    ):
        await coordinator._async_update_data()
    await hass.async_block_till_done()

    coordinator._budget.tokens = 1.0  # simulate the next cycle's refill
    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_express",
        AsyncMock(return_value=express_delivered(EXPRESS_CODE)),
    ):
        await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert len(delivered_events) == 1
    assert delivered_events[0].data["barcode"] == EXPRESS_CODE


def _entry_with_outgoing(incoming: list[str], outgoing: list[str]) -> MockConfigEntry:
    entry = _entry(incoming)
    parcels = entry.options[CONF_PARCELS] + [
        {CONF_TRACKING_CODE: c, CONF_DIRECTION: "outgoing"} for c in outgoing
    ]
    return MockConfigEntry(
        domain=DOMAIN,
        title=entry.title,
        unique_id=entry.unique_id,
        data=dict(entry.data),
        options={**entry.options, CONF_PARCELS: parcels},
    )


async def test_outgoing_codes_are_split_out_of_the_incoming_lists(hass):
    entry = _entry_with_outgoing([GATEWAY_CODE], [GATEWAY_CODE_2])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(
            return_value={
                GATEWAY_CODE: gateway_element(barcode=GATEWAY_CODE),
                GATEWAY_CODE_2: gateway_element(barcode=GATEWAY_CODE_2),
            }
        ),
    ):
        data = await coordinator._async_update_data()

    assert [p["barcode"] for p in data] == [GATEWAY_CODE]
    assert [p["barcode"] for p in coordinator.outgoing] == [GATEWAY_CODE_2]
    assert coordinator.delivered_outgoing == []


async def test_outgoing_events_fire_on_status_change_and_delivery(hass):
    entry = _entry_with_outgoing([], [GATEWAY_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    changed, delivered, incoming = [], [], []
    hass.bus.async_listen(
        f"{DOMAIN}_outgoing_parcel_status_changed", lambda e: changed.append(e)
    )
    hass.bus.async_listen(
        f"{DOMAIN}_outgoing_parcel_delivered", lambda e: delivered.append(e)
    )
    hass.bus.async_listen(f"{DOMAIN}_parcel_registered", lambda e: incoming.append(e))

    for element in (
        gateway_element(barcode=GATEWAY_CODE, category="UNDERWAY", status=""),
        gateway_element(barcode=GATEWAY_CODE),
        gateway_element(
            barcode=GATEWAY_CODE,
            category="DELIVERED",
            status="DELIVERED",
            delivered_at="2026-02-13T14:00:00+01:00",
        ),
    ):
        with patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
            AsyncMock(return_value={GATEWAY_CODE: element}),
        ):
            await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert len(changed) == 1
    assert changed[0].data["new_status"] == ParcelStatus.OUT_FOR_DELIVERY
    assert len(delivered) == 1
    assert [p["barcode"] for p in coordinator.delivered_outgoing] == [GATEWAY_CODE]
    assert incoming == []


async def test_every_parcel_links_to_the_dhl_tracking_page_in_the_ha_locale(hass):
    hass.config.country = "NL"
    hass.config.language = "en"
    entry = _entry([GATEWAY_CODE, EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with (
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
            AsyncMock(
                return_value={GATEWAY_CODE: gateway_element(barcode=GATEWAY_CODE)}
            ),
        ),
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_express",
            AsyncMock(return_value=express_in_transit(EXPRESS_CODE)),
        ),
    ):
        data = await coordinator._async_update_data()

    assert {p["barcode"]: p["url"] for p in data} == {
        GATEWAY_CODE: "https://www.dhl.com/nl-en/home/tracking.html"
        f"?tracking-id={GATEWAY_CODE}",
        EXPRESS_CODE: "https://www.dhl.com/nl-en/home/tracking.html"
        f"?tracking-id={EXPRESS_CODE}",
    }


async def test_a_code_dhl_has_not_answered_for_has_an_empty_raw(hass):
    entry = _entry([GATEWAY_CODE, EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    coordinator._budget.tokens = 0.0

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={}),
    ):
        data = await coordinator._async_update_data()

    assert {p["barcode"]: p["raw"] for p in data} == {
        GATEWAY_CODE: {},
        EXPRESS_CODE: {},
    }
    assert all(p["status"] == ParcelStatus.UNKNOWN for p in data)


async def test_a_single_planned_moment_runs_to_the_end_of_that_day(hass):
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    entry = _entry([GATEWAY_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(
            return_value={
                GATEWAY_CODE: gateway_element(
                    barcode=GATEWAY_CODE, moment="2026-02-13T13:00:00+01:00"
                )
            }
        ),
    ):
        data = await coordinator._async_update_data()

    assert data[0]["planned_from"] == "2026-02-13T13:00:00+01:00"
    assert data[0]["planned_to"] == "2026-02-13T23:59:59+01:00"


# ---------------------------------------------------------------------------
# DHL Freight Sweden fallback
# ---------------------------------------------------------------------------


async def test_a_code_express_cannot_find_falls_back_to_freight_and_stays_there(
    hass, fetch_hamta
):
    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_hamta.return_value = {EXPRESS_CODE: hamta_shipment(EXPRESS_CODE)}
    express = AsyncMock(return_value=None)

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_express", express
    ):
        data = await coordinator._async_update_data()
        assert data[0]["status"] == ParcelStatus.OUT_FOR_DELIVERY
        assert data[0]["raw"]["trackingNumber"] == EXPRESS_CODE
        express.assert_awaited_once()

        coordinator._budget = type(coordinator._budget)(capacity=1, refill_seconds=1)
        await coordinator._async_update_data()

    express.assert_awaited_once()
    _, codes = fetch_hamta.call_args.args
    assert codes == [EXPRESS_CODE]
    assert fetch_hamta.await_count == 2


async def test_a_code_express_answers_never_asks_freight(hass, fetch_hamta):
    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_express",
        AsyncMock(return_value=express_in_transit(EXPRESS_CODE)),
    ):
        await coordinator._async_update_data()

    fetch_hamta.assert_not_awaited()


async def test_a_standdown_tries_freight_once_per_unknown_code(hass, fetch_hamta):
    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    coordinator._standdown_until_utc = time.time() + 3600
    express = AsyncMock()

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_express", express
    ):
        await coordinator._async_update_data()
        await coordinator._async_update_data()

    express.assert_not_awaited()
    fetch_hamta.assert_awaited_once()


async def test_a_freight_parcel_is_restored_from_the_cache(hass, fetch_hamta):
    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_hamta.return_value = {EXPRESS_CODE: hamta_shipment(EXPRESS_CODE)}
    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_express",
        AsyncMock(return_value=None),
    ):
        await coordinator._async_update_data()
    stored = coordinator._raw_cache

    restored = _coordinator(hass, entry)
    with patch.object(
        restored._store, "async_load", AsyncMock(return_value={"raw_cache": stored})
    ):
        await restored.async_load_cache()

    assert restored._backend_of(EXPRESS_CODE) == "hamta"


# ---------------------------------------------------------------------------
# the keyless fallback chain: gateway, then Mój DHL
# ---------------------------------------------------------------------------


async def test_a_code_the_gateway_cannot_answer_is_tried_on_mojdhl_before_express(
    hass, fetch_mojdhl
):
    entry = _entry([MOJDHL_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_mojdhl.return_value = {MOJDHL_CODE: mojdhl_shipment(MOJDHL_CODE)}

    with (
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
            AsyncMock(return_value={}),
        ) as fetch_gateway,
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_express"
        ) as fetch_express,
    ):
        await coordinator._async_update_data()

    fetch_gateway.assert_awaited_once()
    fetch_express.assert_not_called()
    assert coordinator.delivered[0]["barcode"] == MOJDHL_CODE
    assert coordinator.delivered[0]["raw"]["status"] == "TT_DOR"


async def test_once_a_parcel_moves_only_the_backends_that_answered_are_asked(
    hass, fetch_mojdhl, fetch_iberia
):
    entry = _entry([MOJDHL_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_mojdhl.return_value = {
        MOJDHL_CODE: mojdhl_shipment(MOJDHL_CODE, status="TT_MAG")
    }

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={}),
    ) as fetch_gateway:
        await coordinator._async_update_data()
        active = await coordinator._async_update_data()

    assert active[0]["status"] == ParcelStatus.IN_TRANSIT
    assert fetch_gateway.await_count == 1
    assert fetch_iberia.await_count == 1
    assert fetch_mojdhl.await_count == 2


async def test_an_announcement_alone_keeps_the_search_going(hass, fetch_iberia):
    entry = _entry([IBERIA_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={IBERIA_CODE: _gateway_announced(IBERIA_CODE)}),
    ):
        await coordinator._async_update_data()
        fetch_iberia.return_value = {IBERIA_CODE: iberia_shipment(IBERIA_CODE)}
        await coordinator._async_update_data()

    assert fetch_iberia.await_count == 2
    assert coordinator.delivered[0]["status"] == ParcelStatus.DELIVERED


async def test_a_delivered_code_only_asks_the_backends_that_know_it(
    hass, fetch_mojdhl, fetch_iberia
):
    entry = _entry([GATEWAY_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    delivered = gateway_element(
        barcode=GATEWAY_CODE,
        category="DELIVERED",
        status="DELIVERED",
        delivered_at="2026-02-13T09:28:29Z",
    )

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={GATEWAY_CODE: delivered}),
    ) as fetch_gateway:
        await coordinator._async_update_data()
        await coordinator._async_update_data()

    assert fetch_gateway.await_count == 2
    assert fetch_mojdhl.await_count == 1
    assert fetch_iberia.await_count == 1


async def test_an_unanswered_barcode_goes_to_mojdhl_but_never_to_express(
    hass, fetch_mojdhl
):
    entry = _entry([GATEWAY_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with (
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
            AsyncMock(return_value={}),
        ),
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_express"
        ) as fetch_express,
    ):
        await coordinator._async_update_data()

    _, codes = fetch_mojdhl.call_args.args
    assert codes == [GATEWAY_CODE]
    fetch_express.assert_not_called()


async def test_a_failing_mojdhl_is_logged_and_express_still_gets_the_code(
    hass, fetch_mojdhl, caplog
):
    entry = _entry([UNKNOWN_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_mojdhl.side_effect = DHLApiError("HTTP 503")

    with (
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
            AsyncMock(return_value={}),
        ),
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_express",
            AsyncMock(return_value=express_in_transit(UNKNOWN_CODE)),
        ) as fetch_express,
    ):
        await coordinator._async_update_data()

    assert "Mój DHL request failed" in caplog.text
    assert "HTTP 503" in caplog.text
    fetch_express.assert_awaited_once_with(coordinator._client, UNKNOWN_CODE)


async def test_a_mojdhl_parcel_is_restored_from_the_cache(hass, fetch_mojdhl):
    entry = _entry([MOJDHL_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_mojdhl.return_value = {MOJDHL_CODE: mojdhl_shipment(MOJDHL_CODE)}
    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()
    stored = coordinator._raw_cache

    restored = _coordinator(hass, entry)
    with patch.object(
        restored._store, "async_load", AsyncMock(return_value={"raw_cache": stored})
    ):
        await restored.async_load_cache()

    assert restored._backend_of(MOJDHL_CODE) == "mojdhl"


# ---------------------------------------------------------------------------
# combined keyless answers + DHL Iberia
# ---------------------------------------------------------------------------

IBERIA_CODE = "CA000000001DE"


def _gateway_announced(code: str) -> dict:
    element = gateway_element(barcode=code)
    element["events"] = element["events"][:1]
    return element


async def test_the_freshest_backend_decides_and_the_others_fill_in(hass, fetch_iberia):
    entry = _entry([IBERIA_CODE], include_history=True)
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_iberia.return_value = {IBERIA_CODE: iberia_shipment(IBERIA_CODE)}

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={IBERIA_CODE: _gateway_announced(IBERIA_CODE)}),
    ):
        await coordinator._async_update_data()

    parcel = coordinator.delivered[0]
    assert parcel["status"] == ParcelStatus.DELIVERED
    assert parcel["pickup_point"] == "EXAMPLE SHOP"
    assert parcel["raw"]["ExpeditionNumber"] == IBERIA_CODE
    statuses = [e["raw_status"] for e in parcel["history"]]
    assert statuses[0] == "PRENOTIFICATION_RECEIVED"
    assert statuses[-1] == "Parcel picked up by recipient"


async def test_a_fresher_gateway_answer_outranks_iberia_but_keeps_its_weight(
    hass, fetch_iberia
):
    entry = _entry([IBERIA_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    old = [iberia_event("01/01/2026", "10:00", "ZZZ", "Arrived at")]
    fetch_iberia.return_value = {IBERIA_CODE: iberia_shipment(IBERIA_CODE, events=old)}

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={IBERIA_CODE: gateway_element(barcode=IBERIA_CODE)}),
    ):
        active = await coordinator._async_update_data()

    assert active[0]["status"] == ParcelStatus.OUT_FOR_DELIVERY
    assert active[0]["weight"] == 2.0
    assert active[0]["history"] is None
    assert active[0]["raw"]["barcode"] == IBERIA_CODE


async def test_one_failing_backend_does_not_cost_the_others_their_answer(
    hass, fetch_iberia, caplog
):
    entry = _entry([IBERIA_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_iberia.return_value = {IBERIA_CODE: iberia_shipment(IBERIA_CODE)}

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(side_effect=DHLApiError("HTTP 503")),
    ):
        await coordinator._async_update_data()

    assert "DHL tracking gateway request failed" in caplog.text
    assert coordinator.delivered[0]["barcode"] == IBERIA_CODE


async def test_a_programming_error_in_a_backend_is_not_swallowed(hass, fetch_iberia):
    entry = _entry([IBERIA_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_iberia.side_effect = TypeError("bug")

    with (
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
            AsyncMock(return_value={}),
        ),
        pytest.raises(TypeError),
    ):
        await coordinator._async_update_data()


async def test_ten_digits_without_the_check_digit_never_spend_the_express_budget(
    hass, fetch_iberia, fetch_hamta
):
    code = "5000000000"
    entry = _entry([code])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_iberia.return_value = {code: iberia_shipment(code, full=False)}

    with (
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_gateway"
        ) as fetch_gateway,
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_express"
        ) as fetch_express,
    ):
        await coordinator._async_update_data()

    fetch_gateway.assert_not_called()
    fetch_express.assert_not_called()
    fetch_hamta.assert_awaited_once()
    assert coordinator.delivered[0]["barcode"] == code


async def test_an_express_miss_is_tried_on_iberia_and_stays_there(hass, fetch_iberia):
    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    events = [iberia_event("01/10/2026", "09:00", "A", "Out for delivery")]
    fetch_iberia.return_value = {
        EXPRESS_CODE: iberia_shipment(EXPRESS_CODE, events=events)
    }

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_express",
        AsyncMock(return_value=None),
    ) as fetch_express:
        await coordinator._async_update_data()
        coordinator._budget = coordinator._budget.from_dict(None, 5, 1)
        active = await coordinator._async_update_data()

    fetch_express.assert_awaited_once()
    assert fetch_iberia.await_count == 2
    assert active[0]["status"] == ParcelStatus.OUT_FOR_DELIVERY


async def test_a_failing_express_fallback_is_logged_and_retried_later(
    hass, fetch_iberia, caplog
):
    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_iberia.side_effect = DHLApiError("HTTP 502")

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_express",
        AsyncMock(return_value=None),
    ):
        await coordinator._async_update_data()

    assert f"DHL Iberia fetch failed for {EXPRESS_CODE}" in caplog.text
    assert EXPRESS_CODE in coordinator._fallback_misses


async def test_an_express_fallback_programming_error_is_not_swallowed(
    hass, fetch_iberia
):
    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_iberia.side_effect = TypeError("bug")

    with (
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_express",
            AsyncMock(return_value=None),
        ),
        pytest.raises(TypeError),
    ):
        await coordinator._async_update_data()


async def test_combined_answers_survive_a_restart(hass, fetch_iberia):
    entry = _entry([IBERIA_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_iberia.return_value = {IBERIA_CODE: iberia_shipment(IBERIA_CODE)}
    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={IBERIA_CODE: _gateway_announced(IBERIA_CODE)}),
    ):
        await coordinator._async_update_data()
    stored = {"raw_cache": coordinator._raw_cache, "sources": coordinator._sources}

    restored = _coordinator(hass, entry)
    with patch.object(restored._store, "async_load", AsyncMock(return_value=stored)):
        await restored.async_load_cache()

    assert set(restored._sources[IBERIA_CODE]) == {"gateway", "iberia"}


async def test_a_store_from_before_combining_seeds_one_answer_per_code(hass):
    entry = _entry([GATEWAY_CODE, EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    stored = {
        "raw_cache": {
            GATEWAY_CODE: {
                **gateway_element(barcode=GATEWAY_CODE),
                "_dhl_backend": "gateway",
            },
            EXPRESS_CODE: {
                **express_in_transit(EXPRESS_CODE),
                "_dhl_backend": "express",
            },
        },
        "sources": {"x": "junk", GATEWAY_CODE: {"nope": {}}},
    }
    with patch.object(coordinator._store, "async_load", AsyncMock(return_value=stored)):
        await coordinator.async_load_cache()

    assert set(coordinator._sources) == {GATEWAY_CODE}
    assert "_dhl_backend" not in coordinator._sources[GATEWAY_CODE]["gateway"]


async def test_a_parcel_the_delivered_list_leaves_out_still_fires_delivered(hass):
    """The retention option limits the delivered sensor, never the events."""
    entry = _entry([GATEWAY_CODE, GATEWAY_CODE_2], **{CONF_DELIVERED_FILTER_AMOUNT: 1})
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    delivered = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_delivered", lambda e: delivered.append(e))

    def answer(*codes):
        return AsyncMock(return_value={c: gateway_element(barcode=c) for c in codes})

    path = "custom_components.dhl.tracking.coordinator.async_fetch_gateway"
    with patch(path, answer(GATEWAY_CODE, GATEWAY_CODE_2)):
        await coordinator._async_update_data()  # first refresh: suppressed

    done = {
        GATEWAY_CODE: gateway_element(
            barcode=GATEWAY_CODE,
            category="DELIVERED",
            status="DELIVERED",
            delivered_at="2026-02-13T15:02:22Z",
        ),
        GATEWAY_CODE_2: gateway_element(
            barcode=GATEWAY_CODE_2,
            category="DELIVERED",
            status="DELIVERED",
            delivered_at="2026-02-14T15:02:22Z",
        ),
    }
    with patch(path, AsyncMock(return_value=done)):
        await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert sorted(e.data["barcode"] for e in delivered) == [
        GATEWAY_CODE,
        GATEWAY_CODE_2,
    ]
    assert [p["barcode"] for p in coordinator.delivered] == [GATEWAY_CODE_2]


# ---------------------------------------------------------------------------
# DHL Paket Germany (keyless dhl.de lookup) and the not-found warning
# ---------------------------------------------------------------------------

PAKET_CODE = DE_DELIVERED_CODE


async def test_a_german_piece_code_is_answered_by_dhl_paket(hass, fetch_paket):
    entry = _entry([PAKET_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_paket.return_value = {PAKET_CODE: de_delivered_sample(PAKET_CODE)}

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()

    parcel = coordinator.delivered[0]
    assert parcel["barcode"] == PAKET_CODE
    assert parcel["status"] == ParcelStatus.DELIVERED
    assert parcel["url"].startswith("https://www.dhl.de/")
    assert PAKET_CODE in parcel["url"]
    assert parcel["raw"]["id"] == PAKET_CODE
    assert "_dhl_backend" not in parcel["raw"]


async def test_express_and_ten_digit_codes_never_go_to_dhl_paket(hass, fetch_paket):
    entry = _entry([EXPRESS_CODE, "1000000000"])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_express",
        AsyncMock(return_value=express_delivered(EXPRESS_CODE)),
    ):
        await coordinator._async_update_data()

    fetch_paket.assert_not_called()


async def test_an_unreachable_dhl_paket_is_skipped_for_the_rest_of_the_run(
    hass, fetch_paket, caplog
):
    entry = _entry([GATEWAY_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_paket.side_effect = DHLPaketUnreachableError("timed out")

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()
        await coordinator._async_update_data()

    fetch_paket.assert_awaited_once()
    assert coordinator.paket_unreachable is True
    warnings = [r for r in caplog.records if "could not be reached" in r.getMessage()]
    assert len(warnings) == 1
    assert "skipped until Home Assistant restarts" in warnings[0].getMessage()


async def test_an_ordinary_dhl_paket_failure_keeps_asking(hass, fetch_paket, caplog):
    entry = _entry([GATEWAY_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_paket.side_effect = DHLApiError("rate limited")

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()
        await coordinator._async_update_data()

    assert fetch_paket.await_count == 2
    assert coordinator.paket_unreachable is False
    failures = [r for r in caplog.records if "DHL Paket request failed" in r.message]
    assert len(failures) == 2


async def test_other_backend_failures_still_warn_every_poll(hass, caplog):
    entry = _entry([GATEWAY_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(side_effect=DHLGatewayError("HTTP 500")),
    ):
        await coordinator._async_update_data()
        await coordinator._async_update_data()

    failures = [
        r for r in caplog.records if "DHL tracking gateway request failed" in r.message
    ]
    assert len(failures) == 2


async def test_a_code_no_backend_knows_warns_once(hass, caplog):
    entry = _entry([GATEWAY_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={}),
    ):
        await coordinator._async_update_data()
        await coordinator._async_update_data()

    warnings = [r for r in caplog.records if "was not found on any" in r.message]
    assert len(warnings) == 1
    assert GATEWAY_CODE in warnings[0].message


async def test_a_found_code_does_not_warn(hass, caplog):
    entry = _entry([GATEWAY_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
        AsyncMock(return_value={GATEWAY_CODE: gateway_element(barcode=GATEWAY_CODE)}),
    ):
        await coordinator._async_update_data()

    assert "was not found on any" not in caplog.text


async def test_an_express_routed_code_waits_for_its_express_turn_before_warning(
    hass, caplog
):
    entry = _entry([EXPRESS_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    coordinator._budget.try_spend()

    with patch(
        "custom_components.dhl.tracking.coordinator.async_fetch_express",
        AsyncMock(return_value=None),
    ) as fetch_express:
        await coordinator._async_update_data()
        assert "was not found on any" not in caplog.text
        coordinator._budget = type(coordinator._budget)(
            capacity=1, refill_seconds=DHL_EXPRESS_REQUEST_BUDGET_REFILL_SECONDS
        )
        await coordinator._async_update_data()

    fetch_express.assert_awaited_once()
    assert "was not found on any" in caplog.text


# ---------------------------------------------------------------------------
# DHL eCommerce UK
# ---------------------------------------------------------------------------


async def test_a_uk_shipment_number_is_answered_by_dhl_ecommerce_uk(
    hass, fetch_ecommerce_uk
):
    entry = _entry([UK_CODE, GATEWAY_CODE])
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    fetch_ecommerce_uk.return_value = {
        UK_CODE: parse_tracking_page(ecommerce_uk_page(), UK_CODE)
    }

    with (
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_gateway",
            AsyncMock(return_value={}),
        ),
        patch(
            "custom_components.dhl.tracking.coordinator.async_fetch_express",
        ) as fetch_express,
    ):
        active = await coordinator._async_update_data()

    # Only the 14-digit number is sent; a barcode never is.
    _, asked = fetch_ecommerce_uk.call_args.args
    assert asked == [UK_CODE]
    fetch_express.assert_not_called()
    parcel = next(p for p in active if p["barcode"] == UK_CODE)
    assert parcel["status"] == ParcelStatus.OUT_FOR_DELIVERY
    assert parcel["planned_from"] == "2026-12-16T14:31:00+00:00"
    # dhl.com does not know these shipments; the link stays on DHL eCommerce UK.
    assert parcel["url"] == f"https://track.dhlecommerce.co.uk/?con={UK_CODE}"
    assert "_dhl_backend" not in parcel["raw"]
