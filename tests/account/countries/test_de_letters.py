"""Tests for Germany's letter announcements (Briefankündigung)."""

from datetime import date
import hashlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import pytest

from custom_components.dhl.account.client import DHLApiClient
from custom_components.dhl.account.countries.de import async_get_letters_envelope
from custom_components.dhl.account.countries.de.letters import (
    DHLLetterImageGoneError,
    LetterGrant,
    async_download_photo,
    async_redeem_grant,
    decrypt_photo,
    image_content_type,
    letter_id_from_url,
    parse_grant,
    parse_letters,
    public_letter_id,
)
from custom_components.dhl.account.countries.de.session import (
    DHLDeAuthError,
    DHLDeSession,
    DHLDeSessionError,
)
from custom_components.dhl.const import DHL_DE_LETTERS_URL, DHLApiError, DHLAuthError

HOST = "https://briefankuendigung.enplify.dhl.de/pdapp-web"
TODAY = date(2026, 12, 26)
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
# Taken before conftest's autouse fixture replaces it for every test.
_REAL_GET_LETTERS = DHLApiClient.async_get_letters


def _advice(photo_id: str, **extra) -> dict:
    return {
        "image_url": f"{HOST}/image/v1.0/{photo_id}?version=1",
        "thumbnail_url": f"{HOST}/image/v1.0/{photo_id}?width=621&version=1",
        "campaign_url": None,
        "campaign_link_text": None,
        **extra,
    }


def payload(current=None, old=None, state="ACTIVE") -> dict:
    """The shape captured on a real account on a day without letters (issue #57)."""
    return {
        "delayText": None,
        "staticInfo": {"info": "Die folgenden Sendungen werden Ihnen ..."},
        "currentAdvice": current if current is not None else [],
        "oldAdvices": old
        if old is not None
        else [{"date": "23.12.2026", "advices": [_advice("UUID1")]}],
        "accessTokenUrl": f"{HOST}/access-tokens",
        "grantToken": "grant",
        "basicAuth": "",
        "serviceState": {"contractState": state, "recognitionDegree": 3},
    }


def _encrypt(photo_id: str, data: bytes) -> bytes:
    digest = hashlib.sha512(photo_id.encode()).digest()
    return AESGCM(digest[:32]).encrypt(digest[32:44], data, digest[44:56])


def test_captured_day_without_letters():
    snapshot = parse_letters(payload(), TODAY)

    assert snapshot.active
    assert snapshot.letters == [
        {
            "id": public_letter_id("UUID1"),
            "date": "2026-12-23",
            "current": False,
            "campaign_url": None,
            "campaign_link_text": None,
        }
    ]
    assert parse_grant(payload()) == LetterGrant("grant", f"{HOST}/access-tokens")


def test_the_photo_id_is_never_published():
    snapshot = parse_letters(payload(), TODAY)
    assert "UUID1" not in repr(snapshot.letters)
    assert snapshot.image_urls == {
        public_letter_id("UUID1"): f"{HOST}/image/v1.0/UUID1?version=1"
    }


def test_flat_current_letters_come_first_and_take_today(caplog):
    with caplog.at_level(logging.WARNING):
        snapshot = parse_letters(payload(current=[_advice("A"), _advice("B")]), TODAY)

    assert [(letter["date"], letter["current"]) for letter in snapshot.letters] == [
        ("2026-12-26", True),
        ("2026-12-26", True),
        ("2026-12-23", False),
    ]
    assert "currentAdvice keys" in caplog.text


def test_grouped_current_letters_keep_their_date(caplog):
    current = [{"date": "27.12.2026", "advices": [_advice("A")]}]
    snapshot = parse_letters(payload(current=current), TODAY)
    assert snapshot.letters[0]["date"] == "2026-12-27"
    assert snapshot.letters[0]["current"] is True
    assert "currentAdvice" not in caplog.text


def test_past_days_are_newest_first_and_deduplicated():
    old = [
        {"date": "20.12.2026", "advices": [_advice("A")]},
        {"date": "23.12.2026", "advices": [_advice("B"), _advice("A")]},
        {"date": "nonsense", "advices": [_advice("C"), "junk"]},
        "junk",
    ]
    snapshot = parse_letters(payload(old=old), TODAY)
    assert [letter["date"] for letter in snapshot.letters] == [
        "2026-12-23",
        "2026-12-23",
        None,
    ]


def test_an_advice_without_a_photo_is_skipped():
    old = [{"date": "23.12.2026", "advices": [{"campaign_url": None}]}]
    assert parse_letters(payload(old=old), TODAY).letters == []


def test_an_unseen_state_shows_no_letters_and_warns_once(caplog):
    with caplog.at_level(logging.WARNING):
        snapshot = parse_letters(payload(state="INACTIVE"), TODAY)
        parse_letters(payload(state="INACTIVE"), TODAY)
    assert not snapshot.active
    assert caplog.text.count("contractState='INACTIVE'") == 1


def test_an_account_without_the_service_shows_no_letters_and_stays_silent(caplog):
    with caplog.at_level(logging.WARNING):
        snapshot = parse_letters(payload(old=[], state="NONEXISTENT"), TODAY)
    assert not snapshot.active
    assert snapshot.letters == []
    assert "contractState" not in caplog.text


def test_a_missing_state_is_not_active():
    body = payload()
    del body["serviceState"]
    assert not parse_letters(body, TODAY).active


def test_an_unseen_advice_field_warns_once(caplog):
    with caplog.at_level(logging.WARNING):
        parse_letters(
            payload(
                old=[
                    {
                        "date": "1.1.2027",
                        "advices": [_advice("A", sender="x"), _advice("B", sender="y")],
                    }
                ]
            ),
            TODAY,
        )
    assert caplog.text.count("key=sender") == 1


def test_a_foreign_host_gets_no_photo_and_no_grant(caplog):
    body = payload(
        old=[
            {
                "date": "23.12.2026",
                "advices": [{"image_url": "https://example.com/image/v1.0/UUID9"}],
            }
        ]
    )
    body["accessTokenUrl"] = "https://example.com/access-tokens"
    with caplog.at_level(logging.WARNING):
        snapshot = parse_letters(body, TODAY)
    assert len(snapshot.letters) == 1
    assert snapshot.image_urls == {}
    with pytest.raises(DHLApiError, match="no usable grant"):
        parse_grant(body)
    assert caplog.text.count("host other than") == 1


def test_letter_id_from_url():
    assert letter_id_from_url(f"{HOST}/image/v1.0/abc-def?width=621") == "abc-def"
    assert letter_id_from_url("https://x/") is None


def test_decrypt_round_trip():
    url = f"{HOST}/image/v1.0/UUID1?version=1"
    assert decrypt_photo(url, _encrypt("UUID1", JPEG)) == JPEG


def test_decrypt_passes_a_plain_image_through():
    assert decrypt_photo(f"{HOST}/image/v1.0/UUID1", JPEG) == JPEG


def test_decrypt_failure_is_an_api_error():
    with pytest.raises(DHLApiError):
        decrypt_photo(f"{HOST}/image/v1.0/UUID1", b"not encrypted at all")


def test_image_content_type():
    assert image_content_type(JPEG) == "image/jpeg"
    assert image_content_type(b"\x89PNG\r\n\x1a\nxxxx") == "image/png"
    assert image_content_type(b"RIFF\x00\x00\x00\x00WEBPxxxx") == "image/webp"
    assert image_content_type(b"nothing") is None


# ---------------------------------------------------------------------------
# transport
# ---------------------------------------------------------------------------


def _ctx(status: int, body=None, data: bytes = b"") -> MagicMock:
    response = MagicMock()
    response.status = status
    response.json = AsyncMock(return_value=body)
    response.read = AsyncMock(return_value=data)
    response.headers = {}
    response.content_type = "application/json"
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=response)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


async def test_letters_envelope_uses_the_dhli_cookie():
    session = MagicMock()
    session.get = MagicMock(return_value=_ctx(200, payload()))
    de_session = MagicMock(spec=DHLDeSession)
    de_session.async_get_id_token = AsyncMock(return_value="id-token")

    assert await async_get_letters_envelope(session, de_session) == payload()
    call = session.get.call_args
    assert call.args[0] == DHL_DE_LETTERS_URL
    assert call.kwargs["params"] == {"width": "414"}
    assert call.kwargs["cookies"] == {"dhli": "id-token"}


async def test_client_letters_only_in_germany():
    assert await _REAL_GET_LETTERS(DHLApiClient(MagicMock(), country="PL")) is None


async def test_client_fetches_letters_in_germany():
    session = MagicMock()
    session.get = MagicMock(return_value=_ctx(200, payload()))
    de_session = MagicMock(spec=DHLDeSession)
    de_session.async_get_id_token = AsyncMock(return_value="id-token")
    client = DHLApiClient(session, country="DE", de_session=de_session)
    assert await _REAL_GET_LETTERS(client) == payload()


URL = f"{HOST}/image/v1.0/UUID1?version=1"


def _photo_client(*gets: MagicMock) -> tuple[DHLApiClient, MagicMock]:
    session = MagicMock()
    session.get = MagicMock(side_effect=list(gets))
    session.post = MagicMock(return_value=_ctx(200))
    de_session = MagicMock(spec=DHLDeSession)
    de_session.async_get_id_token = AsyncMock(return_value="id-token")
    client = DHLApiClient(session, country="DE", de_session=de_session)
    client.async_get_letters = AsyncMock(return_value=payload())
    return client, session


@pytest.fixture
def clock(monkeypatch):
    """The client's monotonic clock, in a one-item list."""
    now = [1000.0]
    monkeypatch.setattr(
        "custom_components.dhl.account.client.time",
        SimpleNamespace(monotonic=lambda: now[0]),
    )
    return now


async def test_photo_redeems_a_new_grant_once():
    encrypted = _encrypt("UUID1", JPEG)
    client, session = _photo_client(
        _ctx(200, data=encrypted), _ctx(200, data=encrypted)
    )

    assert await client.async_get_letter_photo(URL) == JPEG
    assert await client.async_get_letter_photo(URL) == JPEG
    session.post.assert_called_once()
    assert session.post.call_args.kwargs["json"] == {"grant_token": "grant"}


async def test_the_photo_host_gets_the_login_cookie():
    client, session = _photo_client(_ctx(200, data=_encrypt("UUID1", JPEG)))
    await client.async_get_letter_photo(URL)
    assert session.post.call_args.kwargs["cookies"] == {"dhli": "id-token"}
    assert session.get.call_args.kwargs["cookies"] == {"dhli": "id-token"}


@pytest.mark.parametrize(
    "base",
    [
        "https://example.com",
        "http://briefankuendigung.enplify.dhl.de",
        "https://briefankuendigung.enplify.dhl.de.example.com",
    ],
)
async def test_no_other_host_gets_the_login_cookie(base):
    session = MagicMock()
    session.post = MagicMock(return_value=_ctx(200))
    session.get = MagicMock(return_value=_ctx(200, data=JPEG))
    await async_redeem_grant(
        session, LetterGrant("grant", f"{base}/access-tokens"), "id-token"
    )
    await async_download_photo(session, f"{base}/image/v1.0/UUID1", "id-token")
    assert session.post.call_args.kwargs["cookies"] == {}
    assert session.get.call_args.kwargs["cookies"] == {}


async def test_a_photo_without_a_valid_login_asks_the_host_nothing():
    client, session = _photo_client()
    client._de_session.async_get_id_token.side_effect = DHLDeAuthError("x")
    with pytest.raises(DHLAuthError):
        await client.async_get_letter_photo(URL)
    session.post.assert_not_called()
    session.get.assert_not_called()


async def test_photo_redeems_a_fresh_grant_after_a_rejection(clock):
    encrypted = _encrypt("UUID1", JPEG)
    client, session = _photo_client(
        _ctx(200, data=encrypted), _ctx(401), _ctx(200, data=encrypted)
    )
    assert await client.async_get_letter_photo(URL) == JPEG

    clock[0] += 3600
    client.async_get_letters.return_value = {**payload(), "grantToken": "newer"}
    assert await client.async_get_letter_photo(URL) == JPEG
    assert [call.kwargs["json"] for call in session.post.call_args_list] == [
        {"grant_token": "grant"},
        {"grant_token": "newer"},
    ]


async def test_a_failing_grant_is_not_asked_for_on_every_view(clock):
    client, session = _photo_client(_ctx(200, data=_encrypt("UUID1", JPEG)))
    session.post = MagicMock(return_value=_ctx(401))
    for _ in range(3):
        with pytest.raises(DHLApiError, match="token HTTP 401"):
            await client.async_get_letter_photo(URL)
    session.post.assert_called_once()
    client.async_get_letters.assert_awaited_once()
    session.get.assert_not_called()

    clock[0] += 61
    session.post = MagicMock(return_value=_ctx(204))
    assert await client.async_get_letter_photo(URL) == JPEG


async def test_a_list_without_a_grant_fetches_no_photo():
    client, session = _photo_client()
    client.async_get_letters.return_value = {**payload(), "grantToken": None}
    with pytest.raises(DHLApiError, match="no usable grant"):
        await client.async_get_letter_photo(URL)
    session.post.assert_not_called()
    session.get.assert_not_called()


async def test_photo_gone_and_failed():
    client, _ = _photo_client(_ctx(404), _ctx(500))
    with pytest.raises(DHLLetterImageGoneError):
        await client.async_get_letter_photo(URL)
    with pytest.raises(DHLApiError):
        await client.async_get_letter_photo(URL)


async def test_letters_envelope_never_refreshes_on_a_401():
    session = MagicMock()
    session.get = MagicMock(return_value=_ctx(401))
    de_session = MagicMock(spec=DHLDeSession)
    de_session.async_get_id_token = AsyncMock(return_value="id-token")
    de_session.async_handle_unauthorized = AsyncMock()

    with pytest.raises(DHLApiError, match="letters HTTP 401"):
        await async_get_letters_envelope(session, de_session)
    de_session.async_handle_unauthorized.assert_not_awaited()
    assert session.get.call_args.kwargs["allow_redirects"] is False


async def test_letters_envelope_logs_no_body(caplog):
    session = MagicMock()
    secret_list = [{"grantToken": "SECRET", "image_url": f"{HOST}/image/v1.0/KEY"}]
    session.get = MagicMock(return_value=_ctx(200, secret_list))
    de_session = MagicMock(spec=DHLDeSession)
    de_session.async_get_id_token = AsyncMock(return_value="id-token")

    for _ in range(2):
        with pytest.raises(DHLApiError):
            await async_get_letters_envelope(session, de_session)
    assert caplog.text.count("without a JSON object") == 1
    assert "SECRET" not in caplog.text
    assert "KEY" not in caplog.text


async def test_letters_envelope_maps_session_errors():
    de_session = MagicMock(spec=DHLDeSession)
    de_session.async_get_id_token = AsyncMock(side_effect=DHLDeAuthError("x"))
    with pytest.raises(DHLAuthError):
        await async_get_letters_envelope(MagicMock(), de_session)
    de_session.async_get_id_token = AsyncMock(side_effect=DHLDeSessionError("x"))
    with pytest.raises(DHLApiError):
        await async_get_letters_envelope(MagicMock(), de_session)


async def test_letters_envelope_unreadable_json():
    session = MagicMock()
    ctx = _ctx(200)
    ctx.__aenter__.return_value.json = AsyncMock(side_effect=ValueError)
    session.get = MagicMock(return_value=ctx)
    de_session = MagicMock(spec=DHLDeSession)
    de_session.async_get_id_token = AsyncMock(return_value="id-token")
    with pytest.raises(DHLApiError):
        await async_get_letters_envelope(session, de_session)


def test_a_filled_basic_auth_warns_once(caplog):
    body = payload()
    body["basicAuth"] = "SECRET"
    with caplog.at_level(logging.WARNING):
        parse_letters(body, TODAY)
        parse_letters(body, TODAY)
    assert caplog.text.count("basicAuth") == 1
    assert "SECRET" not in caplog.text


async def test_the_grant_answer_is_described_without_values():
    client, session = _photo_client(_ctx(200, data=_encrypt("UUID1", JPEG)))
    answer = _ctx(200, {"accessToken": "SECRET"})
    answer.__aenter__.return_value.headers = {"set-cookie": "x"}
    answer.__aenter__.return_value.content_type = "application/json"
    session.post = MagicMock(return_value=answer)

    await client.async_get_letter_photo(URL)
    assert client.last_grant_answer == (
        "token HTTP 200, content-type=application/json, "
        "keys=['accessToken'], set-cookie=True"
    )
    assert session.post.call_args.kwargs["allow_redirects"] is False


async def test_a_photo_failure_carries_the_grant_answer():
    client, session = _photo_client(_ctx(401), _ctx(401))
    answer = _ctx(200, None)
    answer.__aenter__.return_value.headers = {}
    answer.__aenter__.return_value.content_type = "text/html"
    answer.__aenter__.return_value.json = AsyncMock(side_effect=ValueError)
    session.post = MagicMock(return_value=answer)
    with pytest.raises(DHLApiError, match="set-cookie=False"):
        await client.async_get_letter_photo(URL)


async def test_a_rejected_grant_is_remembered():
    client, session = _photo_client()
    answer = _ctx(403, None)
    answer.__aenter__.return_value.headers = {}
    answer.__aenter__.return_value.content_type = "text/html"
    session.post = MagicMock(return_value=answer)
    with pytest.raises(DHLApiError, match="token HTTP 403"):
        await client.async_get_letter_photo(URL)
    assert "token HTTP 403" in client.last_grant_answer
