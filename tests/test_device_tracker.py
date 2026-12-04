"""Tests for the DHL van trackers (live-tracking option)."""

from unittest.mock import MagicMock

from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.dhl.const import DOMAIN
from custom_components.dhl.device_tracker import (
    DHLDriver,
    async_setup_entry,
    driver_unique_id,
)

_POSITION = {
    "latitude": 50.5,
    "longitude": 6.25,
    "stops_away": 3,
    "stops_away_is_minimum": False,
}


def _coordinator(live) -> MagicMock:
    coordinator = MagicMock()
    coordinator.live = live
    coordinator.live_complete = True
    coordinator.last_update_success = True
    listeners = []
    coordinator.async_add_listener.side_effect = lambda listener, *_: (
        listeners.append(listener) or (lambda: None)
    )
    coordinator.listeners = listeners
    return coordinator


def _entry(hass, coordinator) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="Germany (abc123)", data={})
    entry.add_to_hass(hass)
    entry.runtime_data = MagicMock(coordinator=coordinator)
    return entry


def test_tracker_reads_the_van():
    tracker = DHLDriver(_coordinator({"P1": _POSITION}), MagicMock(entry_id="e1"), "P1")
    assert (tracker.latitude, tracker.longitude) == (50.5, 6.25)
    assert tracker.available
    assert tracker.unique_id == "e1_driver_P1"
    assert tracker.extra_state_attributes == {
        "barcode": "P1",
        "stops_remaining": 3,
        "stops_remaining_is_minimum": False,
        "next_stop": False,
    }


def test_tracker_next_stop_and_minimum():
    coordinator = _coordinator({"P1": {**_POSITION, "stops_away": 1}})
    tracker = DHLDriver(coordinator, MagicMock(entry_id="e1"), "P1")
    assert tracker.extra_state_attributes["next_stop"] is True

    coordinator.live = {
        "P1": {**_POSITION, "stops_away": 20, "stops_away_is_minimum": True}
    }
    tracker._read()
    assert tracker.extra_state_attributes["next_stop"] is False
    assert tracker.extra_state_attributes["stops_remaining_is_minimum"] is True


def test_tracker_without_a_position_is_unavailable():
    coordinator = _coordinator({})
    tracker = DHLDriver(coordinator, MagicMock(entry_id="e1"), "P1")
    assert not tracker.available
    assert tracker.latitude is None
    assert tracker.extra_state_attributes["stops_remaining"] is None


def test_tracker_follows_coordinator_updates():
    coordinator = _coordinator({})
    tracker = DHLDriver(coordinator, MagicMock(entry_id="e1"), "P1")
    tracker.async_write_ha_state = MagicMock()
    coordinator.live = {"P1": _POSITION}
    tracker._handle_coordinator_update()
    assert tracker.latitude == 50.5
    tracker.async_write_ha_state.assert_called_once()


async def test_setup_adds_and_removes_trackers(hass):
    coordinator = _coordinator({"P1": _POSITION})
    entry = _entry(hass, coordinator)
    added: list[DHLDriver] = []

    await async_setup_entry(hass, entry, lambda entities: added.extend(entities))

    assert [tracker._barcode for tracker in added] == ["P1"]

    # A tracker left from a parcel that is no longer shown live is removed.
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "device_tracker",
        DOMAIN,
        driver_unique_id(entry.entry_id, "OLD"),
        config_entry=entry,
    )
    coordinator.live = {"P1": _POSITION, "P2": _POSITION}
    coordinator.listeners[0]()

    assert [tracker._barcode for tracker in added] == ["P1", "P2"]
    assert not registry.async_get_entity_id(
        "device_tracker", DOMAIN, driver_unique_id(entry.entry_id, "OLD")
    )


async def test_incomplete_poll_removes_no_tracker(hass):
    """A parcel missing from a poll that could not list everything keeps its tracker."""
    coordinator = _coordinator({"P1": _POSITION, "P2": _POSITION})
    entry = _entry(hass, coordinator)
    added: list[DHLDriver] = []
    await async_setup_entry(hass, entry, lambda entities: added.extend(entities))
    registry = er.async_get(hass)
    for tracker in added:
        registry.async_get_or_create(
            "device_tracker", DOMAIN, tracker.unique_id, config_entry=entry
        )

    coordinator.live = {"P1": _POSITION}
    coordinator.live_complete = False
    coordinator.listeners[0]()

    assert registry.async_get_entity_id(
        "device_tracker", DOMAIN, driver_unique_id(entry.entry_id, "P2")
    )

    coordinator.live_complete = True
    coordinator.listeners[0]()

    assert not registry.async_get_entity_id(
        "device_tracker", DOMAIN, driver_unique_id(entry.entry_id, "P2")
    )
    assert registry.async_get_entity_id(
        "device_tracker", DOMAIN, driver_unique_id(entry.entry_id, "P1")
    )
