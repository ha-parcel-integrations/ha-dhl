"""Coordinator for the tracking-code source.

Every poll asks the keyless backends in :data:`_KEYLESS_CHAIN` at the same
time, one cheap, unthrottled batch each. Until a parcel is delivered, every
backend that accepts its code is asked, because they see different legs of
the same journey (a parcel sent from Germany to Spain shows only its
announcement on the gateway, and the rest on DHL Iberia); the answers are
combined, and the one with the newest scan decides the status. The
Express-routed subset runs on a throttled queue
instead — one token bucket per entry, spent on at most one Express code per
cycle, ranked by :data:`_QUEUE_PRIORITY` — because the Express backend's
 answers a handful of requests and then stands down with no
advance warning (see ``express.py`` and the research this was sized from).

A code Express cannot answer is tried once against DHL Freight Sweden and DHL
Iberia; a code found there is polled with the keyless backends from then on
and never queued for Express again.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
import hashlib
import logging
import random
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from ..account.coordinator import compute_poll_interval
from ..const import (
    CONF_INCLUDE_HISTORY,
    CONF_PARCELS,
    CONF_TRACKING_CODE,
    DEFAULT_INCLUDE_HISTORY,
    DHL_EXPRESS_JITTER_FRACTION,
    DHL_EXPRESS_MIN_CYCLE_GAP_SECONDS,
    DHL_EXPRESS_REQUEST_BUDGET_CAPACITY,
    DHL_EXPRESS_REQUEST_BUDGET_REFILL_SECONDS,
    DHL_EXPRESS_STAGGER_MINUTES,
    DHL_EXPRESS_TRACKED_CODE_SOFT_LIMIT,
    DIRECTION_OUTGOING,
    DOMAIN,
    TRACKING_STORAGE_KEY,
    TRACKING_STORAGE_VERSION,
    DHLApiError,
    DHLExpressCredentialError,
    DHLExpressThrottledError,
    ParcelStatus,
)
from ..contents import ContentsStore, normalize_code
from . import (
    BACKEND_ECOMMERCE_UK,
    BACKEND_EXPRESS,
    BACKEND_GATEWAY,
    BACKEND_HAMTA,
    BACKEND_IBERIA,
    BACKEND_MOJDHL,
    BACKEND_PAKET,
    BACKEND_UNKNOWN,
    SHAPE_TEN_DIGIT,
    classify_shape,
    tracked_direction,
)
from .budget import RequestBudget
from .ecommerce_uk import async_fetch_ecommerce_uk, ecommerce_uk_shaped
from .express import async_fetch_express
from .gateway import async_fetch_gateway
from .hamta import async_fetch_hamta, hamta_shaped
from .iberia import async_fetch_iberia, iberia_shaped
from .mojdhl import async_fetch_mojdhl, mojdhl_shaped
from .paket import DHLPaketUnreachableError, async_fetch_paket, paket_shaped
from .parcels import (
    BACKEND_KEY,
    apply_delivered_filter,
    merge_parcels,
    normalize_parcel,
    sort_parcels_by_ts,
    tracking_page_locale,
    tracking_page_url,
)

_LOGGER = logging.getLogger(__name__)

# Never-attempted codes always come first, then
# whatever can plausibly change soonest. A parcel waiting at a pickup point
# cannot change until a human collects it, so it sorts last.
_QUEUE_PRIORITY = (
    ParcelStatus.OUT_FOR_DELIVERY,
    ParcelStatus.PROBLEM,
    ParcelStatus.RETURNING,
    ParcelStatus.IN_TRANSIT,
    ParcelStatus.REGISTERED,
    ParcelStatus.UNKNOWN,
    ParcelStatus.AT_PICKUP_POINT,
)

# The floor has to
# clear a full rotation of the queue, so it is sized from the queue length,
# not fixed.
_MIN_OVERDUE_INTERVALS = 3

# Backoff on a DRG10012 stand-down: `BACKOFF_BASE_SECONDS * 2**failures`,
# capped, and never shorter than a refill interval (enforced below) — a
# shorter stand-down would poll straight back into the cooldown it exists to
# wait out. The base is the refill interval itself, so the first stand-down
# already sits at "one full refill, doubled" rather than "one refill".
_BACKOFF_BASE_SECONDS = DHL_EXPRESS_REQUEST_BUDGET_REFILL_SECONDS
_BACKOFF_CAP_SECONDS = DHL_EXPRESS_REQUEST_BUDGET_REFILL_SECONDS * 6

STORE_SAVE_DELAY_SECONDS = 15

# (backend, label, which codes it may be tried with, batch fetch), in the
# order that breaks a tie between two equally fresh answers. A bare 10-digit
# code is never sent to the gateway, which has never resolved one.
_KEYLESS_CHAIN = (
    (
        BACKEND_GATEWAY,
        "DHL tracking gateway",
        lambda code, shape: shape not in (BACKEND_EXPRESS, SHAPE_TEN_DIGIT),
        lambda session, codes: async_fetch_gateway(session, codes),
    ),
    (
        BACKEND_MOJDHL,
        "Mój DHL",
        lambda code, shape: mojdhl_shaped(code),
        lambda session, codes: async_fetch_mojdhl(session, codes),
    ),
    (
        BACKEND_IBERIA,
        "DHL Iberia",
        lambda code, shape: shape != BACKEND_EXPRESS and iberia_shaped(code),
        lambda session, codes: async_fetch_iberia(session, codes),
    ),
    (
        BACKEND_HAMTA,
        "DHL Freight",
        lambda code, shape: (
            shape in (SHAPE_TEN_DIGIT, BACKEND_UNKNOWN) and hamta_shaped(code)
        ),
        lambda session, codes: async_fetch_hamta(session, codes),
    ),
    (
        BACKEND_PAKET,
        "DHL Paket",
        lambda code, shape: (
            shape not in (BACKEND_EXPRESS, SHAPE_TEN_DIGIT) and paket_shaped(code)
        ),
        lambda session, codes: async_fetch_paket(session, codes),
    ),
    (
        BACKEND_ECOMMERCE_UK,
        "DHL eCommerce UK",
        lambda code, shape: shape == BACKEND_UNKNOWN and ecommerce_uk_shaped(code),
        lambda session, codes: async_fetch_ecommerce_uk(session, codes),
    ),
)
_KEYLESS_BACKENDS = tuple(backend for backend, *_ in _KEYLESS_CHAIN)

# While a code's answers show no more than its announcement, the rest of the
# journey may still turn up on another backend (a parcel from Germany only
# appears on DHL Iberia once it reaches Spain), so the others keep being asked.
_STILL_SEARCHING = (None, ParcelStatus.REGISTERED, ParcelStatus.UNKNOWN)


def _stagger_minutes(entry_id: str) -> int:
    """Deterministic per-install offset, stable across restarts."""
    # Not hash(): str hashes are salted per process, so the offset moved on
    # every restart.
    digest = hashlib.sha256(entry_id.encode()).hexdigest()
    return int(digest, 16) % DHL_EXPRESS_STAGGER_MINUTES


def _placeholder_raw(code: str, backend: str) -> dict:
    """Build a minimal raw payload so an unfetched code still gets a sensor."""
    if backend == BACKEND_EXPRESS:
        return {"id": code, "status": "", "checkpoints": [], BACKEND_KEY: "express"}
    return {"barcode": code, "events": [], BACKEND_KEY: "gateway"}


class DHLTrackingCoordinator(DataUpdateCoordinator[list[dict]]):
    """Polls every tracked code and publishes the canonical parcel lists.

    ``coordinator.data`` is the active (not-yet-delivered) parcels,
    ``self.delivered`` the rest, and ``outgoing``/``delivered_outgoing`` the
    same split for codes the user filed as outgoing — same contract as the
    account coordinator. ``de_session`` and ``last_element_count`` are always
    ``None`` purely so the platform files and diagnostics can treat both
    coordinators interchangeably without a source-specific branch.
    """

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, client, entry: ConfigEntry) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=compute_poll_interval(entry.entry_id, []),
        )
        self._client = client
        self.contents_store = ContentsStore(hass, entry.entry_id)
        # Every code this entry lists: update_contents asks which entry a code
        # belongs to.
        self.known_codes: frozenset[str] = frozenset()
        self.delivered: list[dict] = []
        self.outgoing: list[dict] = []
        self.delivered_outgoing: list[dict] = []
        # Always None — see the class docstring.
        self.de_session = None
        self.last_element_count: int | None = None

        # code -> last successful raw payload (tagged with its backend), so a
        # cycle that could not afford (or chose not) to fetch a code still
        # republishes its last known data instead of dropping the sensor.
        self._raw_cache: dict[str, dict] = {}
        # code -> {keyless backend: raw}: every keyless answer, combined into
        # one parcel at publish time.
        self._sources: dict[str, dict[str, dict]] = {}
        self._delivered_codes: set[str] = set()
        # Express-queue bookkeeping only — the gateway is never rationed.
        self._attempted_codes: set[str] = set()
        self._last_fetch_by_code: dict[str, float] = {}
        self._status_by_code: dict[str, ParcelStatus] = {}
        self._store: Store = Store(
            hass, TRACKING_STORAGE_VERSION, f"{TRACKING_STORAGE_KEY}.{entry.entry_id}"
        )
        # Restored from disk in async_load_cache.
        self._budget = RequestBudget(
            capacity=DHL_EXPRESS_REQUEST_BUDGET_CAPACITY,
            refill_seconds=DHL_EXPRESS_REQUEST_BUDGET_REFILL_SECONDS,
        )
        self._consecutive_failures = 0
        self._standdown_until_utc: float | None = None
        # A 401/403 means the credential itself was rejected — not
        # recoverable by retrying, so Express fetching stops for the rest of
        # this running entry rather than repeating the failure every cycle.
        self._express_disabled = False
        self._warned_soft_limit = False
        # Codes the Express fallbacks already answered not-found while Express
        # was out of action, so a stand-down does not re-ask them every cycle.
        self._fallback_misses: set[str] = set()
        # DHL Paket only answers a German IP. Elsewhere every request fails
        # alike, possibly only after the timeout, so after the first such
        # failure it is skipped for the rest of this running entry.
        self._paket_unreachable = False
        self._warned_not_found: set[str] = set()

        self._known_state: dict[str, ParcelStatus] | None = None
        self._known_delivery_times: dict[str, tuple[str | None, str | None]] | None = (
            None
        )
        self._known_outgoing_state: dict[str, tuple[ParcelStatus, bool]] | None = None
        self._cached_device_id: str | None = None
        self.last_success_time: datetime | None = None

    @property
    def express_budget_available(self) -> int:
        """Whole Express request tokens spendable right now (diagnostics)."""
        return self._budget.available()

    @property
    def express_consecutive_failures(self) -> int:
        """Consecutive DRG10012 stand-downs behind the current backoff (diagnostics)."""
        return self._consecutive_failures

    @property
    def express_standing_down(self) -> bool:
        """Whether a DRG10012 stand-down is currently in effect (diagnostics)."""
        return self._standing_down()

    @property
    def express_disabled(self) -> bool:
        """Whether Express polling was permanently aborted this run (diagnostics)."""
        return self._express_disabled

    @property
    def paket_unreachable(self) -> bool:
        """Whether DHL Paket is skipped for the rest of this run (diagnostics)."""
        return self._paket_unreachable

    async def async_load_cache(self) -> None:
        """Restore the payload cache, Express budget and stand-down from disk.

        Called once during setup, before the first refresh, so Express parcels
        show their last known data instead of placeholders and a restart
        during a stand-down keeps waiting it out. A missing or malformed store
        is not an error — the coordinator simply starts cold.
        """
        stored = await self._store.async_load()
        if not isinstance(stored, dict):
            return
        raw_cache = stored.get("raw_cache")
        if isinstance(raw_cache, dict):
            self._raw_cache = {
                code: raw
                for code, raw in raw_cache.items()
                if isinstance(code, str)
                and isinstance(raw, dict)
                and raw.get(BACKEND_KEY) in (BACKEND_EXPRESS, *_KEYLESS_BACKENDS)
            }
        sources = stored.get("sources")
        if isinstance(sources, dict):
            self._sources = {
                code: answers
                for code, by_backend in sources.items()
                if isinstance(code, str)
                and isinstance(by_backend, dict)
                and (
                    answers := {
                        backend: raw
                        for backend, raw in by_backend.items()
                        if backend in _KEYLESS_BACKENDS and isinstance(raw, dict)
                    }
                )
            }
        for code, raw in self._raw_cache.items():
            # A store written before answers were combined holds one each.
            backend = raw[BACKEND_KEY]
            if backend in _KEYLESS_BACKENDS and code not in self._sources:
                self._sources[code] = {
                    backend: {k: v for k, v in raw.items() if k != BACKEND_KEY}
                }
        delivered_codes = stored.get("delivered_codes")
        if isinstance(delivered_codes, list):
            self._delivered_codes = {c for c in delivered_codes if isinstance(c, str)}
        attempted_codes = stored.get("attempted_codes")
        if isinstance(attempted_codes, list):
            self._attempted_codes = {c for c in attempted_codes if isinstance(c, str)}
        per_code = stored.get("last_fetch_by_code")
        if isinstance(per_code, dict):
            self._last_fetch_by_code = {
                code: float(when)
                for code, when in per_code.items()
                if isinstance(code, str) and isinstance(when, (int, float))
            }
        failures = stored.get("consecutive_failures")
        if isinstance(failures, int) and failures > 0:
            self._consecutive_failures = failures
        standdown_until = stored.get("standdown_until_utc")
        if isinstance(standdown_until, (int, float)):
            # A deadline, not a duration: re-deriving it from the failure
            # count would restart the stand-down at full length on every boot.
            self._standdown_until_utc = float(standdown_until)
        self._budget = RequestBudget.from_dict(
            stored.get("budget"),
            DHL_EXPRESS_REQUEST_BUDGET_CAPACITY,
            DHL_EXPRESS_REQUEST_BUDGET_REFILL_SECONDS,
        )
        _LOGGER.debug(
            "DHL tracking restored cache: %s payloads, %s attempted Express "
            "codes, %s delivered, %s consecutive stand-downs, %s Express "
            "request(s) of budget left",
            len(self._raw_cache),
            len(self._attempted_codes),
            len(self._delivered_codes),
            self._consecutive_failures,
            self._budget.available(),
        )

    def _persist_cache(self) -> None:
        """Queue a debounced write of the cache and the Express queue state."""
        self._store.async_delay_save(
            lambda: {
                "raw_cache": self._raw_cache,
                "sources": self._sources,
                "delivered_codes": sorted(self._delivered_codes),
                "attempted_codes": sorted(self._attempted_codes),
                "last_fetch_by_code": self._last_fetch_by_code,
                "consecutive_failures": self._consecutive_failures,
                "standdown_until_utc": self._standdown_until_utc,
                "budget": self._budget.as_dict(),
            },
            STORE_SAVE_DELAY_SECONDS,
        )

    async def async_remove_cache(self) -> None:
        """Delete this entry's persisted cache."""
        await self._store.async_remove()

    @property
    def _include_history(self) -> bool:
        return bool(
            self.config_entry.options.get(CONF_INCLUDE_HISTORY, DEFAULT_INCLUDE_HISTORY)
        )

    def _tracked_codes(self) -> list[str]:
        return [
            item[CONF_TRACKING_CODE]
            for item in self.config_entry.options.get(CONF_PARCELS, [])
            if item.get(CONF_TRACKING_CODE)
        ]

    def _device_id(self) -> str | None:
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

    def _standing_down(self) -> bool:
        if not self._standdown_until_utc:
            return False
        return self._standdown_until_utc - time.time() > 0

    def _register_express_throttle(self) -> None:
        self._consecutive_failures += 1
        backoff = min(
            _BACKOFF_BASE_SECONDS * 2**self._consecutive_failures,
            _BACKOFF_CAP_SECONDS,
        )
        # Never shorter than the configured floor: see the module
        # docstring's reasoning. Stagger (deterministic per install) plus a
        # fresh per-cycle jitter spread multiple installs' recovery apart.
        backoff = max(backoff, DHL_EXPRESS_MIN_CYCLE_GAP_SECONDS)
        stagger = _stagger_minutes(self.config_entry.entry_id) * 60
        jitter = random.uniform(0, backoff * DHL_EXPRESS_JITTER_FRACTION)
        total = backoff + stagger + jitter
        self._standdown_until_utc = time.time() + total
        _LOGGER.warning(
            "DHL Express's abuse heuristic triggered — standing down for "
            "%.0f minutes. This is expected under normal use and needs no "
            "action; the Express half of tracking resumes automatically.",
            total / 60,
        )

    def _express_queue(self, candidates: list[str]) -> list[str]:
        """Rank Express-routed candidates for the next request.

        The overdue band keeps a low-priority code from starving behind
        higher-ranked ones. Delivered codes are filtered out by
        the caller before this is reached.
        """
        ranking = {status: rank for rank, status in enumerate(_QUEUE_PRIORITY)}
        unknown_rank = len(_QUEUE_PRIORITY)
        now = time.time()
        max_overdue = max(_MIN_OVERDUE_INTERVALS, len(candidates) + 1)

        def sort_key(code: str) -> tuple[int, int, int, float]:
            never_attempted = code not in self._attempted_codes
            status = self._status_by_code.get(code)
            last_fetch = self._last_fetch_by_code.get(code, 0.0)
            overdue = min(
                int((now - last_fetch) // DHL_EXPRESS_REQUEST_BUDGET_REFILL_SECONDS),
                max_overdue,
            )
            return (
                0 if never_attempted else 1,
                -overdue,
                ranking.get(status, unknown_rank)
                if status is not None
                else unknown_rank,
                last_fetch,
            )

        return sorted(candidates, key=sort_key)

    def _record_express_attempt(self, code: str) -> None:
        self._budget.try_spend()
        self._attempted_codes.add(code)
        self._last_fetch_by_code[code] = time.time()

    def _backend_of(self, code: str) -> str | None:
        cached = self._raw_cache.get(code)
        return cached.get(BACKEND_KEY) if cached else None

    async def _async_try_fallbacks(self, code: str) -> None:
        """Try a code Express could not answer on DHL Freight Sweden and DHL Iberia."""
        if self._backend_of(code) == BACKEND_EXPRESS:
            return
        fallbacks = [
            (BACKEND_HAMTA, "DHL Freight", async_fetch_hamta),
            (BACKEND_IBERIA, "DHL Iberia", async_fetch_iberia),
        ]
        answers = await asyncio.gather(
            *(fetch(self._client, [code]) for _, _, fetch in fallbacks),
            return_exceptions=True,
        )
        found = False
        for (backend, label, _), answer in zip(fallbacks, answers, strict=True):
            if isinstance(answer, DHLApiError):
                _LOGGER.warning("%s fetch failed for %s: %s", label, code, answer)
                continue
            if isinstance(answer, BaseException):
                raise answer
            if code in answer:
                self._store_answer(code, backend, answer[code])
                found = True
        if found:
            self._fallback_misses.discard(code)
        else:
            self._fallback_misses.add(code)

    async def _async_fetch_one_express(self, code: str) -> None:
        """Spend the cycle's one Express request, if any, on ``code``.

        Whenever that leaves the code without an Express record, it falls
        through to the keyless fallbacks.
        """
        await self._async_fetch_express_request(code)
        await self._async_try_fallbacks(code)

    async def _async_fetch_express_request(self, code: str) -> None:
        try:
            payload = await async_fetch_express(self._client, code)
        except DHLExpressThrottledError:
            self._register_express_throttle()
            return
        except DHLExpressCredentialError as err:
            self._express_disabled = True
            _LOGGER.warning(
                "DHL Express rejected the credential (%s) — Express "
                "tracking is disabled until this integration ships an "
                "updated one. Existing Express parcels keep showing their "
                "last known data.",
                err,
            )
            return
        except DHLApiError as err:
            _LOGGER.warning("DHL Express fetch failed for %s: %s", code, err)
            # A failed request still reached the backend and counts towards
            # its throttle. Without spending, the code stayed first in the
            # queue and was retried on every poll, outside the budget.
            self._record_express_attempt(code)
            return

        self._record_express_attempt(code)
        self._consecutive_failures = 0
        self._standdown_until_utc = None
        if payload is not None:
            self._raw_cache[code] = {**payload, BACKEND_KEY: "express"}

    def _store_answer(self, code: str, backend: str, raw: dict) -> None:
        self._sources.setdefault(code, {})[backend] = raw
        if self._backend_of(code) is None:
            # Ownership only; the published parcel picks its backend itself.
            self._raw_cache[code] = {**raw, BACKEND_KEY: backend}

    def _asks(self, code: str, backend: str, shape: str, accepts) -> bool:
        known = self._sources.get(code, {})
        if backend in known:
            return True
        if self._backend_of(code) == BACKEND_EXPRESS or code in self._delivered_codes:
            return False
        if known and self._status_by_code.get(code) not in _STILL_SEARCHING:
            # Moving somewhere already: the backends that answered are the ones.
            return False
        return accepts(code, shape)

    async def _async_run_keyless_round(
        self, codes: list[str], shapes: dict[str, str]
    ) -> None:
        """Ask every keyless backend at once; a failing one costs only its own answers."""
        jobs = []
        for backend, label, accepts, fetch in _KEYLESS_CHAIN:
            if backend == BACKEND_PAKET and self._paket_unreachable:
                continue
            batch = [c for c in codes if self._asks(c, backend, shapes[c], accepts)]
            if batch:
                jobs.append((backend, label, batch, fetch(self._client, batch)))
        answers = await asyncio.gather(
            *(job for *_, job in jobs), return_exceptions=True
        )
        for (backend, label, batch, _), answer in zip(jobs, answers, strict=True):
            if isinstance(answer, DHLApiError):
                self._warn_round_failure(backend, label, answer)
                continue
            if isinstance(answer, BaseException):
                raise answer
            for code, raw in answer.items():
                if code in batch:
                    self._store_answer(code, backend, raw)

    def _warn_round_failure(self, backend: str, label: str, err: DHLApiError) -> None:
        if not isinstance(err, DHLPaketUnreachableError):
            _LOGGER.warning("%s request failed: %s", label, err)
            return
        self._paket_unreachable = True
        _LOGGER.warning(
            "DHL Paket (Germany) could not be reached (%s) and is skipped "
            "until Home Assistant restarts. Its parcels can also be tracked "
            "with the API Tracking setup.",
            err,
        )

    def _warn_not_found(self, codes: list[str], shapes: dict[str, str]) -> None:
        """Warn once per code that no backend knows after a full lookup."""
        for code in codes:
            if code in self._warned_not_found or code in self._sources:
                continue
            if self._backend_of(code) is not None:
                continue
            if (
                shapes[code] in (BACKEND_EXPRESS, BACKEND_UNKNOWN)
                and code not in self._attempted_codes
                and not self._express_disabled
            ):
                # Still waiting for its turn on the Express backend.
                continue
            self._warned_not_found.add(code)
            _LOGGER.warning(
                "DHL tracking code %s was not found on any DHL tracking "
                "backend. A new label can take a while to appear; if it stays "
                "like this, check the code.",
                code,
            )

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

    def _publish_one(self, code: str, shape: str, include_history: bool) -> dict:
        sources = self._sources.get(code)
        if not sources:
            raw = self._raw_cache.get(code) or _placeholder_raw(code, shape)
            return normalize_parcel(raw, include_history=include_history)
        answers = [
            (
                backend,
                normalize_parcel(
                    {**sources[backend], BACKEND_KEY: backend}, include_history=True
                ),
            )
            for backend in _KEYLESS_BACKENDS
            if backend in sources
        ]
        backend, parcel = merge_parcels(answers, include_history=include_history)
        self._raw_cache[code] = {**sources[backend], BACKEND_KEY: backend}
        return parcel

    async def _async_update_data(self) -> list[dict]:
        try:
            return await self._async_poll()
        except Exception:
            # The base class keeps the last interval after a failure, which
            # after an overnight poll is the whole quiet window.
            self._schedule((self.data or []) + self.outgoing)
            raise

    async def _async_poll(self) -> list[dict]:
        codes = self._tracked_codes()
        tracked = set(codes)
        self._raw_cache = {c: r for c, r in self._raw_cache.items() if c in tracked}
        self._sources = {c: s for c, s in self._sources.items() if c in tracked}
        self._delivered_codes &= tracked
        self._attempted_codes &= tracked
        self._fallback_misses &= tracked
        self._warned_not_found &= tracked
        self._status_by_code = {
            c: s for c, s in self._status_by_code.items() if c in tracked
        }
        self._last_fetch_by_code = {
            c: t for c, t in self._last_fetch_by_code.items() if c in tracked
        }

        shapes = {code: classify_shape(code) for code in codes}
        express_codes = [c for c in codes if shapes[c] == BACKEND_EXPRESS]
        unknown_codes = [c for c in codes if shapes[c] == BACKEND_UNKNOWN]

        await self._async_run_keyless_round(codes, shapes)

        # A code that matched no known barcode family and no keyless backend
        # could resolve gets the Express backend too, sharing its queue with
        # the confidently Express-shaped codes. A barcode-shaped code never
        # does: Express has never resolved one, and its budget is scarce.
        unresolved_unknown = [
            c for c in unknown_codes if self._backend_of(c) in (None, BACKEND_EXPRESS)
        ]
        express_candidates = [
            c
            for c in express_codes + unresolved_unknown
            if c not in self._delivered_codes and c not in self._sources
        ]

        if len(express_candidates) > DHL_EXPRESS_TRACKED_CODE_SOFT_LIMIT:
            if not self._warned_soft_limit:
                self._warned_soft_limit = True
                _LOGGER.warning(
                    "DHL is tracking %s Express-routed parcel(s), and this "
                    "backend allows roughly one request per %.0f minutes. "
                    "Each will only refresh about every %.0f hours until "
                    "some are delivered or removed.",
                    len(express_candidates),
                    DHL_EXPRESS_REQUEST_BUDGET_REFILL_SECONDS / 60,
                    len(express_candidates)
                    * DHL_EXPRESS_REQUEST_BUDGET_REFILL_SECONDS
                    / 3600,
                )
        else:
            self._warned_soft_limit = False

        if (
            express_candidates
            and not self._express_disabled
            and not self._standing_down()
            and self._budget.available() >= 1
        ):
            queue = self._express_queue(express_candidates)
            await self._async_fetch_one_express(queue[0])
        elif self._express_disabled or self._standing_down():
            # Express is out of action, so it cannot tell a fallback's code
            # apart; give the fallbacks one code that has no record yet.
            untried = [
                c
                for c in self._express_queue(express_candidates)
                if c not in self._raw_cache and c not in self._fallback_misses
            ]
            if untried:
                await self._async_try_fallbacks(untried[0])

        self._warn_not_found(codes, shapes)

        include_history = self._include_history
        normalized = [
            self._publish_one(code, shapes[code], include_history) for code in codes
        ]
        raws = [(code, self._raw_cache.get(code)) for code in codes]
        locale = tracking_page_locale(self.hass)
        for (code, _), parcel in zip(raws, normalized, strict=True):
            if not parcel.get("barcode"):
                parcel["barcode"] = code
            if self._backend_of(code) not in (BACKEND_PAKET, BACKEND_ECOMMERCE_UK):
                # dhl.de's own page shows a German parcel without a click, and
                # dhl.com does not know a DHL eCommerce UK shipment at all.
                parcel["url"] = tracking_page_url(code, locale)
            if code not in self._raw_cache:
                # Nothing from DHL yet; the placeholder is not a DHL record.
                parcel["raw"] = {}

        by_code = list(zip(codes, normalized, strict=True))
        self._apply_contents(by_code)
        self._remember_codes(by_code)
        self._delivered_codes = {
            code
            for (code, _), parcel in zip(raws, normalized, strict=True)
            if parcel["delivered"]
        }
        self._status_by_code = {
            code: parcel["status"]
            for (code, _), parcel in zip(raws, normalized, strict=True)
        }

        outgoing_codes = {
            item[CONF_TRACKING_CODE]
            for item in self.config_entry.options.get(CONF_PARCELS, [])
            if item.get(CONF_TRACKING_CODE)
            and tracked_direction(item) == DIRECTION_OUTGOING
        }
        received = [
            parcel
            for (code, _), parcel in zip(raws, normalized, strict=True)
            if code not in outgoing_codes
        ]
        sent = [
            parcel
            for (code, _), parcel in zip(raws, normalized, strict=True)
            if code in outgoing_codes
        ]

        active = [p for p in received if not p["delivered"]]
        delivered = [p for p in received if p["delivered"]]

        delivered_sorted = sort_parcels_by_ts(
            delivered, "delivered_at", descending=True
        )
        self.delivered = apply_delivered_filter(delivered_sorted, self.config_entry)
        normalized_active = sort_parcels_by_ts(active, "planned_from")

        # Events and remembered state cover every parcel; the retention option
        # only limits what the delivered sensor shows.
        incoming = normalized_active + delivered_sorted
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

        delivered_outgoing_sorted = sort_parcels_by_ts(
            [p for p in sent if p["delivered"]], "delivered_at", descending=True
        )
        self.delivered_outgoing = apply_delivered_filter(
            delivered_outgoing_sorted, self.config_entry
        )
        self.outgoing = sort_parcels_by_ts(
            [p for p in sent if not p["delivered"]], "planned_from"
        )
        outgoing = self.outgoing + delivered_outgoing_sorted
        self._fire_outgoing_change_events(outgoing)
        self._known_outgoing_state = {
            parcel["barcode"]: (parcel["status"], parcel["delivered"])
            for parcel in outgoing
            if parcel.get("barcode")
        }

        self.last_success_time = datetime.now(UTC)
        self._schedule(normalized_active + self.outgoing)
        self._persist_cache()
        return normalized_active

    def _schedule(self, active_parcels: list[dict]) -> None:
        """Set ``update_interval``, letting an Express stand-down outrank it.

        The gateway is unthrottled and drives the normal cadence
        (``compute_poll_interval``, reused from the account source); the
        Express budget only ever gates *whether* this cycle spent its one
        Express request, never the interval — except when a stand-down is
        active and longer than the normal cadence would wait anyway.
        """
        base = compute_poll_interval(self.config_entry.entry_id, active_parcels)
        standdown_left = (
            self._standdown_until_utc - time.time()
            if self._standdown_until_utc
            else 0.0
        )
        if standdown_left > base.total_seconds():
            self.update_interval = timedelta(seconds=standdown_left)
        else:
            self.update_interval = base

    def _fire_outgoing_change_events(self, parcels: list[dict]) -> None:
        """Fire status/delivered events for outgoing parcels.

        Identical contract to the account coordinator's outgoing events.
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
            if parcel["delivered"] and not old_delivered:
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

        Identical contract to the account coordinator's — see its docstring.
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
