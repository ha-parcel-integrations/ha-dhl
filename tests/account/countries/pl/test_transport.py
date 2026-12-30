"""Regression tests for DHL Parcel Polska's local mapping and inbox transport."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.dhl.account.countries.pl import (
    async_get_incoming,
    normalize_parcel_pl,
)
from custom_components.dhl.account.countries.pl.session import DHLPlSession
from custom_components.dhl.const import DHLApiError, DHLAuthError, ParcelStatus


def test_raw_code_is_the_primary_status_source():
    """`status` (the TT_*/SP_* code) wins even when a coarse-ladder value for
    a *different* state is also present — tracking.md's status-vocabulary
    section says the ladder is only a fallback for an unrecognised code."""
    parcel = normalize_parcel_pl(
        {
            "shipmentNumber": "30413196282",
            "status": "TT_LK",
            "menuTimelineLabel": {"status": "Route", "dateUtc": "2026-09-04T10:00:00Z"},
        }
    )
    assert parcel["status"] is ParcelStatus.AT_PICKUP_POINT
    assert parcel["delivered"] is False


def test_coarse_ladder_is_the_fallback_for_an_unrecognised_raw_code():
    parcel = normalize_parcel_pl(
        {
            "shipmentNumber": "30413196282",
            "status": "TT_NEW_CODE_NOT_YET_MAPPED",
            "menuTimelineLabel": {
                "status": "Delivery",
                "dateUtc": "2026-09-04T10:00:00Z",
            },
        }
    )
    assert parcel["status"] is ParcelStatus.OUT_FOR_DELIVERY
    assert parcel["delivered"] is False


@pytest.mark.parametrize(
    ("timeline", "expected"),
    [
        ("DeliveredToLocker", ParcelStatus.AT_PICKUP_POINT),
        ("RetrievedFromPoint", ParcelStatus.DELIVERED),
        ("Refusal", ParcelStatus.RETURNING),
        ("WaitingForShipperDecision", ParcelStatus.PROBLEM),
    ],
)
def test_timeline_name_is_also_accepted_as_the_fallback(timeline, expected):
    parcel = normalize_parcel_pl(
        {
            "shipmentNumber": "30413196282",
            "status": "TT_NEW_CODE_NOT_YET_MAPPED",
            "menuTimelineLabel": {"status": timeline},
        }
    )
    assert parcel["status"] is expected


def test_unrecognised_raw_code_and_ladder_value_fall_back_to_unknown():
    parcel = normalize_parcel_pl(
        {
            "shipmentNumber": "30413196282",
            "status": "TT_NEW_CODE_NOT_YET_MAPPED",
            "menuTimelineLabel": {"status": "SomeFutureLadderValue"},
        }
    )
    assert parcel["status"] is ParcelStatus.UNKNOWN


def test_raw_status_is_a_safe_fallback_with_no_timeline_at_all():
    parcel = normalize_parcel_pl({"shipmentNumber": "30413196282", "status": "TT_DOR"})
    assert parcel["status"] is ParcelStatus.DELIVERED
    assert parcel["delivered"] is True


def test_locker_wait_is_ready_for_pickup_not_delivered():
    parcel = normalize_parcel_pl(
        {
            "shipmentNumber": "30413196282",
            "status": "TT_LK",
            "sender": "Sender",
            "packageType": "Locker",
            "menuTimelineLabel": {"status": "Route", "dateUtc": "2026-09-04T10:00:00Z"},
        }
    )
    assert parcel["status"] is ParcelStatus.AT_PICKUP_POINT
    assert parcel["delivered"] is False
    assert parcel["delivered_at"] is None


@pytest.mark.parametrize(
    ("timeline", "expected"),
    [
        ("DeliveredToLocker", ParcelStatus.AT_PICKUP_POINT),
        ("PostedAtPoint", ParcelStatus.IN_TRANSIT),
        ("DeliveryToLocker", ParcelStatus.IN_TRANSIT),
        (None, ParcelStatus.IN_TRANSIT),
    ],
)
def test_sp_dsp_is_a_pickup_only_once_the_timeline_says_it_arrived(
    timeline, expected, caplog
):
    """Shaped like a real parcel that waited in a locker with ``SP_DSP``."""
    parcel = normalize_parcel_pl(
        {
            "shipmentNumber": "30413196282",
            "status": "SP_DSP",
            "sender": "Sender",
            "packageType": "Locker",
            "parcelExpirationDate": "2026-09-06T21:59:00Z",
            "menuTimelineLabel": {
                "status": timeline,
                "label": "ShouldBeReceivedBy",
                "dateUtc": "2026-09-06T21:59:00Z",
            },
        }
    )
    assert parcel["status"] is expected
    assert parcel["raw_status"] == "SP_DSP"
    assert parcel["pickup"] is True
    assert parcel["delivered"] is False
    assert parcel["delivered_at"] is None
    assert not caplog.records


def test_sp_dsp_at_a_point_is_a_pickup_and_warns_once(caplog):
    """Inferred from the locker case, so it asks for a report."""
    item = {
        "shipmentNumber": "30413196282",
        "status": "SP_DSP",
        "menuTimelineLabel": {"status": "DeliveredToPoint"},
    }
    assert normalize_parcel_pl(item)["status"] is ParcelStatus.AT_PICKUP_POINT
    normalize_parcel_pl(item)
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "status=SP_DSP timeline=DeliveredToPoint" in warnings[0].getMessage()
    assert "unrecognised_status.yml" in warnings[0].getMessage()


def _pl_session(
    *, incoming, observed=None, incoming_status=200, observed_status=200, more_pages=()
):
    session = MagicMock()

    def _ctx(status, body):
        response = AsyncMock()
        response.status = status
        response.json = AsyncMock(return_value=body)
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=response)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx

    session.post = MagicMock(
        side_effect=[
            _ctx(incoming_status, incoming),
            *(_ctx(200, page) for page in more_pages),
            _ctx(observed_status, observed if observed is not None else []),
        ]
    )
    pl_session = MagicMock(spec=DHLPlSession)
    pl_session.async_refresh = AsyncMock(return_value="a.b.c")
    return session, pl_session


async def test_async_get_incoming_merges_own_and_observed_deduplicating_by_number():
    session, pl_session = _pl_session(
        incoming={"shipments": [{"shipmentNumber": "1", "status": "TT_DOR"}]},
        observed=[
            {"shipmentNumber": "1", "status": "TT_LK"},
            {"shipmentNumber": "2", "status": "TT_LK"},
        ],
    )

    elements = await async_get_incoming(session, pl_session, "device-1")

    by_number = {e["shipmentNumber"]: e for e in elements}
    assert set(by_number) == {"1", "2"}
    # the own-inbox version of a duplicate number wins over the observed one
    assert by_number["1"]["status"] == "TT_DOR"


async def test_async_get_incoming_follows_has_next_page():
    session, pl_session = _pl_session(
        incoming={"shipments": [{"shipmentNumber": "1"}], "hasNextPage": True},
        more_pages=[
            {"shipments": [{"shipmentNumber": "2"}], "hasNextPage": True},
            {"shipments": [{"shipmentNumber": "3"}], "hasNextPage": False},
        ],
    )

    elements = await async_get_incoming(session, pl_session, "device-1")

    assert {e["shipmentNumber"] for e in elements} == {"1", "2", "3"}
    urls = [call.args[0] for call in session.post.call_args_list]
    assert urls[2].endswith("/list/incoming/active/3")
    assert session.post.call_args_list[2].kwargs["json"]["page"] == 3


async def test_async_get_incoming_stops_on_an_empty_page():
    session, pl_session = _pl_session(
        incoming={"shipments": [{"shipmentNumber": "1"}], "hasNextPage": True},
        more_pages=[{"shipments": [], "hasNextPage": True}],
    )

    elements = await async_get_incoming(session, pl_session, "device-1")

    assert [e["shipmentNumber"] for e in elements] == ["1"]
    assert session.post.call_count == 3


async def test_async_get_incoming_raises_dhl_auth_error_on_expired_list_session():
    session, pl_session = _pl_session(incoming={}, incoming_status=401)

    with pytest.raises(DHLAuthError):
        await async_get_incoming(session, pl_session, "device-1")


async def test_async_get_incoming_raises_dhl_auth_error_on_expired_observed_session():
    session, pl_session = _pl_session(
        incoming={"shipments": []},
        observed=[],
        observed_status=403,
    )

    with pytest.raises(DHLAuthError):
        await async_get_incoming(session, pl_session, "device-1")


async def test_async_get_incoming_raises_dhl_api_error_on_other_list_failure():
    session, pl_session = _pl_session(incoming={}, incoming_status=500)

    with pytest.raises(DHLApiError):
        await async_get_incoming(session, pl_session, "device-1")


def test_raw_carries_the_list_item_without_the_locker_pin():
    item = {
        "shipmentNumber": "30413196282",
        "status": "TT_LK",
        "sender": "Sender",
        "packageType": "Locker",
        "shipmentPin": "123456",
        "menuTimelineLabel": {
            "status": "DeliveredToLocker",
            "dateUtc": "2026-09-04T10:00:00Z",
        },
    }
    assert normalize_parcel_pl(item)["raw"] == {
        key: value for key, value in item.items() if key != "shipmentPin"
    }
    assert item["shipmentPin"] == "123456"


def test_unrecognised_raw_code_warns_once(caplog):
    item = {
        "shipmentNumber": "30413196282",
        "status": "TT_NEW_CODE_NOT_YET_MAPPED",
        "menuTimelineLabel": {"status": "Delivery"},
    }
    normalize_parcel_pl(item)
    normalize_parcel_pl(item)
    warnings = [
        r for r in caplog.records if "TT_NEW_CODE_NOT_YET_MAPPED" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "out_for_delivery" in warnings[0].getMessage()


def test_recognised_raw_code_does_not_warn(caplog):
    normalize_parcel_pl({"shipmentNumber": "30413196282", "status": "TT_DOR"})
    assert not caplog.records
