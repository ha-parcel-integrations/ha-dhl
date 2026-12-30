"""DHL Germany: Deutsche Post's letter announcement (Briefankündigung).

A letter is a photo of the envelope and a date, nothing else: no tracking
number, no status, no sender field. It never becomes a canonical parcel.

``currentAdvice`` and ``oldAdvices`` are both grouped by date (issues #57 and
#65). Another shape, or a photo that cannot be fetched, warns once.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import hashlib
import logging
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ....const import (
    DHL_DE_COOKIE_NAME,
    DHL_DE_LETTERS_ACTIVE,
    DHL_DE_LETTERS_IMAGE_HOST,
    DHL_DE_LETTERS_NOT_SIGNED_UP,
    DHL_DE_REQUEST_TIMEOUT_SECONDS,
    DHL_DE_TRACKING_HEADERS,
    NEW_ISSUE_URL,
    DHLApiError,
)

_LOGGER = logging.getLogger(__name__)

_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=DHL_DE_REQUEST_TIMEOUT_SECONDS)
_IMAGE_HEADERS = {
    "accept": "*/*",
    "user-agent": DHL_DE_TRACKING_HEADERS["user-agent"],
}
_KNOWN_ADVICE_KEYS = frozenset(
    {"image_url", "thumbnail_url", "campaign_url", "campaign_link_text"}
)

_ADVICE_GROUP_KEYS = frozenset({"advices", "date"})
_KNOWN_CONTRACT_STATES = frozenset(
    {DHL_DE_LETTERS_ACTIVE, DHL_DE_LETTERS_NOT_SIGNED_UP}
)

_current_shape_logged = False
_contract_states_logged: set[str] = set()
_advice_keys_logged: set[str] = set()
_foreign_host_logged = False
_basic_auth_logged = False
_image_problem_logged: set[str] = set()


class DHLLetterImageGoneError(DHLApiError):
    """DHL no longer serves this letter's photo."""


@dataclass(frozen=True)
class LetterGrant:
    """The grant token an announcement list carries, and where to redeem it."""

    token: str
    url: str


@dataclass
class LettersSnapshot:
    """One parsed announcement list."""

    contract_state: str | None
    letters: list[dict]
    image_urls: dict[str, str]

    @property
    def active(self) -> bool:
        """Whether the account has the letter announcement switched on."""
        return self.contract_state == DHL_DE_LETTERS_ACTIVE


def _is_image_host(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.hostname == DHL_DE_LETTERS_IMAGE_HOST


def _photo_host_cookies(url: str, id_token: str) -> dict[str, str]:
    """The login cookie, for DHL's own photo host and nowhere else."""
    return {DHL_DE_COOKIE_NAME: id_token} if _is_image_host(url) else {}


def _warn_foreign_host_once() -> None:
    global _foreign_host_logged  # noqa: PLW0603 - one-shot warning flag, reset by tests
    if _foreign_host_logged:
        return
    _foreign_host_logged = True
    _LOGGER.warning(
        "DHL Germany's letter announcement pointed to a host other than %s, "
        "so its envelope photos are not fetched. Open an issue: %s",
        DHL_DE_LETTERS_IMAGE_HOST,
        NEW_ISSUE_URL,
    )


def _warn_basic_auth_once() -> None:
    global _basic_auth_logged  # noqa: PLW0603 - one-shot warning flag, reset by tests
    if _basic_auth_logged:
        return
    _basic_auth_logged = True
    _LOGGER.warning(
        "DHL Germany's letter announcement filled its basicAuth field, which "
        "has only been seen empty. If the envelope photos do not show, open "
        "an issue: %s",
        NEW_ISSUE_URL,
    )


def letter_id_from_url(url: str) -> str | None:
    """The id at the end of an envelope photo's URL, before the query."""
    segment = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    return segment or None


def public_letter_id(photo_id: str) -> str:
    """A stable id for a letter that reveals nothing of its photo's key."""
    return hashlib.sha256(photo_id.encode()).hexdigest()[:16]


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip(), "%d.%m.%Y").date()
    except ValueError:
        return None


def _warn_contract_state(value: Any) -> None:
    key = repr(value)
    if key in _contract_states_logged or (
        isinstance(value, str) and value in _KNOWN_CONTRACT_STATES
    ):
        return
    _contract_states_logged.add(key)
    _LOGGER.warning(
        "DHL Germany reported a letter announcement state not seen yet, so "
        "no letters are shown. If you use Briefankündigung, open an issue and "
        "paste this line: %s\n  contractState=%s",
        NEW_ISSUE_URL,
        key,
    )


def _warn_current_shape_once(items: list[Any]) -> None:
    global _current_shape_logged  # noqa: PLW0603 - one-shot warning flag, reset by tests
    if _current_shape_logged:
        return
    _current_shape_logged = True
    shapes = sorted(
        {
            ",".join(sorted(item)) if isinstance(item, dict) else type(item).__name__
            for item in items
        }
    )
    _LOGGER.warning(
        "DHL Germany announced letters in a form not seen yet. If the letters "
        "sensor looks wrong, open an issue and paste this line: %s\n"
        "  currentAdvice keys=%s",
        NEW_ISSUE_URL,
        shapes,
    )


def _warn_advice_keys(advice: dict) -> None:
    for key in sorted(set(advice) - _KNOWN_ADVICE_KEYS - _advice_keys_logged):
        _advice_keys_logged.add(key)
        _LOGGER.warning(
            "DHL Germany's letter announcement carries a field not seen yet. "
            "Open an issue and paste this line: %s\n  key=%s",
            NEW_ISSUE_URL,
            key,
        )


def _groups(items: Any, default_day: date | None) -> list[tuple[date | None, dict]]:
    """Flatten a list of advices, flat or grouped by ``date``, to (day, advice)."""
    if not isinstance(items, list):
        return []
    found: list[tuple[date | None, dict]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("advices"), list):
            day = _parse_date(item.get("date")) or default_day
            found.extend(
                (day, advice) for advice in item["advices"] if isinstance(advice, dict)
            )
        else:
            found.append((default_day, item))
    return found


def parse_letters(payload: dict[str, Any], today: date) -> LettersSnapshot:
    """Read the announcement list: upcoming letters first, then past ones.

    ``currentAdvice`` is what is still on its way; ``oldAdvices`` the past
    days. The photo's key is derived from the id in its URL, so neither is
    published: a letter's ``id`` is a hash of it.
    """
    state = payload.get("serviceState")
    contract_state = state.get("contractState") if isinstance(state, dict) else None
    _warn_contract_state(contract_state)

    current_items = payload.get("currentAdvice")
    if isinstance(current_items, list) and any(
        not isinstance(item, dict) or item.keys() != _ADVICE_GROUP_KEYS
        for item in current_items
    ):
        _warn_current_shape_once(current_items)

    letters: list[dict] = []
    image_urls: dict[str, str] = {}
    seen: set[str] = set()
    for current, entries in (
        (True, _groups(current_items, today)),
        (False, _groups(payload.get("oldAdvices"), None)),
    ):
        ordered = sorted(
            entries, key=lambda pair: pair[0] or date.min, reverse=not current
        )
        for day, advice in ordered:
            _warn_advice_keys(advice)
            url = advice.get("image_url") or advice.get("thumbnail_url")
            if not isinstance(url, str) or not url:
                continue
            photo_id = letter_id_from_url(url)
            if not photo_id:
                continue
            letter_id = public_letter_id(photo_id)
            if letter_id in seen:
                continue
            seen.add(letter_id)
            if _is_image_host(url):
                image_urls[letter_id] = url
            else:
                _warn_foreign_host_once()
            letters.append(
                {
                    "id": letter_id,
                    "date": day.isoformat() if day else None,
                    "current": current,
                    "campaign_url": advice.get("campaign_url"),
                    "campaign_link_text": advice.get("campaign_link_text"),
                }
            )

    if payload.get("basicAuth"):
        _warn_basic_auth_once()

    return LettersSnapshot(contract_state, letters, image_urls)


def parse_grant(payload: dict[str, Any]) -> LetterGrant:
    """The grant token of an announcement list; raises without one for the photo host."""
    token = payload.get("grantToken")
    token_url = payload.get("accessTokenUrl")
    if (
        isinstance(token, str)
        and token
        and isinstance(token_url, str)
        and _is_image_host(token_url)
    ):
        return LetterGrant(token, token_url)
    if token and token_url:
        _warn_foreign_host_once()
    raise DHLApiError("letters: no usable grant token")


async def async_redeem_grant(
    session: aiohttp.ClientSession, grant: LetterGrant, id_token: str
) -> str:
    """Trade the grant token for the cookie the photo host asks for.

    Returns a description of the answer without any value in it (status,
    content type, JSON key names, whether a cookie came back), so a photo
    failure can say what the host really wants.
    """
    async with session.post(
        grant.url,
        json={"grant_token": grant.token},
        cookies=_photo_host_cookies(grant.url, id_token),
        headers={**_IMAGE_HEADERS, "content-type": "application/json"},
        timeout=_REQUEST_TIMEOUT,
        allow_redirects=False,
    ) as response:
        try:
            body = await response.json(content_type=None)
        except (ValueError, aiohttp.ContentTypeError):
            body = None
        keys = sorted(body) if isinstance(body, dict) else type(body).__name__
        summary = (
            f"token HTTP {response.status}, content-type={response.content_type}, "
            f"keys={keys}, set-cookie={'set-cookie' in response.headers}"
        )
        if response.status >= 300:
            raise DHLApiError(summary)
        return summary


async def async_download_photo(
    session: aiohttp.ClientSession, url: str, id_token: str
) -> tuple[int, bytes]:
    """GET one encrypted envelope photo; returns ``(status, body)``."""
    async with session.get(
        url,
        cookies=_photo_host_cookies(url, id_token),
        headers=_IMAGE_HEADERS,
        timeout=_REQUEST_TIMEOUT,
        allow_redirects=False,
    ) as response:
        if response.status != 200:
            return response.status, b""
        return response.status, await response.read()


def image_content_type(data: bytes) -> str | None:
    """The image type of decrypted bytes, from their signature."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def decrypt_photo(url: str, data: bytes) -> bytes:
    """Decrypt an envelope photo with the key derived from its id.

    SHA-512 of the id: bytes 0-32 are the AES key, 32-44 the nonce and 44-56
    the associated data. A body that already is an image is passed through.
    """
    if image_content_type(data):
        return data
    letter_id = letter_id_from_url(url) or ""
    digest = hashlib.sha512(letter_id.encode()).digest()
    try:
        return AESGCM(digest[:32]).decrypt(digest[32:44], data, digest[44:56])
    except (InvalidTag, ValueError) as err:
        raise DHLApiError("letter photo could not be decrypted") from err


def warn_image_problem_once(kind: str, detail: str) -> None:
    """One WARNING per kind of photo failure: a photo is asked for on every view."""
    if kind in _image_problem_logged:
        return
    _image_problem_logged.add(kind)
    _LOGGER.warning(
        "Could not show a DHL Germany envelope photo (%s). Open an issue and "
        "paste this line: %s\n  %s",
        kind,
        NEW_ISSUE_URL,
        detail,
    )
