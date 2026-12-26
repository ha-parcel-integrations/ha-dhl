"""Sensor platform for the DHL parcel tracker integration."""

from __future__ import annotations

from datetime import datetime
import logging
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import DHLAnyCoordinator, DHLConfigEntry
from .account.coordinator import DHLCoordinator
from .account.parcels import parse_iso
from .const import DOMAIN, ParcelStatus
from .device import attribution, build_device_info

_LOGGER = logging.getLogger(__name__)

# The DataUpdateCoordinator handles fan-out to all entities; HA's per-entity
# update throttling adds nothing here.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DHLConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up DHL sensor entities from a config entry."""
    # The coordinator is already refreshed by __init__.py before platforms are
    # forwarded, so ConfigEntryNotReady is raised from the entry setup rather
    # than (too late) from this forwarded platform.
    coordinator = entry.runtime_data.coordinator

    current_barcodes: set[str] = {p.get("barcode", "") for p in coordinator.data or []}
    entry_id = entry.entry_id

    # Remove per-parcel sensors from the registry whose barcode is no longer
    # active (e.g. the code was removed, or the parcel was delivered between
    # restarts). Scoped to the sensor domain so it never touches the refresh
    # button or the diagnostic last-update sensor.
    registry = er.async_get(hass)
    non_parcel_unique_ids = {
        f"{entry_id}_incoming_parcels",
        f"{entry_id}_next_delivery",
        f"{entry_id}_delivered_parcels",
        f"{entry_id}_en_route_to_pickup_point",
        f"{entry_id}_awaiting_pickup",
        f"{entry_id}_outgoing_parcels",
        f"{entry_id}_outgoing_delivered_parcels",
        f"{entry_id}_last_update",
        f"{entry_id}_next_update",
        f"{entry_id}_letters",
    }
    for entity_entry in er.async_entries_for_config_entry(registry, entry_id):
        if (
            entity_entry.domain == "sensor"
            and entity_entry.unique_id.startswith(f"{entry_id}_")
            and entity_entry.unique_id not in non_parcel_unique_ids
        ):
            barcode = entity_entry.unique_id[len(f"{entry_id}_") :]
            if barcode not in current_barcodes:
                registry.async_remove(entity_entry.entity_id)

    entities: list[SensorEntity] = [
        DHLIncomingParcelsSensor(
            coordinator, entry, async_add_entities, current_barcodes
        ),
    ]
    entities.extend(
        DHLParcelSensor(coordinator, entry, parcel.get("barcode", ""))
        for parcel in coordinator.data or []
    )
    entities.append(DHLNextDeliverySensor(coordinator, entry))
    entities.append(DHLEnRouteToPickupPointSensor(coordinator, entry))
    entities.append(DHLAwaitingPickupSensor(coordinator, entry))
    entities.append(DHLDeliveredParcelsSensor(coordinator, entry))
    entities.append(DHLOutgoingParcelsSensor(coordinator, entry))
    entities.append(DHLOutgoingDeliveredSensor(coordinator, entry))
    entities.append(DHLLastUpdateSensor(coordinator, entry))
    entities.append(DHLNextUpdateSensor(coordinator, entry))
    letters_added = bool(getattr(coordinator, "letters_active", False))
    if letters_added:
        entities.append(DHLLettersSensor(coordinator, entry))

    async_add_entities(entities)

    if isinstance(coordinator, DHLCoordinator):
        _follow_letters(hass, entry, coordinator, async_add_entities, letters_added)


def _follow_letters(
    hass: HomeAssistant,
    entry: DHLConfigEntry,
    coordinator: DHLCoordinator,
    async_add_entities: AddEntitiesCallback,
    added: bool,
) -> None:
    """Add the letters sensor once the service shows up, remove it once it is off."""
    registry = er.async_get(hass)
    unique_id = f"{entry.entry_id}_letters"
    state = {"added": added}

    @callback
    def _sync() -> None:
        if coordinator.letters_active:
            if not state["added"]:
                state["added"] = True
                async_add_entities([DHLLettersSensor(coordinator, entry)])
        elif coordinator.letters_fetched:
            state["added"] = False
            if entity_id := registry.async_get_entity_id("sensor", DOMAIN, unique_id):
                registry.async_remove(entity_id)

    _sync()
    entry.async_on_unload(coordinator.async_add_listener(_sync))


class DHLIncomingParcelsSensor(CoordinatorEntity[DHLAnyCoordinator], SensorEntity):
    """Summary sensor: count of active (not-yet-delivered) tracked parcels.

    Spawns a per-parcel sensor for each new barcode and removes stale ones
    from the registry (via the registry, not self-removal, to avoid the ghost
    entity race).
    """

    _attr_has_entity_name = True
    _attr_translation_key = "incoming_parcels"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _unrecorded_attributes = frozenset({"parcels"})

    def __init__(
        self,
        coordinator: DHLAnyCoordinator,
        entry: ConfigEntry,
        async_add_entities: AddEntitiesCallback,
        known_barcodes: set[str] | None = None,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._entry = entry
        self._async_add_entities = async_add_entities
        self._attr_unique_id = f"{entry.entry_id}_incoming_parcels"
        self._attr_device_info = build_device_info(entry)
        self._attr_attribution = attribution(entry)
        self._known_barcodes: set[str] = known_barcodes or set()

    @property
    def native_value(self) -> int:
        """Return the native value of the sensor."""
        return len(self.coordinator.data or [])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the extra state attributes."""
        return {"parcels": self.coordinator.data or []}

    def _handle_coordinator_update(self) -> None:
        current_barcodes: set[str] = {
            p.get("barcode", "") for p in (self.coordinator.data or [])
        }

        new_barcodes = current_barcodes - self._known_barcodes
        if new_barcodes:
            self._async_add_entities(
                DHLParcelSensor(self.coordinator, self._entry, barcode)
                for barcode in new_barcodes
            )

        removed_barcodes = self._known_barcodes - current_barcodes
        if removed_barcodes:
            registry = er.async_get(self.hass)
            for barcode in removed_barcodes:
                entity_id = registry.async_get_entity_id(
                    "sensor", DOMAIN, f"{self._entry.entry_id}_{barcode}"
                )
                if entity_id:
                    registry.async_remove(entity_id)

        self._known_barcodes = current_barcodes
        super()._handle_coordinator_update()


class DHLParcelSensor(CoordinatorEntity[DHLAnyCoordinator], SensorEntity):
    """Per-parcel sensor reporting the status of one tracked DHL parcel."""

    _attr_has_entity_name = True
    _attr_translation_key = "parcel"
    _unrecorded_attributes = frozenset({"raw", "history"})

    def __init__(
        self, coordinator: DHLAnyCoordinator, entry: ConfigEntry, barcode: str
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._entry = entry
        self._barcode = barcode
        self._attr_unique_id = f"{entry.entry_id}_{barcode}"
        self._attr_translation_placeholders = {"barcode": barcode}
        self._attr_device_info = build_device_info(entry)
        self._attr_attribution = attribution(entry)

    def _get_parcel(self) -> dict[str, Any] | None:
        for parcel in self.coordinator.data or []:
            if parcel.get("barcode") == self._barcode:
                return parcel
        return None

    @property
    def native_value(self) -> str | None:
        """Return the native value of the sensor."""
        parcel = self._get_parcel()
        return parcel.get("status") if parcel else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the extra state attributes."""
        parcel = self._get_parcel()
        return dict(parcel) if parcel else {}


class DHLNextDeliverySensor(CoordinatorEntity[DHLAnyCoordinator], SensorEntity):
    """Earliest expected delivery datetime across all active parcels."""

    _attr_has_entity_name = True
    _attr_translation_key = "next_delivery"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: DHLAnyCoordinator, entry: ConfigEntry) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_next_delivery"
        self._attr_device_info = build_device_info(entry)
        self._attr_attribution = attribution(entry)

    def _delivery_moments(self) -> list[tuple[datetime, dict]]:
        result: list[tuple[datetime, dict]] = []
        now = dt_util.utcnow()
        for parcel in self.coordinator.data or []:
            moment = parse_iso(parcel.get("planned_from"))
            if moment is None:
                if parcel.get("planned_from"):
                    _LOGGER.debug(
                        "Could not parse delivery moment: %s", parcel["planned_from"]
                    )
                continue
            if (parse_iso(parcel.get("planned_to")) or moment) < now:
                continue
            result.append((moment, parcel))
        return result

    @property
    def native_value(self) -> datetime | None:
        """Return the native value of the sensor."""
        moments = self._delivery_moments()
        return min(dt for dt, _ in moments) if moments else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the extra state attributes."""
        moments = self._delivery_moments()
        if not moments:
            return {}
        _, earliest = min(moments, key=lambda x: x[0])
        return {
            "barcode": earliest.get("barcode"),
            "sender": earliest.get("sender"),
            "receiver": earliest.get("receiver"),
            "contents": earliest.get("contents"),
        }


class DHLDeliveredParcelsSensor(CoordinatorEntity[DHLAnyCoordinator], SensorEntity):
    """Recently delivered tracked DHL parcels."""

    _attr_has_entity_name = True
    _attr_translation_key = "delivered_parcels"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _unrecorded_attributes = frozenset({"parcels"})

    def __init__(self, coordinator: DHLAnyCoordinator, entry: ConfigEntry) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_delivered_parcels"
        self._attr_device_info = build_device_info(entry)
        self._attr_attribution = attribution(entry)

    @property
    def native_value(self) -> int:
        """Return the native value of the sensor."""
        return len(self.coordinator.delivered)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the extra state attributes."""
        return {"parcels": self.coordinator.delivered}


class DHLEnRouteToPickupPointSensor(CoordinatorEntity[DHLAnyCoordinator], SensorEntity):
    """Summary sensor: active pickup-point parcels not yet at the point."""

    _attr_has_entity_name = True
    _attr_translation_key = "en_route_to_pickup_point"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _unrecorded_attributes = frozenset({"parcels"})

    def __init__(self, coordinator: DHLAnyCoordinator, entry: ConfigEntry) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_en_route_to_pickup_point"
        self._attr_device_info = build_device_info(entry)
        self._attr_attribution = attribution(entry)

    def _parcels(self) -> list[dict]:
        return [
            p
            for p in (self.coordinator.data or [])
            if p.get("pickup")
            and p.get("status")
            not in (
                ParcelStatus.AT_PICKUP_POINT,
                ParcelStatus.RETURNING,
                ParcelStatus.DELIVERED,
            )
        ]

    @property
    def native_value(self) -> int:
        """Return the native value of the sensor."""
        return len(self._parcels())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the extra state attributes."""
        return {"parcels": self._parcels()}


class DHLAwaitingPickupSensor(CoordinatorEntity[DHLAnyCoordinator], SensorEntity):
    """Summary sensor: count of parcels ready to collect at a Packstation."""

    _attr_has_entity_name = True
    _attr_translation_key = "awaiting_pickup"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _unrecorded_attributes = frozenset({"parcels"})

    def __init__(self, coordinator: DHLAnyCoordinator, entry: ConfigEntry) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_awaiting_pickup"
        self._attr_device_info = build_device_info(entry)
        self._attr_attribution = attribution(entry)

    def _parcels(self) -> list[dict]:
        return [
            p
            for p in (self.coordinator.data or [])
            if p.get("status") == ParcelStatus.AT_PICKUP_POINT
        ]

    @property
    def native_value(self) -> int:
        """Return the native value of the sensor."""
        return len(self._parcels())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the extra state attributes."""
        return {"parcels": self._parcels()}


class DHLOutgoingParcelsSensor(CoordinatorEntity[DHLAnyCoordinator], SensorEntity):
    """Summary sensor: count of active outgoing DHL parcels.

    No per-parcel sensors — same single-entity-with-a-list shape as
    ``DHLDeliveredParcelsSensor``.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "outgoing_parcels"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _unrecorded_attributes = frozenset({"parcels"})

    def __init__(self, coordinator: DHLAnyCoordinator, entry: ConfigEntry) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_outgoing_parcels"
        self._attr_device_info = build_device_info(entry)
        self._attr_attribution = attribution(entry)

    @property
    def native_value(self) -> int:
        """Return the native value of the sensor."""
        return len(self.coordinator.outgoing or [])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the extra state attributes."""
        return {"parcels": self.coordinator.outgoing or []}


class DHLOutgoingDeliveredSensor(CoordinatorEntity[DHLAnyCoordinator], SensorEntity):
    """Summary sensor: count of delivered outgoing DHL parcels."""

    _attr_has_entity_name = True
    _attr_translation_key = "outgoing_delivered_parcels"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _unrecorded_attributes = frozenset({"parcels"})

    def __init__(self, coordinator: DHLAnyCoordinator, entry: ConfigEntry) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_outgoing_delivered_parcels"
        self._attr_device_info = build_device_info(entry)
        self._attr_attribution = attribution(entry)

    @property
    def native_value(self) -> int:
        """Return the native value of the sensor."""
        return len(self.coordinator.delivered_outgoing or [])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the extra state attributes."""
        return {"parcels": self.coordinator.delivered_outgoing or []}


class DHLLastUpdateSensor(CoordinatorEntity[DHLAnyCoordinator], SensorEntity):
    """Diagnostic sensor reporting when DHL was last polled successfully."""

    _attr_has_entity_name = True
    _attr_translation_key = "last_update"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: DHLAnyCoordinator, entry: ConfigEntry) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_last_update"
        self._attr_device_info = build_device_info(entry)
        self._attr_attribution = attribution(entry)

    @property
    def native_value(self) -> datetime | None:
        """Return the native value of the sensor."""
        return self.coordinator.last_success_time


class DHLNextUpdateSensor(CoordinatorEntity[DHLAnyCoordinator], SensorEntity):
    """Diagnostic estimate of the next automatic update for this account."""

    _attr_has_entity_name = True
    _attr_translation_key = "next_update"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: DHLAnyCoordinator, entry: ConfigEntry) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_next_update"
        self._attr_device_info = build_device_info(entry)
        self._attr_attribution = attribution(entry)

    @property
    def native_value(self) -> datetime | None:
        """Estimate the next update from the successful poll and effective interval."""
        interval = self.coordinator.update_interval
        last_success = self.coordinator.last_success_time
        if self._entry.pref_disable_polling or interval is None or last_success is None:
            return None
        return last_success + interval

    @property
    def extra_state_attributes(self) -> dict[str, bool]:
        """Distinguish intentional suspension from an unknown initial estimate."""
        return {
            "poll_paused": self._entry.pref_disable_polling
            or self.coordinator.update_interval is None
        }


class DHLLettersSensor(CoordinatorEntity[DHLAnyCoordinator], SensorEntity):
    """Letters Deutsche Post announced that are still on their way (Germany).

    Only added when the account has Briefankündigung switched on.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "letters"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _unrecorded_attributes = frozenset({"letters", "previous_letters"})

    def __init__(self, coordinator: DHLAnyCoordinator, entry: ConfigEntry) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_letters"
        self._attr_device_info = build_device_info(entry)
        self._attr_attribution = attribution(entry)

    @property
    def _letters(self) -> list[dict]:
        return getattr(self.coordinator, "letters", [])

    @property
    def native_value(self) -> int:
        """Return the number of letters still on their way."""
        return sum(1 for letter in self._letters if letter["current"])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Upcoming letters, and those of the past days DHL still lists."""
        return {
            "letters": [letter for letter in self._letters if letter["current"]],
            "previous_letters": [
                letter for letter in self._letters if not letter["current"]
            ],
        }
