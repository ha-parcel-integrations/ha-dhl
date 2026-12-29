"""DHL eCommerce UK's public tracking page (track.dhlecommerce.co.uk): fetch + normalize.

The page is server-rendered HTML; there is no JSON endpoint behind it. One
GET per code returns the current headline ("Your shipment N … is out for
delivery"), the announced delivery window, the expected delivery date, the
progress steps and a table of timestamped events, newest first. An unknown
number gets the same page without the headline. ``parse_tracking_page``
reduces a page to a small JSON-safe ``raw`` dict, which is what the cache
stores and ``normalize_parcel_ecommerce_uk`` reads.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime
import html
import logging
import re
from zoneinfo import ZoneInfo

import aiohttp

from ..const import (
    DHL_ECOMMERCE_UK_CODE_LENGTH,
    DHL_ECOMMERCE_UK_HEADERS,
    DHL_ECOMMERCE_UK_MAX_PARALLEL_REQUESTS,
    DHL_ECOMMERCE_UK_PAGE_URL,
    DHL_ECOMMERCE_UK_REQUEST_TIMEOUT_SECONDS,
    DHL_ECOMMERCE_UK_URL,
    HISTORY_MAX_EVENTS,
    NEW_ISSUE_URL,
    DHLApiError,
    ParcelStatus,
)
from ..delivery_window import is_pickup, planned_for_status, planned_window

_LOGGER = logging.getLogger(__name__)

_TIMEOUT = aiohttp.ClientTimeout(total=DHL_ECOMMERCE_UK_REQUEST_TIMEOUT_SECONDS)

# Every time on the page is UK wall time.
UK_ZONE = ZoneInfo("Europe/London")

# How what follows "Your shipment <number>" starts, in a headline or an event,
# as seen on real parcels. Matched on the start, so text the page adds after
# it (such as who signed) does not change the status. Anything else is mapped
# to 'unknown' with a one-shot warning.
_PHRASES: tuple[tuple[str, ParcelStatus], ...] = (
    ("has been collected", ParcelStatus.IN_TRANSIT),
    ("is at the delivery depot", ParcelStatus.IN_TRANSIT),
    ("is out for delivery", ParcelStatus.OUT_FOR_DELIVERY),
    ("is delivered", ParcelStatus.DELIVERED),
)

# An unrecognised phrase is kept as its leading lowercase words only, at most
# this many: enough to tell wordings apart, and it stops before a name, a
# number or a date.
_KEY_MAX_WORDS = 4
_KEY_WORD_RE = re.compile(r"[a-z][a-z'-]*")

# The only part of the delivery message that is kept. The page puts other
# things in the same place, such as "Signed for by <name> on …".
_DUE_RE = re.compile(r"\bdue to be delivered\b.*", re.IGNORECASE)

# The progress bar's steps, in order; the last ``selected`` one is reached.
_DELIVERED_STEP = "Delivered"

_SHIPMENT_PREFIX = re.compile(
    r"^Your shipment\s+(\d+)\s*(?:\([^)]*\)\s*)?", re.IGNORECASE
)

_HEADLINE_RE = re.compile(
    r'id="MainContent_psTrackMyParcel_divStatus".*?<h3>(.*?)</h3>', re.DOTALL
)
_SECONDARY_RE = re.compile(
    r'id="MainContent_psTrackMyParcel_LO_02_pnlSecondaryDesc"[^>]*>(.*?)</div>',
    re.DOTALL,
)
_EXPECTED_DATE_RE = re.compile(
    r'id="MainContent_psTrackMyParcel_LO_02_pExpectedDeliveryDate"[^>]*>(.*?)</p>',
    re.DOTALL,
)
_STEP_RE = re.compile(
    r'<li id="MainContent_psTrackMyParcel_LO_02_liTrackingStatus\w+"'
    r' class="step\d+( selected)?">(.*?)</li>',
    re.DOTALL,
)
_EVENT_ROW_RE = re.compile(
    r'<tr>\s*<td nowrap="nowrap">(.*?)</td>\s*<td nowrap="nowrap">(.*?)</td>'
    r"\s*<td>(.*?)</td>\s*</tr>",
    re.DOTALL,
)
# "…due to be delivered on Wednesday 16th December 2026 between 14:31 and 15:31"
_WINDOW_RE = re.compile(
    r"on\s+\w+\s+(\d{1,2})(?:st|nd|rd|th)?\s+(\w+)\s+(\d{4})"
    r"(?:\s+between\s+(\d{1,2}:\d{2})\s+and\s+(\d{1,2}:\d{2}))?",
    re.IGNORECASE,
)
_LONG_DATE_RE = re.compile(r"(\d{1,2})(?:st|nd|rd|th)?\s+(\w+)\s+(\d{4})")

_warned: set[str] = set()


def ecommerce_uk_shaped(code: str) -> bool:
    """Whether ``code`` looks like a UK domestic shipment number."""
    return code.isdigit() and len(code) == DHL_ECOMMERCE_UK_CODE_LENGTH


def _text(fragment: str) -> str:
    """Strip tags, decode entities and collapse whitespace."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def parse_tracking_page(page: str, code: str) -> dict | None:
    """Reduce one tracking page to ``raw``, or ``None`` when it is not ``code``'s.

    The answer is only bound to the number its headline echoes back; a page
    without a headline is the "unable to find a match" page.
    """
    headline_match = _HEADLINE_RE.search(page)
    if headline_match is None:
        return None
    headline = _text(headline_match.group(1))
    echoed = _SHIPMENT_PREFIX.match(headline)
    if echoed is None or echoed.group(1) != code:
        return None
    secondary = _SECONDARY_RE.search(page)
    due = _DUE_RE.search(_text(secondary.group(1))) if secondary else None
    expected = _EXPECTED_DATE_RE.search(page)
    expected_date = _text(expected.group(1)) if expected else ""
    expected_date = expected_date.removeprefix("Expected delivery date:").strip()
    return {
        "shipment_number": code,
        "headline": _reduced(headline),
        "delivery_message": due.group(0) if due else None,
        "expected_delivery_date": expected_date or None,
        "steps_reached": [
            _text(name) for selected, name in _STEP_RE.findall(page) if selected
        ],
        # Newest first, as the page lists them.
        "events": [
            {"date": _text(day), "time": _text(at), "message": _reduced(_text(message))}
            for day, at, message in _EVENT_ROW_RE.findall(page)
        ],
    }


async def _fetch_one(session: aiohttp.ClientSession, code: str) -> dict | None:
    try:
        async with session.get(
            DHL_ECOMMERCE_UK_URL,
            params={"con": code},
            headers=DHL_ECOMMERCE_UK_HEADERS,
            timeout=_TIMEOUT,
        ) as resp:
            if resp.status == 404:
                return None
            if resp.status != 200:
                raise DHLApiError(f"HTTP {resp.status}")
            if resp.content_type != "text/html":
                raise DHLApiError(f"unexpected {resp.content_type or 'empty'} answer")
            page = await resp.text()
    except aiohttp.ClientError as err:
        raise DHLApiError(str(err)) from err
    return parse_tracking_page(page, code)


async def async_fetch_ecommerce_uk(
    session: aiohttp.ClientSession, codes: list[str]
) -> dict[str, dict]:
    """Fetch codes in parallel; return ``{code: raw}`` for the ones the page knows.

    One failing code does not cost the others their answer; only when every
    request failed is that raised.
    """
    codes = [c for c in codes if ecommerce_uk_shaped(c)]
    if not codes:
        return {}
    limit = asyncio.Semaphore(DHL_ECOMMERCE_UK_MAX_PARALLEL_REQUESTS)

    async def fetch(code: str) -> dict | None:
        async with limit:
            return await _fetch_one(session, code)

    answers = await asyncio.gather(*(fetch(c) for c in codes), return_exceptions=True)
    errors = [a for a in answers if isinstance(a, BaseException)]
    for error in errors:
        if not isinstance(error, DHLApiError):
            raise error
    if errors and len(errors) == len(codes):
        raise errors[0]
    for error in errors:
        _LOGGER.debug("DHL eCommerce UK request failed for one code: %s", error)
    return {
        code: answer
        for code, answer in zip(codes, answers, strict=True)
        if isinstance(answer, dict)
    }


def _phrase(message: str) -> str:
    """``Your shipment N (1 parcel expected) is out for delivery`` -> ``is out for delivery``."""
    return _SHIPMENT_PREFIX.sub("", message).strip()


def _known(phrase: str) -> tuple[str, ParcelStatus] | None:
    """The ``_PHRASES`` entry ``phrase`` starts with, on a word boundary."""
    lowered = phrase.lower()
    for lead, status in _PHRASES:
        if lowered == lead or (
            lowered.startswith(lead) and not lowered[len(lead)].isalnum()
        ):
            return lead, status
    return None


def _key(phrase: str) -> str:
    """A stable, name-free key for ``phrase``: the known lead, else its first lowercase words."""
    known = _known(phrase)
    if known is not None:
        return known[0]
    words: list[str] = []
    for word in phrase.split()[:_KEY_MAX_WORDS]:
        if not _KEY_WORD_RE.fullmatch(word):
            break
        words.append(word)
    return " ".join(words)


def _reduced(message: str) -> str:
    """Keep ``Your shipment N (…)`` and the phrase's key; drop the carrier's other words."""
    echoed = _SHIPMENT_PREFIX.match(message)
    lead = echoed.group(0).strip() if echoed else ""
    return " ".join(part for part in (lead, _key(_phrase(message))) if part)


def _map_phrase(phrase: str) -> ParcelStatus:
    known = _known(phrase)
    if known is not None:
        return known[1]
    key = _key(phrase)
    if key not in _warned:
        _warned.add(key)
        _LOGGER.warning(
            "DHL eCommerce UK reported an unrecognised status (starting %r) — "
            "it is mapped to 'unknown'. Please report this: %s",
            key,
            NEW_ISSUE_URL,
        )
    return ParcelStatus.UNKNOWN


def _wording(phrase: str) -> str | None:
    """``is out for delivery`` -> ``Out for delivery``; the carrier's words, trimmed."""
    for lead in ("has been ", "is "):
        if phrase.lower().startswith(lead):
            phrase = phrase[len(lead) :]
            break
    return phrase[:1].upper() + phrase[1:] if phrase else None


def _long_date(value: str) -> date | None:
    """``16th December 2026`` -> ``date(2026, 12, 16)``."""
    match = _LONG_DATE_RE.search(value or "")
    if match is None:
        return None
    try:
        return datetime.strptime(" ".join(match.groups()), "%d %B %Y").date()
    except ValueError:
        return None


def _timestamp(event: dict) -> str | None:
    day = _long_date(event.get("date") or "")
    if day is None:
        return None
    try:
        at = datetime.strptime(event.get("time") or "", "%H:%M").time()
    except ValueError:
        return None
    return datetime.combine(day, at, tzinfo=UK_ZONE).isoformat()


def _planned(raw: dict) -> tuple[str | None, str | None]:
    """The announced window, else the expected delivery date as a whole day."""
    match = _WINDOW_RE.search(raw.get("delivery_message") or "")
    if match is not None:
        day = _long_date(" ".join(match.groups()[:3]))
        if day is not None:
            start, end = match.group(4), match.group(5)
            if start and end:
                return planned_window(
                    f"{day.isoformat()}T{start}",
                    f"{day.isoformat()}T{end}",
                    zone=UK_ZONE,
                )
            return planned_window(day, None, zone=UK_ZONE)
    expected = raw.get("expected_delivery_date")
    if expected:
        try:
            day = datetime.strptime(expected, "%d/%m/%Y").date()
        except ValueError:
            return None, None
        return planned_window(day, None, zone=UK_ZONE)
    return None, None


def normalize_parcel_ecommerce_uk(raw: dict, *, include_history: bool = False) -> dict:
    """Map one DHL eCommerce UK tracking page onto the canonical parcel shape."""
    code = raw.get("shipment_number")
    events = [e for e in raw.get("events") or [] if isinstance(e, dict)]
    mapped = [
        (event, _map_phrase(_phrase(event.get("message") or ""))) for event in events
    ]

    # The headline is the page's own verdict; the newest mapped event and then
    # the progress bar back it up when its wording is new.
    headline_phrase = _phrase(raw.get("headline") or "")
    status = _map_phrase(headline_phrase) if headline_phrase else ParcelStatus.UNKNOWN
    raw_status = _wording(headline_phrase)
    if status is ParcelStatus.UNKNOWN:
        newest = next(
            ((e, s) for e, s in mapped if s is not ParcelStatus.UNKNOWN), None
        )
        if newest is not None:
            status = newest[1]
        elif _DELIVERED_STEP in (raw.get("steps_reached") or []):
            status = ParcelStatus.DELIVERED
        elif raw.get("steps_reached"):
            status = ParcelStatus.IN_TRANSIT
        elif not events:
            status = ParcelStatus.REGISTERED
    delivered = status is ParcelStatus.DELIVERED

    delivered_at = None
    if delivered:
        # Only a scan that says delivered gives the time; the bar alone has none.
        delivered_at = next(
            (_timestamp(e) for e, s in mapped if s is ParcelStatus.DELIVERED), None
        )

    planned_from, planned_to = planned_for_status(status, *_planned(raw))

    history: list[dict] | None = None
    if include_history:
        history = [
            {
                "timestamp": _timestamp(event),
                "status": None
                if event_status is ParcelStatus.UNKNOWN
                else event_status,
                "raw_status": _wording(_phrase(event.get("message") or "")),
            }
            for event, event_status in reversed(mapped[:HISTORY_MAX_EVENTS])
        ]

    return {
        "carrier": "DHL",
        "barcode": code,
        "sender": None,
        "receiver": None,
        "contents": None,
        "status": status,
        "raw_status": raw_status,
        "delivered": delivered,
        "delivered_at": delivered_at,
        "planned_from": planned_from,
        "planned_to": planned_to,
        "pickup": is_pickup(None, status, (s for _, s in mapped)),
        "pickup_point": None,
        "url": DHL_ECOMMERCE_UK_PAGE_URL.format(code=code) if code else None,
        "weight": None,
        "dimensions": None,
        "history": history,
        "raw": raw,
    }
