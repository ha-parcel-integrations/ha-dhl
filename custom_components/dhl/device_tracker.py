"""Device trackers for DHL: where the van bringing a parcel is, from DHL's live tracking.

One tracker per parcel that DHL shows live (``coordinator.live``). Only
Germany's account source loads this platform, and only with the opt-in
live-tracking option on does ``coordinator.live`` hold anything.
"""

from __future__ import annotations

from homeassistant.components.device_tracker import TrackerEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import DHLConfigEntry
from .account.coordinator import DHLCoordinator
from .device import attribution, build_device_info

PARALLEL_UPDATES = 0


def driver_unique_id(entry_id: str, barcode: str) -> str:
    """Return the unique id of the tracker for the van bringing a parcel."""
    return f"{entry_id}_driver_{barcode}"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DHLConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add a tracker per parcel DHL shows live, and keep the set in sync."""
    coordinator: DHLCoordinator = entry.runtime_data.coordinator  # type: ignore[assignment]  # only the DE account loads this platform
    registry = er.async_get(hass)
    known: set[str] = set()

    @callback
    def _sync() -> None:
        current = set(coordinator.live)
        if new := current - known:
            known.update(new)
            async_add_entities(
                DHLDriver(coordinator, entry, barcode) for barcode in sorted(new)
            )
        if not coordinator.live_complete:
            # A parcel missing from an incomplete poll may still be on the van.
            return
        keep = {driver_unique_id(entry.entry_id, barcode) for barcode in current}
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
            if entity.domain == "device_tracker" and entity.unique_id not in keep:
                # Removed via the registry, not self-removal, to avoid ghost entities.
                registry.async_remove(entity.entity_id)
        known.intersection_update(current)

    _sync()
    entry.async_on_unload(coordinator.async_add_listener(_sync))


class DHLDriver(CoordinatorEntity[DHLCoordinator], TrackerEntity):
    """Where the DHL van bringing one parcel is."""

    _attr_has_entity_name = True
    _attr_translation_key = "driver"

    def __init__(
        self, coordinator: DHLCoordinator, entry: DHLConfigEntry, barcode: str
    ) -> None:
        """Initialise the tracker."""
        super().__init__(coordinator)
        self._barcode = barcode
        self._attr_unique_id = driver_unique_id(entry.entry_id, barcode)
        self._attr_translation_placeholders = {"barcode": barcode}
        self._attr_attribution = attribution(entry)
        self._attr_device_info = build_device_info(entry)  # type: ignore[assignment]  # TrackerEntity types it None, but a device is allowed
        self._read()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._read()
        super()._handle_coordinator_update()

    def _read(self) -> None:
        position = self.coordinator.live.get(self._barcode)
        self._attr_available = position is not None
        self._attr_latitude = position["latitude"] if position else None
        self._attr_longitude = position["longitude"] if position else None
        self._attr_location_accuracy = 0
        self._attr_extra_state_attributes = {
            "barcode": self._barcode,
            "stops_remaining": position["stops_away"] if position else None,
            "stops_remaining_is_minimum": bool(
                position and position["stops_away_is_minimum"]
            ),
            "next_stop": bool(
                position
                and position["stops_away"] == 1
                and not position["stops_away_is_minimum"]
            ),
        }

    @property
    def available(self) -> bool:
        """Available while the poll works and DHL shows the van."""
        return super().available and self._attr_available
