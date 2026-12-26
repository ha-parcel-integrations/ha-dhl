"""Image platform for DHL: envelope photos of letters Deutsche Post announced.

One image per letter still on its way (``current``), on Germany's account
source only. A letter leaves with its image once it moves to the past days.
"""

from __future__ import annotations

from datetime import datetime, time
import itertools
import logging
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from homeassistant.components.image import ImageEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import DHLConfigEntry
from .account.coordinator import DHLCoordinator
from .account.countries.de.letters import (
    DHLLetterImageGoneError,
    image_content_type,
    warn_image_problem_once,
)
from .const import DHLApiError
from .device import attribution, build_device_info

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

_BERLIN = ZoneInfo("Europe/Berlin")


def letter_unique_id(entry_id: str, letter_id: str) -> str:
    """Return the unique id of a letter's image entity."""
    return f"{entry_id}_letter_{letter_id}"


def _current_ids(coordinator: DHLCoordinator) -> list[str]:
    return [
        letter["id"]
        for letter in coordinator.letters
        if letter["current"] and coordinator.letter_has_photo(letter["id"])
    ]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DHLConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add an image per announced letter, and keep the set in sync."""
    coordinator: DHLCoordinator = entry.runtime_data.coordinator  # type: ignore[assignment]  # only the DE account loads this platform
    registry = er.async_get(hass)
    known: set[str] = set()
    numbers = itertools.count(1)

    @callback
    def _sync() -> None:
        current = _current_ids(coordinator)
        new = [letter_id for letter_id in current if letter_id not in known]
        if new:
            known.update(new)
            async_add_entities(
                DHLLetterImage(hass, coordinator, entry, letter_id, next(numbers))
                for letter_id in new
            )
        if not coordinator.letters_fetched:
            # Never prune against a list that was not fetched.
            return
        keep = {letter_unique_id(entry.entry_id, letter_id) for letter_id in current}
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
            if entity.domain == "image" and entity.unique_id not in keep:
                # Removed via the registry, not self-removal, to avoid ghost entities.
                registry.async_remove(entity.entity_id)
        known.intersection_update(current)

    _sync()
    entry.async_on_unload(coordinator.async_add_listener(_sync))


class DHLLetterImage(CoordinatorEntity[DHLCoordinator], ImageEntity):
    """The envelope photo of one announced letter."""

    _attr_has_entity_name = True
    _attr_translation_key = "letter"
    _attr_content_type = "image/jpeg"

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: DHLCoordinator,
        entry: DHLConfigEntry,
        letter_id: str,
        number: int,
    ) -> None:
        """Initialise the image of one letter."""
        CoordinatorEntity.__init__(self, coordinator)
        ImageEntity.__init__(self, hass)
        self._letter_id = letter_id
        self._attr_unique_id = letter_unique_id(entry.entry_id, letter_id)
        self._attr_device_info = build_device_info(entry)
        self._attr_attribution = attribution(entry)
        letter = self._letter() or {}
        self._attr_translation_placeholders = {
            "date": letter.get("date") or "",
            "number": str(number),
        }
        self._attr_image_last_updated = _announced(letter) or dt_util.utcnow()
        self._cached: bytes | None = None
        self._gone = False

    def _letter(self) -> dict | None:
        for letter in self.coordinator.letters:
            if letter["id"] == self._letter_id:
                return letter
        return None

    @property
    def available(self) -> bool:
        """Available while DHL still lists the letter and serves its photo."""
        return super().available and self._letter() is not None and not self._gone

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The same fields the letters sensor and event carry."""
        return dict(self._letter() or {})

    async def async_image(self) -> bytes | None:
        """Return the decrypted photo, fetched once per letter."""
        if self._cached is not None:
            return self._cached
        if self._gone:
            return None
        try:
            data = await self.coordinator.async_get_letter_photo(self._letter_id)
        except DHLLetterImageGoneError:
            _LOGGER.debug("DHL no longer has the photo of letter %s", self._letter_id)
            self._gone = True
            self.async_write_ha_state()
            return None
        except (DHLApiError, aiohttp.ClientError, TimeoutError) as err:
            warn_image_problem_once(type(err).__name__, _describe(err))
            return None
        if data is None:
            return None
        content_type = image_content_type(data)
        if content_type is None:
            warn_image_problem_once("not an image", f"first bytes={data[:8]!r}")
            return None
        self._attr_content_type = content_type
        self._cached = data
        return data


def _describe(err: Exception) -> str:
    """What went wrong, without the request URL: its id is the photo's key."""
    if isinstance(err, DHLApiError):
        return str(err)
    if isinstance(err, aiohttp.ClientResponseError):
        return f"HTTP {err.status}"
    return type(err).__name__


def _announced(letter: dict) -> datetime | None:
    day = letter.get("date")
    parsed = dt_util.parse_date(day) if isinstance(day, str) else None
    if parsed is None:
        return None
    return datetime.combine(parsed, time.min, tzinfo=_BERLIN)
