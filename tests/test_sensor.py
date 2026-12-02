"""Tests for DHL sensor property logic."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

from custom_components.dhl.const import ParcelStatus
from custom_components.dhl.sensor import (
    DHLAwaitingPickupSensor,
    DHLDeliveredParcelsSensor,
    DHLEnRouteToPickupPointSensor,
    DHLIncomingParcelsSensor,
    DHLLastUpdateSensor,
    DHLNextDeliverySensor,
    DHLNextUpdateSensor,
    DHLOutgoingDeliveredSensor,
    DHLOutgoingParcelsSensor,
    DHLParcelSensor,
)


def _entry(entry_id: str = "e1") -> MagicMock:
    entry = MagicMock()
    entry.entry_id = entry_id
    return entry


def _coordinator(
    data: list[dict],
    delivered: list[dict] | None = None,
    outgoing: list[dict] | None = None,
    delivered_outgoing: list[dict] | None = None,
) -> MagicMock:
    coordinator = MagicMock()
    coordinator.data = data
    coordinator.delivered = delivered if delivered is not None else []
    coordinator.outgoing = outgoing if outgoing is not None else []
    coordinator.delivered_outgoing = (
        delivered_outgoing if delivered_outgoing is not None else []
    )
    return coordinator


def _parcel(
    barcode: str,
    status: ParcelStatus = ParcelStatus.IN_TRANSIT,
    pickup: bool = False,
    planned_from: str | None = None,
) -> dict:
    return {
        "carrier": "DHL",
        "barcode": barcode,
        "sender": "Sender",
        "receiver": None,
        "status": status,
        "pickup": pickup,
        "planned_from": planned_from,
    }


def test_incoming_counts_and_lists():
    coordinator = _coordinator([_parcel("A"), _parcel("B")])
    sensor = DHLIncomingParcelsSensor(coordinator, _entry(), lambda _: None, set())
    assert sensor.native_value == 2
    assert len(sensor.extra_state_attributes["parcels"]) == 2


def test_parcel_sensor_status_and_attributes():
    parcel = _parcel("A", status=ParcelStatus.OUT_FOR_DELIVERY)
    sensor = DHLParcelSensor(_coordinator([parcel]), _entry(), "A")
    assert sensor.native_value == ParcelStatus.OUT_FOR_DELIVERY
    assert sensor.extra_state_attributes["barcode"] == "A"


def test_parcel_sensor_missing_barcode():
    sensor = DHLParcelSensor(_coordinator([_parcel("A")]), _entry(), "OTHER")
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {}


def test_next_delivery_picks_earliest():
    coordinator = _coordinator(
        [
            _parcel("A", planned_from="2099-05-02T10:00:00Z"),
            _parcel("B", planned_from="2099-05-01T10:00:00Z"),
        ]
    )
    sensor = DHLNextDeliverySensor(coordinator, _entry())
    assert sensor.native_value == datetime(2099, 5, 1, 10, 0, tzinfo=UTC)
    assert sensor.extra_state_attributes["barcode"] == "B"


def test_next_delivery_carries_the_contents():
    parcel = _parcel("A", planned_from="2099-05-01T10:00:00Z")
    parcel["contents"] = "Running shoes"
    sensor = DHLNextDeliverySensor(_coordinator([parcel]), _entry())
    assert sensor.extra_state_attributes["contents"] == "Running shoes"


def test_next_delivery_none_without_moments():
    sensor = DHLNextDeliverySensor(_coordinator([_parcel("A")]), _entry())
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {}


def test_next_delivery_skips_unparseable_moment():
    coordinator = _coordinator(
        [
            _parcel("A", planned_from="not-a-date"),
            _parcel("B", planned_from="2099-05-01T10:00:00Z"),
        ]
    )
    sensor = DHLNextDeliverySensor(coordinator, _entry())
    assert sensor.extra_state_attributes["barcode"] == "B"


def test_delivered_sensor():
    coordinator = _coordinator(
        [], delivered=[_parcel("D", status=ParcelStatus.DELIVERED)]
    )
    sensor = DHLDeliveredParcelsSensor(coordinator, _entry())
    assert sensor.native_value == 1
    assert sensor.extra_state_attributes["parcels"][0]["barcode"] == "D"


def test_awaiting_pickup_sensor_counts_only_parcels_at_a_pickup_point():
    waiting = _parcel("P", status=ParcelStatus.AT_PICKUP_POINT, pickup=True)
    coordinator = _coordinator(
        [waiting, _parcel("A", status=ParcelStatus.OUT_FOR_DELIVERY)]
    )
    sensor = DHLAwaitingPickupSensor(coordinator, _entry())
    assert sensor.native_value == 1
    assert sensor.extra_state_attributes["parcels"][0]["barcode"] == "P"


def test_outgoing_parcels_sensor():
    coordinator = _coordinator([], outgoing=[_parcel("O", status=ParcelStatus.UNKNOWN)])
    sensor = DHLOutgoingParcelsSensor(coordinator, _entry())
    assert sensor.native_value == 1
    assert sensor.extra_state_attributes["parcels"][0]["barcode"] == "O"


def test_outgoing_delivered_sensor():
    coordinator = _coordinator(
        [], delivered_outgoing=[_parcel("O", status=ParcelStatus.UNKNOWN)]
    )
    sensor = DHLOutgoingDeliveredSensor(coordinator, _entry())
    assert sensor.native_value == 1
    assert sensor.extra_state_attributes["parcels"][0]["barcode"] == "O"


def test_last_update_sensor():
    coordinator = _coordinator([])
    moment = datetime(2026, 6, 30, 12, 0, tzinfo=UTC)
    coordinator.last_success_time = moment
    sensor = DHLLastUpdateSensor(coordinator, _entry())
    assert sensor.native_value == moment


def test_awaiting_pickup_counts_rerouted_parcel_without_pickup_flag():
    rerouted = _parcel("REROUTED", status=ParcelStatus.AT_PICKUP_POINT)
    sensor = DHLAwaitingPickupSensor(
        _coordinator([rerouted, _parcel("HOME")]), _entry()
    )
    assert sensor.native_value == 1
    assert sensor.extra_state_attributes["parcels"] == [rerouted]


def _in(**delta) -> str:
    return (datetime.now(UTC) + timedelta(**delta)).isoformat()


def test_next_delivery_skips_a_window_that_has_ended():
    stale = _parcel("A", planned_from=_in(days=-3))
    stale["planned_to"] = _in(days=-2)
    moment_only = _parcel("B", planned_from=_in(hours=-2))
    sensor = DHLNextDeliverySensor(
        _coordinator([stale, moment_only, _parcel("C", planned_from=_in(days=2))]),
        _entry(),
    )
    assert sensor.extra_state_attributes["barcode"] == "C"


def test_next_delivery_keeps_a_window_that_is_still_running():
    running = _parcel("A", planned_from=_in(hours=-1))
    running["planned_to"] = _in(hours=2)
    sensor = DHLNextDeliverySensor(_coordinator([running]), _entry())
    assert sensor.extra_state_attributes["barcode"] == "A"


def test_en_route_counts_only_active_pickup_parcels_not_yet_at_the_point():
    coordinator = _coordinator(
        [
            _parcel("T", status=ParcelStatus.IN_TRANSIT, pickup=True),
            _parcel("O", status=ParcelStatus.OUT_FOR_DELIVERY, pickup=True),
            _parcel("W", status=ParcelStatus.AT_PICKUP_POINT, pickup=True),
            _parcel("R", status=ParcelStatus.RETURNING, pickup=True),
            _parcel("D", status=ParcelStatus.DELIVERED, pickup=True),
            _parcel("H", status=ParcelStatus.IN_TRANSIT),
        ]
    )
    sensor = DHLEnRouteToPickupPointSensor(coordinator, _entry())
    assert [p["barcode"] for p in sensor._parcels()] == ["T", "O"]
    assert sensor.native_value == 2
    assert sensor.extra_state_attributes["parcels"] == sensor._parcels()


def test_next_update_sensor_estimates_schedule_and_distinguishes_pause():
    """Publish an account-specific estimate without hiding an unsuccessful poll."""
    coordinator = _coordinator([])
    entry = _entry()
    entry.pref_disable_polling = False
    coordinator.last_update_success = True
    moment = datetime(2026, 6, 30, 0, 0, tzinfo=UTC)
    coordinator.last_success_time = moment
    coordinator.update_interval = timedelta(minutes=31)
    sensor = DHLNextUpdateSensor(coordinator, entry)
    assert sensor.unique_id == f"{entry.entry_id}_next_update"
    assert sensor.translation_key == "next_update"
    assert sensor.native_value == moment + timedelta(minutes=31)
    assert sensor.extra_state_attributes == {"poll_paused": False}
    coordinator.update_interval = timedelta(hours=6)
    assert sensor.native_value == moment + timedelta(hours=6)
    assert sensor.extra_state_attributes == {"poll_paused": False}
    entry.pref_disable_polling = True
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {"poll_paused": True}
    entry.pref_disable_polling = False
    coordinator.update_interval = None
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {"poll_paused": True}
    coordinator.update_interval = timedelta(minutes=31)
    coordinator.last_success_time = None
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {"poll_paused": False}
    coordinator.last_success_time = moment
    coordinator.last_update_success = False
    assert not sensor.available
