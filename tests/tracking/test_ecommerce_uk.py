"""Tests for the DHL eCommerce UK backend: page parser, fetch and normalizer."""

import logging
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.dhl.const import DHLApiError, ParcelStatus
from custom_components.dhl.tracking.ecommerce_uk import (
    async_fetch_ecommerce_uk,
    ecommerce_uk_shaped,
    normalize_parcel_ecommerce_uk,
    parse_tracking_page,
)

from .payloads import (
    UK_CODE,
    UK_OUT_FOR_DELIVERY_EVENTS,
    ecommerce_uk_event,
    ecommerce_uk_page,
)

UK_EVENTS_AT_DEPOT = [
    ecommerce_uk_event("16th December 2026", "08:32", "is at the delivery depot"),
    ecommerce_uk_event("15th December 2026", "18:08", "has been collected"),
]


def _parcel(page: str, *, include_history: bool = False) -> dict:
    raw = parse_tracking_page(page, UK_CODE)
    assert raw is not None
    return normalize_parcel_ecommerce_uk(raw, include_history=include_history)


def test_the_page_is_reduced_to_a_small_raw():
    raw = parse_tracking_page(ecommerce_uk_page(), UK_CODE)
    assert raw == {
        "shipment_number": UK_CODE,
        "headline": f"Your shipment {UK_CODE} (1 parcel expected) is out for delivery",
        "delivery_message": (
            "due to be delivered on Wednesday 16th December 2026"
            " between 14:31 and 15:31"
        ),
        "expected_delivery_date": "16/12/2026",
        "steps_reached": ["Collected", "At sortation facility", "In transit"],
        "events": [
            {
                "date": "16th December 2026",
                "time": "08:52",
                "message": f"Your shipment {UK_CODE} is out for delivery",
            },
            {
                "date": "16th December 2026",
                "time": "08:32",
                "message": f"Your shipment {UK_CODE} is at the delivery depot",
            },
            {
                "date": "15th December 2026",
                "time": "18:08",
                "message": f"Your shipment {UK_CODE} has been collected",
            },
        ],
    }


def test_the_not_found_page_is_no_answer():
    assert parse_tracking_page(ecommerce_uk_page(headline=None), UK_CODE) is None


def test_a_page_for_another_number_is_no_answer():
    assert parse_tracking_page(ecommerce_uk_page("60100000000002"), UK_CODE) is None


def test_out_for_delivery_with_the_announced_window():
    parcel = _parcel(ecommerce_uk_page(), include_history=True)
    assert parcel["status"] == ParcelStatus.OUT_FOR_DELIVERY
    assert parcel["raw_status"] == "Out for delivery"
    assert parcel["delivered"] is False
    # UK wall time: GMT in December.
    assert parcel["planned_from"] == "2026-12-16T14:31:00+00:00"
    assert parcel["planned_to"] == "2026-12-16T15:31:00+00:00"
    assert parcel["url"] == f"https://track.dhlecommerce.co.uk/?con={UK_CODE}"
    assert parcel["barcode"] == UK_CODE
    assert [h["raw_status"] for h in parcel["history"]] == [
        "Collected",
        "At the delivery depot",
        "Out for delivery",
    ]
    assert parcel["history"][0]["timestamp"] == "2026-12-15T18:08:00+00:00"
    assert [h["status"] for h in parcel["history"]] == [
        ParcelStatus.IN_TRANSIT,
        ParcelStatus.IN_TRANSIT,
        ParcelStatus.OUT_FOR_DELIVERY,
    ]


def test_summer_times_carry_the_bst_offset():
    page = ecommerce_uk_page(
        delivery_message=(
            "Your shipment is due to be delivered on Friday 3rd July 2026"
            " between 09:05 and 10:05"
        ),
        events=[ecommerce_uk_event("3rd July 2026", "07:40", "is out for delivery")],
    )
    parcel = _parcel(page, include_history=True)
    assert parcel["planned_from"] == "2026-07-03T09:05:00+01:00"
    assert parcel["history"][0]["timestamp"] == "2026-07-03T07:40:00+01:00"


def test_only_an_expected_date_is_a_whole_day():
    parcel = _parcel(
        ecommerce_uk_page(
            headline="is at the delivery depot",
            delivery_message=None,
            events=UK_EVENTS_AT_DEPOT,
        )
    )
    assert parcel["status"] == ParcelStatus.IN_TRANSIT
    assert parcel["planned_from"] == "2026-12-16T00:00:00+00:00"
    assert parcel["planned_to"] == "2026-12-16T23:59:59+00:00"


def test_delivered_takes_the_delivery_scan_and_drops_the_window():
    events = [
        ecommerce_uk_event("16th December 2026", "14:47", "is delivered"),
        *UK_EVENTS_AT_DEPOT,
    ]
    parcel = _parcel(
        ecommerce_uk_page(headline="is delivered", steps_reached=4, events=events)
    )
    assert parcel["status"] == ParcelStatus.DELIVERED
    assert parcel["delivered"] is True
    assert parcel["delivered_at"] == "2026-12-16T14:47:00+00:00"
    assert parcel["raw_status"] == "Delivered"
    assert parcel["planned_from"] is None
    assert parcel["planned_to"] is None


def test_an_unknown_headline_falls_back_to_the_newest_known_event_and_warns_once(
    caplog,
):
    page = ecommerce_uk_page(headline="is with a neighbour")
    with caplog.at_level(logging.WARNING):
        first = _parcel(page)
        _parcel(page)
    assert first["status"] == ParcelStatus.OUT_FOR_DELIVERY
    # The carrier's own words still describe the parcel.
    assert first["raw_status"] == "With a neighbour"
    warnings = [r for r in caplog.records if "is with a neighbour" in r.getMessage()]
    assert len(warnings) == 1


def test_a_known_phrase_with_more_text_after_it_still_maps():
    events = [
        ecommerce_uk_event(
            "16th December 2026", "12:40", "is delivered and signed for by A Person"
        ),
        *UK_OUT_FOR_DELIVERY_EVENTS,
    ]
    parcel = _parcel(
        ecommerce_uk_page(
            headline="is delivered and signed for by A Person",
            steps_reached=4,
            events=events,
        )
    )
    assert parcel["status"] == ParcelStatus.DELIVERED
    assert parcel["delivered_at"] == "2026-12-16T12:40:00+00:00"
    assert parcel["raw_status"] == "Delivered"


def test_a_phrase_only_starting_like_a_known_one_is_not_it():
    parcel = _parcel(ecommerce_uk_page(headline="is deliveredness", steps_reached=0))
    # Falls back to the newest known event, not to 'delivered'.
    assert parcel["status"] == ParcelStatus.OUT_FOR_DELIVERY


def test_names_in_the_page_do_not_reach_raw_or_the_log(caplog):
    events = [
        ecommerce_uk_event("16th December 2026", "12:40", "was left with A Person"),
        ecommerce_uk_event("16th December 2026", "12:39", "is delivered to A Person"),
    ]
    page = ecommerce_uk_page(
        headline="was left with A Person",
        delivery_message="Signed for by A Person on Wednesday 16th December 2026 at 12:40",
        steps_reached=4,
        events=events,
    )
    with caplog.at_level(logging.WARNING):
        raw = parse_tracking_page(page, UK_CODE)
        assert raw is not None
        parcel = normalize_parcel_ecommerce_uk(raw, include_history=True)
    assert "Person" not in repr(raw)
    assert "Person" not in repr(parcel)
    assert "Person" not in caplog.text
    # Only "due to be delivered …" is kept from the delivery message.
    assert raw["delivery_message"] is None
    assert (
        raw["headline"] == f"Your shipment {UK_CODE} (1 parcel expected) was left with"
    )
    assert raw["events"][1]["message"] == f"Your shipment {UK_CODE} is delivered"
    assert parcel["status"] == ParcelStatus.DELIVERED
    assert parcel["raw_status"] == "Was left with"
    # An event that does not map has no status in history.
    assert [h["status"] for h in parcel["history"]] == [ParcelStatus.DELIVERED, None]
    # The signed-for date is not read as a delivery window.
    assert parcel["planned_from"] is None


def test_an_unknown_phrase_is_keyed_by_its_first_few_lowercase_words(caplog):
    page = ecommerce_uk_page(headline="could not be delivered today as nobody was in")
    with caplog.at_level(logging.WARNING):
        raw = parse_tracking_page(page, UK_CODE)
        assert raw is not None
        normalize_parcel_ecommerce_uk(raw)
    assert raw["headline"].endswith("(1 parcel expected) could not be delivered")
    assert "'could not be delivered'" in caplog.text
    assert "nobody" not in caplog.text


def test_an_unknown_phrase_starting_with_a_capital_has_an_empty_key():
    raw = parse_tracking_page(ecommerce_uk_page(headline="Smith has it"), UK_CODE)
    assert raw is not None
    assert raw["headline"] == f"Your shipment {UK_CODE} (1 parcel expected)"
    parcel = normalize_parcel_ecommerce_uk(raw)
    assert parcel["status"] == ParcelStatus.OUT_FOR_DELIVERY
    assert parcel["raw_status"] is None


def test_unknown_wording_everywhere_falls_back_to_the_progress_bar():
    events = [ecommerce_uk_event("16th December 2026", "15:00", "was left safe")]
    parcel = _parcel(
        ecommerce_uk_page(headline="was left safe", steps_reached=4, events=events)
    )
    assert parcel["status"] == ParcelStatus.DELIVERED
    # The only scan is not the delivery, so its time is not the delivery time.
    assert parcel["delivered_at"] is None


def test_no_events_and_no_steps_is_registered():
    parcel = _parcel(
        ecommerce_uk_page(
            headline="has new wording",
            delivery_message=None,
            expected_date=None,
            steps_reached=0,
            events=[],
        )
    )
    assert parcel["status"] == ParcelStatus.REGISTERED
    assert parcel["planned_from"] is None


def test_unknown_wording_part_way_along_the_bar_is_in_transit():
    events = [ecommerce_uk_event("16th December 2026", "09:00", "was re-routed")]
    parcel = _parcel(
        ecommerce_uk_page(headline="was re-routed", steps_reached=2, events=events)
    )
    assert parcel["status"] == ParcelStatus.IN_TRANSIT


def test_a_window_date_without_times_is_a_whole_day():
    parcel = _parcel(
        ecommerce_uk_page(
            delivery_message=(
                "Your shipment is due to be delivered on Wednesday 16th December 2026"
            ),
            expected_date=None,
        )
    )
    assert parcel["planned_from"] == "2026-12-16T00:00:00+00:00"
    assert parcel["planned_to"] == "2026-12-16T23:59:59+00:00"


def test_an_unreadable_expected_date_is_no_window():
    parcel = _parcel(ecommerce_uk_page(delivery_message=None, expected_date="soon"))
    assert parcel["planned_from"] is None
    assert parcel["planned_to"] is None


def test_unreadable_event_dates_and_times_leave_the_timestamp_empty():
    events = [
        ecommerce_uk_event("16th December 2026", "late", "is delivered"),
        ecommerce_uk_event("31st February 2026", "08:32", "is at the delivery depot"),
        ecommerce_uk_event("yesterday", "18:08", "has been collected"),
    ]
    parcel = _parcel(
        ecommerce_uk_page(headline="is delivered", steps_reached=4, events=events),
        include_history=True,
    )
    assert parcel["status"] == ParcelStatus.DELIVERED
    assert parcel["delivered_at"] is None
    assert [event["timestamp"] for event in parcel["history"]] == [None, None, None]


def test_shape():
    assert ecommerce_uk_shaped(UK_CODE)
    assert not ecommerce_uk_shaped("6010000000000")  # 13 digits
    assert not ecommerce_uk_shaped("JJD0000000000000001")
    assert not ecommerce_uk_shaped("1234567890")
    assert not ecommerce_uk_shaped("")


def _resp(status: int, body: str = "", content_type: str = "text/html"):
    resp = MagicMock()
    resp.status = status
    resp.content_type = content_type
    resp.text = AsyncMock(return_value=body)
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    return resp


def _session(*responses):
    session = MagicMock()
    session.get = MagicMock(side_effect=list(responses))
    return session


async def test_fetch_keys_answers_by_code_and_sends_the_number_only():
    other = "60100000000002"
    session = _session(
        _resp(200, ecommerce_uk_page()), _resp(200, ecommerce_uk_page(headline=None))
    )
    result = await async_fetch_ecommerce_uk(session, [UK_CODE, other])
    assert set(result) == {UK_CODE}
    _, kwargs = session.get.call_args_list[0]
    assert kwargs["params"] == {"con": UK_CODE}


async def test_fetch_never_sends_a_code_of_another_shape():
    session = _session()
    assert await async_fetch_ecommerce_uk(session, ["JJD0000000000000001"]) == {}
    session.get.assert_not_called()


async def test_fetch_a_non_html_answer_is_an_error_not_a_miss():
    session = _session(_resp(200, "{}", "application/json"))
    with pytest.raises(DHLApiError, match="application/json"):
        await async_fetch_ecommerce_uk(session, [UK_CODE])


async def test_fetch_one_failing_code_keeps_the_others():
    failing = "60100000000003"
    session = _session(_resp(503), _resp(200, ecommerce_uk_page()))
    result = await async_fetch_ecommerce_uk(session, [failing, UK_CODE])
    assert set(result) == {UK_CODE}


async def test_fetch_raises_when_every_request_fails():
    session = MagicMock()
    session.get = MagicMock(side_effect=aiohttp.ClientError("boom"))
    with pytest.raises(DHLApiError, match="boom"):
        await async_fetch_ecommerce_uk(session, [UK_CODE, "60100000000002"])


async def test_fetch_does_not_swallow_a_programming_error():
    session = MagicMock()
    session.get = MagicMock(side_effect=TypeError("bug"))
    with pytest.raises(TypeError):
        await async_fetch_ecommerce_uk(session, [UK_CODE])


async def test_fetch_a_404_is_a_miss_not_an_error():
    session = _session(_resp(404), _resp(200, ecommerce_uk_page()))
    result = await async_fetch_ecommerce_uk(session, ["60100000000002", UK_CODE])
    assert set(result) == {UK_CODE}
