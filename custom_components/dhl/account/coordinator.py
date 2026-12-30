"""Coordinator for the DHL parcel tracker integration.

Fetching and event firing only — the parcel mapping lives in :mod:`.parcels`
(which dispatches into :mod:`.countries.de`). One endpoint serves both
models: the account inbox is fetched unconditionally,
and any manually-tracked code (`dhl.track_parcel`) not already present in the
inbox is fetched by number and merged in.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
import logging
from zoneinfo import ZoneInfo

import aiohttp
from homeassistant.components.zone import async_active_zone
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_COUNTRY,
    CONF_DHL_PL_COOKIES,
    CONF_INCLUDE_HISTORY,
    CONF_LIVE_TRACKING,
    CONF_REFRESH_TOKEN,
    CONF_TRACKED_CODES,
    DEFAULT_INCLUDE_HISTORY,
    DEFAULT_LIVE_TRACKING,
    DHL_DE_LETTERS_INTERVAL_MINUTES,
    DHL_OUT_FOR_DELIVERY_STALL_HOURS,
    DHL_POLL_HOT_INTERVAL_MINUTES,
    DHL_POLL_HOT_LEAD_HOURS,
    DHL_POLL_LIVE_INTERVAL_MINUTES,
    DHL_POLL_LIVE_STAGGER_SECONDS,
    DHL_POLL_MID_INTERVAL_MINUTES,
    DHL_POLL_QUIET_END_HOUR,
    DHL_POLL_QUIET_START_HOUR,
    DHL_POLL_STAGGER_MINUTES,
    DOMAIN,
    NEW_ISSUE_URL,
    ParcelStatus,
)
from ..contents import ContentsStore, normalize_code
from .client import DHLApiClient, DHLApiError, DHLAuthError
from .countries.de import (
    destination_coordinates_de,
    is_tracked_letter_element,
    live_position_de,
)
from .countries.de.letters import parse_letters
from .countries.de.session import DHLDeSession
from .parcels import (
    apply_delivered_filter,
    is_outgoing,
    normalize_parcel,
    sort_parcels_by_ts,
)

_LOGGER = logging.getLogger(__name__)

_HOT_INTERVAL = timedelta(minutes=DHL_POLL_HOT_INTERVAL_MINUTES)
_LIVE_INTERVAL = timedelta(minutes=DHL_POLL_LIVE_INTERVAL_MINUTES)
_MID_INTERVAL = timedelta(minutes=DHL_POLL_MID_INTERVAL_MINUTES)
_HOT_LEAD_TIME = timedelta(hours=DHL_POLL_HOT_LEAD_HOURS)
_STALL_THRESHOLD = timedelta(hours=DHL_OUT_FOR_DELIVERY_STALL_HOURS)
_BERLIN = ZoneInfo("Europe/Berlin")
_LETTERS_INTERVAL = timedelta(minutes=DHL_DE_LETTERS_INTERVAL_MINUTES)


def _stagger(entry_id: str) -> timedelta:
    """Small, stable per-install offset so installs don't all poll in sync."""
    offset = hash(entry_id) % DHL_POLL_STAGGER_MINUTES
    return timedelta(minutes=offset)


def _in_quiet_window(now_local: datetime) -> bool:
    return DHL_POLL_QUIET_START_HOUR <= now_local.hour < DHL_POLL_QUIET_END_HOUR


def _until_next_hour(now_local: datetime, hour: int) -> timedelta:
    """Time remaining until the next occurrence of ``hour:00`` local time."""
    target = now_local.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= now_local:
        target += timedelta(days=1)
    return target - now_local


def _is_hot(parcel: dict, now: datetime) -> bool:
    if parcel.get("status") != ParcelStatus.OUT_FOR_DELIVERY:
        return False
    planned_from = parcel.get("planned_from")
    if not planned_from:
        return True
    parsed = dt_util.parse_datetime(str(planned_from))
    return parsed is None or now >= dt_util.as_utc(parsed) - _HOT_LEAD_TIME


def compute_poll_interval(entry_id: str, active_parcels: list[dict]) -> timedelta:
    """Return the next poll interval: quiet overnight, hot/mid tiered by day."""
    now = dt_util.now()
    if _in_quiet_window(now):
        interval = _until_next_hour(now, DHL_POLL_QUIET_END_HOUR)
    elif any(_is_hot(parcel, dt_util.utcnow()) for parcel in active_parcels):
        interval = _HOT_INTERVAL
    else:
        interval = _MID_INTERVAL
    return interval + _stagger(entry_id)


def live_poll_interval(entry_id: str) -> timedelta:
    """The live-tracking interval, with a per-install offset of a few seconds.

    The minute-scale ``_stagger`` would stretch a 2-minute interval by up to
    six minutes; seconds spread the installs without losing the van's motion.
    """
    return _LIVE_INTERVAL + timedelta(
        seconds=hash(entry_id) % DHL_POLL_LIVE_STAGGER_SECONDS
    )


class DHLCoordinator(DataUpdateCoordinator[list[dict]]):
    """Polls the account inbox (+ manually-tracked codes) and publishes the canonical lists.

    ``coordinator.data`` is the active (not-yet-delivered) parcels,
    ``self.delivered`` the rest.
    """

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        client: DHLApiClient,
        entry: ConfigEntry,
        *,
        de_session: DHLDeSession | None,
    ) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            # Passing config_entry makes self.config_entry available on the
            # base class, which every helper below relies on.
            config_entry=entry,
            name=DOMAIN,
            update_interval=compute_poll_interval(entry.entry_id, []),
        )
        self._client = client
        self.contents_store = ContentsStore(hass, entry.entry_id)
        # Every code this entry lists: update_contents asks which entry a code
        # belongs to.
        self.known_codes: frozenset[str] = frozenset()
        self._de_session = de_session
        self.delivered: list[dict] = []
        # Outgoing (sendungsrichtung: ABGEHEND) elements, split out of the
        # same account-inbox list as incoming ones.
        self.outgoing: list[dict] = []
        self.delivered_outgoing: list[dict] = []
        # barcode -> last seen ParcelStatus / (planned_from, planned_to).
        # ``None`` on the first refresh so events are suppressed for parcels
        # that already existed when the integration started — otherwise every
        # restart would flood users with "registered" notifications.
        self._known_state: dict[str, ParcelStatus] | None = None
        self._known_delivery_times: dict[str, tuple[str | None, str | None]] | None = (
            None
        )
        # Same suppression, for the outgoing bucket — see
        # `_fire_outgoing_change_events`. Keyed on (status, delivered) rather
        # than status alone: an outgoing parcel stays ``UNKNOWN`` until
        # ``istZugestellt`` lifts it to ``DELIVERED``, and a finished return
        # keeps ``RETURNING`` — the terminal hop is read from `delivered`.
        self._known_outgoing_state: dict[str, tuple[ParcelStatus, bool]] | None = None
        # Cached device id, attached to every fired event so device-trigger
        # automations can filter to this account's device.
        self._cached_device_id: str | None = None
        # Timestamp of the last successful poll (diagnostic sensor).
        self.last_success_time: datetime | None = None
        # rateLimited is in-band on every response — warn
        # only on the false->true flip, not on every poll it stays true.
        self._rate_limited_last = False
        # When each barcode was first seen at OUT_FOR_DELIVERY, and which
        # barcodes have already been warned about — the suspected
        # Filiale-arrival case nothing maps yet.
        self._out_for_delivery_since: dict[str, datetime] = {}
        self._stall_warned: set[str] = set()
        # Element count of the last poll's inbox, reported by diagnostics.
        # ``None`` before the first poll.
        self._last_element_count: int | None = None
        # barcode -> where the van bringing it is (``live_position_de``), for
        # the parcels out for delivery that DHL shows live. Empty unless the
        # live-tracking option is on. Kept out of ``raw``, events and
        # diagnostics: it places the van near the recipient.
        self.live: dict[str, dict] = {}
        # Whether the last poll listed every parcel: false when an inbox stub
        # or a tracked code could not be fetched. A tracker missing from an
        # incomplete ``live`` may still be valid, so it is not removed then.
        self.live_complete = True
        self._tracked_fetch_failed = False
        # barcode -> the zone a parcel goes to. DHL only sends the destination
        # while it tracks a parcel live, and the zone matters after that too.
        self._destination_zones: dict[str, str | None] = {}
        # Germany's letter announcement (Briefankündigung). ``letters`` is
        # the published list, upcoming first; the photo URLs and the grant
        # token stay here, never in a state attribute or event.
        self.letters: list[dict] = []
        self.letters_active = False
        self.letters_fetched = False
        self.letters_contract_state: str | None = None
        self._letter_photo_urls: dict[str, str] = {}
        self._letter_first_seen: dict[str, str] = {}
        self._known_letter_ids: set[str] | None = None
        self._letters_attempted_at: datetime | None = None
        self._letters_failure_warned = False

    @property
    def de_session(self) -> DHLDeSession | None:
        """The DE OIDC session, for diagnostics to report its token claims."""
        return self._de_session

    @property
    def last_element_count(self) -> int | None:
        """Inbox element count of the last poll, ``None`` before the first."""
        return self._last_element_count

    def _device_id(self) -> str | None:
        """Resolve (and cache) this entry's device id for event payloads."""
        if self._cached_device_id is not None:
            return self._cached_device_id
        registry = dr.async_get(self.hass)
        device = next(
            iter(
                dr.async_entries_for_config_entry(registry, self.config_entry.entry_id)
            ),
            None,
        )
        if device is not None:
            self._cached_device_id = device.id
        return self._cached_device_id

    @property
    def _include_history(self) -> bool:
        """Whether the opt-in per-parcel history option is enabled."""
        return bool(
            self.config_entry.options.get(CONF_INCLUDE_HISTORY, DEFAULT_INCLUDE_HISTORY)
        )

    def _tracked_codes(self) -> list[str]:
        """Return the manually-tracked piece codes (`dhl.track_parcel`)."""
        return list(self.config_entry.options.get(CONF_TRACKED_CODES, []))

    async def _async_fetch_missing_tracked(self, missing: list[str]) -> list[dict]:
        """Fetch every tracked code not already present in the inbox.

        A single tracked code's failure is logged and skipped rather than
        failing the whole poll — the inbox fetch already succeeded, so one
        bad by-number lookup should not take the rest down with it. An
        expired session is the exception: it is not one code's problem, so
        it is re-raised for the caller to turn into a reauth.
        """
        if not missing:
            return []
        results = await asyncio.gather(
            *(self._client.async_get_by_number(code) for code in missing),
            return_exceptions=True,
        )
        extra: list[dict] = []
        for code, result in zip(missing, results, strict=True):
            if isinstance(result, DHLAuthError):
                raise result
            if isinstance(result, (DHLApiError, aiohttp.ClientError)):
                _LOGGER.warning(
                    "DHL fetch failed for tracked code %s: %s", code, result
                )
                self._tracked_fetch_failed = True
                continue
            if isinstance(result, BaseException):
                raise result
            if result is not None:
                extra.append(result)
        return extra

    def _apply_contents(self, entries: Sequence[tuple[object, dict]]) -> None:
        """Put the user's own contents text over the carrier's, when there is one."""
        for code, parcel in entries:
            user_value = self.contents_store.get(code)
            if user_value is not None:
                parcel["contents"] = user_value

    def _remember_codes(self, entries: Sequence[tuple[object, dict]]) -> None:
        """Note every code this entry lists, delivered ones past retention included."""
        self.known_codes = frozenset(
            normalize_code(value)
            for code, parcel in entries
            for value in (code, parcel.get("barcode"))
            if value
        )

    def _warn_rate_limited(self, rate_limited: bool) -> None:
        """Log a WARNING on the false->true flip only."""
        if rate_limited and not self._rate_limited_last:
            _LOGGER.warning(
                "DHL Germany reported rateLimited=true — the integration "
                "keeps polling on its dynamic schedule; please report this "
                "if it repeats."
            )
        self._rate_limited_last = rate_limited

    def _track_out_for_delivery_stall(self, parcels: list[dict]) -> None:
        """Warn once per barcode stuck at OUT_FOR_DELIVERY for days.

        A Packstation arrival is recognised from `zustellung`, but a Filiale
        arrival is not — it is the most likely thing hiding behind a status
        that never advances past "out for delivery". The clock is wall time,
        never a poll count: at the hot interval an ordinary parcel on the van
        spans several polls, which is what made the counter version warn
        about four perfectly normal parcels (issue #27). The clock starts when
        this entry first sees the parcel out for delivery, so a restart gives
        it the benefit of the doubt rather than warning early.
        """
        now = dt_util.utcnow()
        seen = set()
        for parcel in parcels:
            barcode = parcel.get("barcode")
            if not barcode:
                continue
            if parcel["status"] != ParcelStatus.OUT_FOR_DELIVERY:
                continue
            # A tracked letter ends on out for delivery; it never moves on.
            if is_tracked_letter_element(parcel.get("raw")):
                continue
            seen.add(barcode)
            since = self._out_for_delivery_since.setdefault(barcode, now)
            if now - since < _STALL_THRESHOLD or barcode in self._stall_warned:
                continue
            self._stall_warned.add(barcode)
            _LOGGER.warning(
                "DHL parcel %s has stayed 'out for delivery' for more than "
                "%s hours — this may be a Filiale arrival the status ladder "
                "cannot express. Open an issue: %s",
                barcode,
                DHL_OUT_FOR_DELIVERY_STALL_HOURS,
                NEW_ISSUE_URL,
            )
        for barcode in list(self._out_for_delivery_since):
            if barcode not in seen:
                self._out_for_delivery_since.pop(barcode, None)
                self._stall_warned.discard(barcode)

    def _persist_refresh_token_if_rotated(self) -> None:
        """Persist a rotated refresh token, if the last refresh changed it."""
        if self._de_session is None or not self._de_session.pop_refresh_token_changed():
            return
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={
                **self.config_entry.data,
                CONF_REFRESH_TOKEN: self._de_session.refresh_token,
            },
        )

    async def _async_update_data(self) -> list[dict]:
        try:
            return await self._async_poll()
        except Exception:
            # The base class keeps the last interval after a failure, which
            # after an overnight poll is the whole quiet window.
            self.update_interval = compute_poll_interval(
                self.config_entry.entry_id, self.data or []
            )
            raise

    async def _async_poll(self) -> list[dict]:
        """Fetch the account inbox (+ tracked codes) and split active vs delivered.

        ``aiohttp.ClientError`` and ``DHLApiError`` are deliberately
        not caught — ``DataUpdateCoordinator`` turns them into a failed
        update and the wrapper above reschedules it. Only an expired session
        needs special handling, because retrying it forever would never
        recover.
        """
        try:
            elements, rate_limited = await self._client.async_get_incoming()
        except DHLAuthError as err:
            raise ConfigEntryAuthFailed("DHL session expired") from err
        finally:
            # A rotated refresh token is captured in `_de_session` the moment
            # the token endpoint responds, before the request that follows
            # it (here: the inbox GET) runs. Persist it now rather than only
            # after the whole poll succeeds — otherwise a rotated token that
            # DHL already invalidated the old value for is lost the instant
            # anything after the refresh fails (e.g. a timed-out GET),
            # permanently burning a token that was in fact refreshed fine.
            self._persist_refresh_token_if_rotated()

        self._last_element_count = len(elements)
        self._warn_rate_limited(rate_limited)

        country = self.config_entry.data.get(CONF_COUNTRY, "DE")
        if country == "PL":
            pl_session = self._client.pl_session
            cookies = pl_session.export_cookies() if pl_session else []
            if cookies and cookies != self.config_entry.data.get(CONF_DHL_PL_COOKIES):
                self.hass.config_entries.async_update_entry(
                    self.config_entry,
                    data={**self.config_entry.data, CONF_DHL_PL_COOKIES: cookies},
                )
        inbox_barcodes = {
            element.get("id") for element in elements if element.get("id")
        }
        missing = (
            [code for code in self._tracked_codes() if code not in inbox_barcodes]
            if country == "DE"
            else []
        )
        try:
            self._tracked_fetch_failed = False
            elements.extend(await self._async_fetch_missing_tracked(missing))
        except DHLAuthError as err:
            raise ConfigEntryAuthFailed("DHL session expired") from err
        finally:
            self._persist_refresh_token_if_rotated()

        include_history = self._include_history
        incoming_elements = [e for e in elements if not is_outgoing(e, country=country)]
        outgoing_elements = [e for e in elements if is_outgoing(e, country=country)]

        normalized = [
            normalize_parcel(raw, country=country, include_history=include_history)
            for raw in incoming_elements
        ]
        incoming_entries = [(parcel.get("barcode"), parcel) for parcel in normalized]
        self._apply_contents(incoming_entries)
        if country == "DE":
            self._apply_destination_zones(incoming_elements, normalized)
        active = [parcel for parcel in normalized if not parcel["delivered"]]
        delivered = [parcel for parcel in normalized if parcel["delivered"]]

        delivered_sorted = sort_parcels_by_ts(
            delivered, "delivered_at", descending=True
        )
        self.delivered = apply_delivered_filter(delivered_sorted, self.config_entry)
        normalized_active = sort_parcels_by_ts(active, "planned_from")

        # Events and remembered state cover every parcel; the retention option
        # only limits what the delivered sensor shows.
        incoming = normalized_active + delivered_sorted
        self._track_out_for_delivery_stall(incoming)
        self._fire_change_events(incoming)
        self._known_state = {
            parcel["barcode"]: parcel["status"]
            for parcel in incoming
            if parcel.get("barcode")
        }
        self._known_delivery_times = {
            parcel["barcode"]: (parcel.get("planned_from"), parcel.get("planned_to"))
            for parcel in incoming
            if parcel.get("barcode")
        }

        normalized_outgoing = [
            normalize_parcel(raw, country=country, include_history=include_history)
            for raw in outgoing_elements
        ]
        outgoing_entries = [(p.get("barcode"), p) for p in normalized_outgoing]
        self._apply_contents(outgoing_entries)
        self._remember_codes(incoming_entries + outgoing_entries)
        active_outgoing = [p for p in normalized_outgoing if not p["delivered"]]
        delivered_outgoing = [p for p in normalized_outgoing if p["delivered"]]

        delivered_outgoing_sorted = sort_parcels_by_ts(
            delivered_outgoing, "delivered_at", descending=True
        )
        self.delivered_outgoing = apply_delivered_filter(
            delivered_outgoing_sorted, self.config_entry
        )
        self.outgoing = sort_parcels_by_ts(active_outgoing, "planned_from")

        outgoing = self.outgoing + delivered_outgoing_sorted
        self._fire_outgoing_change_events(outgoing)
        self._known_outgoing_state = {
            parcel["barcode"]: (parcel["status"], parcel["delivered"])
            for parcel in outgoing
            if parcel.get("barcode")
        }

        if country == "DE":
            await self._async_update_letters()

        self.live = self._live_positions(country, incoming_elements, normalized)
        self.live_complete = (
            self._client.last_incoming_complete and not self._tracked_fetch_failed
        )

        self.last_success_time = datetime.now(UTC)
        self.update_interval = compute_poll_interval(
            self.config_entry.entry_id, normalized_active
        )
        if self.live:
            self.update_interval = min(
                self.update_interval, live_poll_interval(self.config_entry.entry_id)
            )
        return normalized_active

    async def _async_update_letters(self) -> None:
        """Refresh the letter announcements; a failure keeps the last list.

        Never fails the poll: the parcels are already fetched, and an account
        without Briefankündigung must not be told about it on every poll. At
        most every ``_LETTERS_INTERVAL``, so the live tier does not ask too.
        """
        now = dt_util.utcnow()
        if (
            self._letters_attempted_at is not None
            and now - self._letters_attempted_at < _LETTERS_INTERVAL
        ):
            return
        self._letters_attempted_at = now
        try:
            payload = await self._client.async_get_letters()
        except Exception as err:  # noqa: BLE001 - letters must never fail the parcel poll
            detail = str(err) if isinstance(err, DHLApiError) else type(err).__name__
            if self.letters_active and not self._letters_failure_warned:
                self._letters_failure_warned = True
                _LOGGER.warning(
                    "Could not refresh DHL Germany's letter announcements (%s); "
                    "the last list stays. If this keeps happening, open an "
                    "issue: %s",
                    detail,
                    NEW_ISSUE_URL,
                )
            else:
                _LOGGER.debug(
                    "DHL Germany letter announcements unavailable: %s", detail
                )
            return
        finally:
            self._persist_refresh_token_if_rotated()
        if not isinstance(payload, dict):
            return
        snapshot = parse_letters(payload, dt_util.now(_BERLIN).date())
        self.letters_contract_state = snapshot.contract_state
        self.letters_active = snapshot.active
        letters = snapshot.letters if snapshot.active else []
        for letter in letters:
            # A letter still on its way carries no date of its own: keep the
            # day it was first announced rather than moving it along daily.
            if letter["current"] and letter["date"]:
                letter["date"] = self._letter_first_seen.setdefault(
                    letter["id"], letter["date"]
                )
        current_ids = {letter["id"] for letter in letters}
        self._letter_first_seen = {
            letter_id: day
            for letter_id, day in self._letter_first_seen.items()
            if letter_id in current_ids
        }
        self._fire_letter_events(letters)
        self._known_letter_ids = current_ids
        self.letters = letters
        self._letter_photo_urls = snapshot.image_urls if snapshot.active else {}
        self.letters_fetched = True

    @property
    def letter_grant_answer(self) -> str | None:
        """How the photo host last answered a grant, values left out."""
        answer = getattr(self._client, "last_grant_answer", None)
        return answer if isinstance(answer, str) else None

    def letter_has_photo(self, letter_id: str) -> bool:
        """Whether a letter's envelope photo can be fetched."""
        return letter_id in self._letter_photo_urls

    async def async_get_letter_photo(self, letter_id: str) -> bytes | None:
        """The decrypted envelope photo of a letter, ``None`` if it has none."""
        url = self._letter_photo_urls.get(letter_id)
        if url is None:
            return None
        try:
            return await self._client.async_get_letter_photo(url)
        finally:
            self._persist_refresh_token_if_rotated()

    def _fire_letter_events(self, letters: list[dict]) -> None:
        """Fire ``dhl_letter_announced`` for each upcoming letter not seen before.

        Silent on the first fetch, like the parcel events: a letter already
        announced before Home Assistant started is not news.
        """
        if self._known_letter_ids is None:
            return
        device_id = self._device_id()
        for letter in letters:
            if letter["current"] and letter["id"] not in self._known_letter_ids:
                self.hass.bus.async_fire(
                    f"{DOMAIN}_letter_announced", {**letter, "device_id": device_id}
                )

    def _apply_destination_zones(
        self, elements: list[dict], parcels: list[dict]
    ) -> None:
        """Put the zone each parcel goes to in ``raw``, never the coordinates.

        ``None`` while DHL has not sent the destination, and when it lies in
        no zone.
        """
        for element, parcel in zip(elements, parcels, strict=True):
            barcode = parcel["barcode"]
            if barcode and (coordinates := destination_coordinates_de(element)):
                zone = async_active_zone(self.hass, *coordinates)
                self._destination_zones[barcode] = zone.entity_id if zone else None
            parcel["raw"]["destination_zone"] = self._destination_zones.get(barcode)
        if self._client.last_incoming_complete and not self._tracked_fetch_failed:
            listed = {parcel["barcode"] for parcel in parcels}
            self._destination_zones = {
                barcode: zone
                for barcode, zone in self._destination_zones.items()
                if barcode in listed
            }

    def _live_positions(
        self, country: str, elements: list[dict], parcels: list[dict]
    ) -> dict[str, dict]:
        """Van positions of the incoming parcels out for delivery, if followed."""
        if country != "DE" or not self.config_entry.options.get(
            CONF_LIVE_TRACKING, DEFAULT_LIVE_TRACKING
        ):
            return {}
        out_for_delivery = {
            parcel["barcode"]
            for parcel in parcels
            if parcel.get("barcode")
            and parcel["status"] == ParcelStatus.OUT_FOR_DELIVERY
        }
        positions: dict[str, dict] = {}
        for element in elements:
            barcode = element.get("id")
            if (
                isinstance(barcode, str)
                and barcode in out_for_delivery
                and (position := live_position_de(element))
            ):
                positions[barcode] = position
        return positions

    def _fire_outgoing_change_events(self, parcels: list[dict]) -> None:
        """Fire status/delivered events for outgoing parcels.

        Silent on the very
        first refresh, the hop **to** delivered fires only
        ``_outgoing_parcel_delivered`` (never also
        ``_outgoing_parcel_status_changed``), and there is no outgoing
        ``registered`` or ``delivery_time_changed``. The terminal hop is
        read off the `delivered` bool rather than `status == DELIVERED` —
        a finished return keeps ``RETURNING`` yet is delivered.
        """
        if self._known_outgoing_state is None:
            return

        device_id = self._device_id()

        for parcel in parcels:
            barcode = parcel.get("barcode")
            if not barcode or barcode not in self._known_outgoing_state:
                continue
            old_status, old_delivered = self._known_outgoing_state[barcode]
            new_status = parcel["status"]
            new_delivered = parcel["delivered"]
            if new_delivered and not old_delivered:
                self.hass.bus.async_fire(
                    f"{DOMAIN}_outgoing_parcel_delivered",
                    {**parcel, "device_id": device_id},
                )
            elif old_status != new_status:
                self.hass.bus.async_fire(
                    f"{DOMAIN}_outgoing_parcel_status_changed",
                    {
                        **parcel,
                        "device_id": device_id,
                        "old_status": old_status,
                        "new_status": new_status,
                    },
                )

    def _fire_change_events(self, parcels: list[dict]) -> None:
        """Fire registered / status-changed / delivered / delivery-time events.

        Silent on the very first refresh — we cannot know which parcels are
        genuinely new versus already present before HA started.

        The event contract, identical across the suite:

        * every payload is the full normalised parcel plus ``device_id``;
        * the hop **to** ``delivered`` fires only ``_parcel_delivered``, never
          also ``_parcel_status_changed``;
        * a barcode first seen already-delivered fires nothing;
        * ``registered`` only fires for a new, not-yet-delivered barcode;
        * an ETA going ``value → null`` is intentionally silent — the carrier
          just lost the window, which is not worth waking someone up for.
        """
        if self._known_state is None:
            return

        known_times = self._known_delivery_times or {}
        device_id = self._device_id()

        for parcel in parcels:
            barcode = parcel.get("barcode")
            if not barcode:
                continue
            new_status = parcel["status"]
            if barcode not in self._known_state:
                if new_status != ParcelStatus.DELIVERED:
                    self.hass.bus.async_fire(
                        f"{DOMAIN}_parcel_registered",
                        {**parcel, "device_id": device_id},
                    )
                continue

            if self._known_state[barcode] != new_status:
                if new_status == ParcelStatus.DELIVERED:
                    self.hass.bus.async_fire(
                        f"{DOMAIN}_parcel_delivered",
                        {**parcel, "device_id": device_id},
                    )
                else:
                    self.hass.bus.async_fire(
                        f"{DOMAIN}_parcel_status_changed",
                        {
                            **parcel,
                            "device_id": device_id,
                            "old_status": self._known_state[barcode],
                            "new_status": new_status,
                        },
                    )

            old_from, old_to = known_times.get(barcode, (None, None))
            new_from = parcel.get("planned_from")
            new_to = parcel.get("planned_to")
            from_changed = new_from is not None and new_from != old_from
            to_changed = new_to is not None and new_to != old_to
            if from_changed or to_changed:
                self.hass.bus.async_fire(
                    f"{DOMAIN}_parcel_delivery_time_changed",
                    {
                        **parcel,
                        "device_id": device_id,
                        "old_planned_from": old_from,
                        "new_planned_from": new_from,
                        "old_planned_to": old_to,
                        "new_planned_to": new_to,
                    },
                )
