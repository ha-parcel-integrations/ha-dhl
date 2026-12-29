"""Tests for the letter announcements on the coordinator, sensor and image platform."""

from unittest.mock import AsyncMock, MagicMock

import aiohttp
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.dhl.account.coordinator import DHLCoordinator
from custom_components.dhl.account.countries.de.letters import (
    DHLLetterImageGoneError,
    public_letter_id,
)
from custom_components.dhl.const import (
    CONF_COUNTRY,
    CONF_REFRESH_TOKEN,
    DOMAIN,
    DHLApiError,
)
from custom_components.dhl.diagnostics import _letters_info
from custom_components.dhl.image import (
    DHLLetterImage,
    _describe,
    async_setup_entry,
    letter_unique_id,
)
from custom_components.dhl.sensor import (
    DHLLettersSensor,
    async_setup_entry as setup_sensors,
)
from tests.account.countries.test_de_letters import JPEG, _advice, payload

A = public_letter_id("A")
B = public_letter_id("B")


def _entry(hass, country: str = "DE") -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Germany (abc123)",
        data={CONF_REFRESH_TOKEN: "refresh", CONF_COUNTRY: country},
        options={},
    )
    entry.add_to_hass(hass)
    return entry


def _coordinator(hass, entry, letters_payload) -> tuple[DHLCoordinator, AsyncMock]:
    client = AsyncMock()
    client.async_get_incoming.return_value = ([], False)
    client.last_incoming_complete = True
    client.pl_session = None
    if isinstance(letters_payload, BaseException):
        client.async_get_letters.side_effect = letters_payload
    else:
        client.async_get_letters.return_value = letters_payload
    de_session = MagicMock()
    de_session.pop_refresh_token_changed.return_value = False
    return DHLCoordinator(hass, client, entry, de_session=de_session), client


async def test_poll_publishes_letters_and_fires_only_for_new_ones(hass):
    entry = _entry(hass)
    coordinator, client = _coordinator(hass, entry, payload(current=[_advice("A")]))
    events = []
    hass.bus.async_listen(f"{DOMAIN}_letter_announced", events.append)

    await coordinator._async_update_data()
    await hass.async_block_till_done()
    assert coordinator.letters_active
    assert [letter["id"] for letter in coordinator.letters] == [
        A,
        public_letter_id("UUID1"),
    ]
    assert events == []  # the first fetch is silent

    client.async_get_letters.return_value = payload(
        current=[_advice("A"), _advice("B")]
    )
    coordinator._letters_attempted_at = None
    await coordinator._async_update_data()
    await hass.async_block_till_done()
    assert [event.data["id"] for event in events] == [B]
    assert "image_url" not in events[0].data
    assert events[0].data["current"] is True


async def test_a_current_letter_keeps_its_first_day(hass, freezer):
    entry = _entry(hass)
    coordinator, _ = _coordinator(hass, entry, payload(current=[_advice("A")]))
    freezer.move_to("2026-12-26 10:00:00+01:00")
    await coordinator._async_update_data()
    freezer.move_to("2026-12-27 10:00:00+01:00")
    await coordinator._async_update_data()
    assert coordinator.letters[0]["date"] == "2026-12-26"


async def test_an_inactive_account_has_no_letters(hass):
    entry = _entry(hass)
    coordinator, _ = _coordinator(hass, entry, payload(state="NOT_BOOKED"))
    await coordinator._async_update_data()
    assert not coordinator.letters_active
    assert coordinator.letters == []
    assert coordinator.letters_contract_state == "NOT_BOOKED"


async def test_a_letters_failure_keeps_the_poll_and_the_last_list(hass):
    entry = _entry(hass)
    coordinator, client = _coordinator(hass, entry, payload())
    await coordinator._async_update_data()
    before = list(coordinator.letters)

    for error in (DHLApiError("x"), aiohttp.ClientError(), RuntimeError("x")):
        client.async_get_letters.side_effect = error
        coordinator._letters_attempted_at = None
        assert await coordinator._async_update_data() == []
        assert coordinator.letters == before


async def test_a_subscriber_is_warned_once_about_failures(hass, caplog):
    entry = _entry(hass)
    coordinator, client = _coordinator(hass, entry, payload())
    await coordinator._async_update_data()
    client.async_get_letters.side_effect = DHLApiError("letters HTTP 500")
    for _ in range(2):
        coordinator._letters_attempted_at = None
        await coordinator._async_update_data()
    assert caplog.text.count("Could not refresh DHL Germany's letter") == 1
    assert "letters HTTP 500" in caplog.text


async def test_a_non_subscriber_is_not_warned(hass, caplog):
    entry = _entry(hass)
    coordinator, _ = _coordinator(hass, entry, DHLApiError("letters HTTP 404"))
    await coordinator._async_update_data()
    assert "Could not refresh" not in caplog.text


async def test_letters_are_asked_at_most_every_half_hour(hass, freezer):
    entry = _entry(hass)
    coordinator, client = _coordinator(hass, entry, payload())
    freezer.move_to("2026-12-26 10:00:00+01:00")
    await coordinator._async_update_data()
    freezer.move_to("2026-12-26 10:29:00+01:00")
    await coordinator._async_update_data()
    assert client.async_get_letters.await_count == 1
    freezer.move_to("2026-12-26 10:31:00+01:00")
    await coordinator._async_update_data()
    assert client.async_get_letters.await_count == 2


async def test_poland_never_asks_for_letters(hass):
    entry = _entry(hass, country="PL")
    coordinator, client = _coordinator(hass, entry, payload())
    await coordinator._async_update_data()
    client.async_get_letters.assert_not_called()
    assert not coordinator.letters_fetched


async def test_a_non_dict_answer_changes_nothing(hass):
    entry = _entry(hass)
    coordinator, _ = _coordinator(hass, entry, None)
    await coordinator._async_update_data()
    assert not coordinator.letters_fetched


async def test_coordinator_photo(hass):
    entry = _entry(hass)
    coordinator, client = _coordinator(hass, entry, payload(current=[_advice("A")]))
    await coordinator._async_update_data()
    client.async_get_letter_photo.return_value = JPEG

    assert coordinator.letter_has_photo(A)
    assert await coordinator.async_get_letter_photo(A) == JPEG
    assert await coordinator.async_get_letter_photo("unknown") is None
    url, grant = client.async_get_letter_photo.call_args.args
    assert url.endswith("/A?version=1")
    assert grant.token == "grant"


async def test_a_photo_that_rotates_the_refresh_token_persists_it(hass):
    entry = _entry(hass)
    coordinator, client = _coordinator(hass, entry, payload(current=[_advice("A")]))
    await coordinator._async_update_data()
    coordinator._de_session.pop_refresh_token_changed.return_value = True
    coordinator._de_session.refresh_token = "rotated"
    client.async_get_letter_photo.side_effect = DHLApiError("boom")

    with pytest.raises(DHLApiError):
        await coordinator.async_get_letter_photo(A)
    assert entry.data[CONF_REFRESH_TOKEN] == "rotated"


async def test_diagnostics_count_letters_only(hass):
    entry = _entry(hass)
    coordinator, _ = _coordinator(hass, entry, payload(current=[_advice("A")]))
    assert _letters_info(coordinator) is None
    await coordinator._async_update_data()
    assert _letters_info(coordinator) == {
        "contract_state": "ACTIVE",
        "grant_answer": None,
        "current": 1,
        "previous": 1,
        "with_photo": 2,
    }
    assert _letters_info(object()) is None


# ---------------------------------------------------------------------------
# sensor
# ---------------------------------------------------------------------------


def test_letters_sensor():
    coordinator = MagicMock()
    coordinator.letters = [
        {"id": A, "current": True, "date": "2026-12-26"},
        {"id": B, "current": False, "date": "2026-12-23"},
    ]
    sensor = DHLLettersSensor(coordinator, MagicMock(entry_id="e1", data={}))
    assert sensor.unique_id == "e1_letters"
    assert sensor.native_value == 1
    assert sensor.extra_state_attributes == {
        "letters": [coordinator.letters[0]],
        "previous_letters": [coordinator.letters[1]],
    }


async def test_sensor_platform_adds_letters_only_when_active(hass):
    for active, expected in ((True, True), (False, False)):
        coordinator = MagicMock(data=[], letters_active=active, letters=[])
        entry = MockConfigEntry(domain=DOMAIN, title="Germany", data={})
        entry.add_to_hass(hass)
        entry.runtime_data = MagicMock(coordinator=coordinator)
        added: list = []
        await setup_sensors(hass, entry, added.extend)
        assert any(isinstance(e, DHLLettersSensor) for e in added) is expected


# ---------------------------------------------------------------------------
# image platform
# ---------------------------------------------------------------------------


def _image_coordinator(letters, photos=None) -> MagicMock:
    coordinator = MagicMock()
    coordinator.letters = letters
    coordinator.letters_fetched = True
    coordinator.last_update_success = True
    photos = set(photos if photos is not None else [letter["id"] for letter in letters])
    coordinator.letter_has_photo.side_effect = lambda letter_id: letter_id in photos
    coordinator.async_get_letter_photo = AsyncMock(return_value=JPEG)
    listeners = []
    coordinator.async_add_listener.side_effect = lambda listener, *_: (
        listeners.append(listener) or (lambda: None)
    )
    coordinator.listeners = listeners
    return coordinator


def _letter(letter_id: str, current: bool = True) -> dict:
    return {
        "id": letter_id,
        "date": "2026-12-26",
        "current": current,
        "campaign_url": None,
        "campaign_link_text": None,
    }


def _image_entry(hass, coordinator) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="Germany (abc123)", data={})
    entry.add_to_hass(hass)
    entry.runtime_data = MagicMock(coordinator=coordinator)
    return entry


async def test_image_platform_follows_current_letters(hass):
    coordinator = _image_coordinator([_letter(A), _letter(B, current=False)])
    entry = _image_entry(hass, coordinator)
    added: list[DHLLetterImage] = []

    await async_setup_entry(hass, entry, added.extend)
    assert [image.unique_id for image in added] == [letter_unique_id(entry.entry_id, A)]

    registry = er.async_get(hass)
    registry.async_get_or_create(
        "image", DOMAIN, letter_unique_id(entry.entry_id, "OLD"), config_entry=entry
    )
    coordinator.letters = [_letter(A), _letter(B)]
    coordinator.listeners[0]()
    assert len(added) == 2
    assert not registry.async_get_entity_id(
        "image", DOMAIN, letter_unique_id(entry.entry_id, "OLD")
    )


async def test_image_platform_prunes_nothing_before_a_fetch(hass):
    coordinator = _image_coordinator([])
    coordinator.letters_fetched = False
    entry = _image_entry(hass, coordinator)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "image", DOMAIN, letter_unique_id(entry.entry_id, "OLD"), config_entry=entry
    )
    await async_setup_entry(hass, entry, lambda entities: None)
    assert registry.async_get_entity_id(
        "image", DOMAIN, letter_unique_id(entry.entry_id, "OLD")
    )


async def test_image_serves_and_caches_the_photo(hass):
    coordinator = _image_coordinator([_letter(A)])
    image = DHLLetterImage(hass, coordinator, MagicMock(entry_id="e1", data={}), A, 1)
    assert image.available
    assert image.extra_state_attributes["date"] == "2026-12-26"
    assert image.translation_placeholders == {"date": "2026-12-26", "number": "1"}

    assert await image.async_image() == JPEG
    assert await image.async_image() == JPEG
    coordinator.async_get_letter_photo.assert_awaited_once()
    assert image.content_type == "image/jpeg"


async def test_image_gone_turns_unavailable(hass):
    coordinator = _image_coordinator([_letter(A)])
    coordinator.async_get_letter_photo.side_effect = DHLLetterImageGoneError("404")
    image = DHLLetterImage(hass, coordinator, MagicMock(entry_id="e1", data={}), A, 1)
    image.async_write_ha_state = MagicMock()
    assert await image.async_image() is None
    assert not image.available
    assert await image.async_image() is None
    coordinator.async_get_letter_photo.assert_awaited_once()


async def test_image_failures_warn_once_and_return_nothing(hass, caplog):
    coordinator = _image_coordinator([_letter(A)])
    image = DHLLetterImage(hass, coordinator, MagicMock(entry_id="e1", data={}), A, 1)

    coordinator.async_get_letter_photo.side_effect = DHLApiError("boom")
    assert await image.async_image() is None
    assert await image.async_image() is None
    assert caplog.text.count("DHLApiError") == 1

    coordinator.async_get_letter_photo.side_effect = None
    coordinator.async_get_letter_photo.return_value = b"garbage"
    assert await image.async_image() is None
    assert "not an image" in caplog.text

    coordinator.async_get_letter_photo.return_value = None
    assert await image.async_image() is None


async def test_image_of_a_letter_that_left_the_list(hass):
    coordinator = _image_coordinator([])
    image = DHLLetterImage(hass, coordinator, MagicMock(entry_id="e1", data={}), A, 1)
    assert not image.available
    assert image.extra_state_attributes == {}
    assert image.translation_placeholders == {"date": "", "number": "1"}


async def test_letters_sensor_follows_the_service(hass):
    coordinator = MagicMock(spec=DHLCoordinator)
    coordinator.data = []
    coordinator.letters = []
    coordinator.letters_active = False
    coordinator.letters_fetched = True
    listeners = []
    coordinator.async_add_listener.side_effect = lambda listener, *_: (
        listeners.append(listener) or (lambda: None)
    )
    entry = MockConfigEntry(domain=DOMAIN, title="Germany", data={})
    entry.add_to_hass(hass)
    entry.runtime_data = MagicMock(coordinator=coordinator)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_letters", config_entry=entry
    )
    added: list = []

    await setup_sensors(hass, entry, added.extend)
    # Switched off: the old sensor goes.
    assert not registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_letters"
    )
    assert not any(isinstance(e, DHLLettersSensor) for e in added)

    # Switched on later: the sensor comes without a reload, once.
    coordinator.letters_active = True
    listeners[0]()
    listeners[0]()
    assert sum(isinstance(e, DHLLettersSensor) for e in added) == 1


def test_image_errors_never_carry_the_url():
    error = aiohttp.ClientResponseError(
        MagicMock(real_url="https://x/image/v1.0/KEY"), (), status=502
    )
    assert _describe(error) == "HTTP 502"
    assert _describe(aiohttp.InvalidURL("https://x/image/v1.0/KEY")) == "InvalidURL"
    assert _describe(DHLApiError("letter photo HTTP 500")).endswith("HTTP 500")


def test_image_date_is_a_berlin_day(hass):
    coordinator = _image_coordinator([_letter(A)])
    image = DHLLetterImage(hass, coordinator, MagicMock(entry_id="e1", data={}), A, 1)
    assert image.image_last_updated.isoformat() == "2026-12-26T00:00:00+01:00"
