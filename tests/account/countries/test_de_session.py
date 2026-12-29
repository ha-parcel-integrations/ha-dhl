"""Tests for the DHL Germany OIDC session (countries/de/session.py)."""

import asyncio
import base64
from datetime import UTC, datetime, timedelta
import hashlib
import json
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import pytest

from custom_components.dhl.account.countries.de.session import (
    DHLDeAuthError,
    DHLDeSession,
    DHLDeSessionError,
    decode_id_token_claims,
    decode_id_token_subject,
    generate_nonce,
    generate_pkce,
    generate_state,
)

DISCOVERY = {
    "authorization_endpoint": "https://login.dhl.de/x/login/authorize",
    "token_endpoint": "https://login.dhl.de/x/login/token",
}


def _response(status: int, body: dict | str) -> MagicMock:
    response = AsyncMock()
    response.status = status
    text = body if isinstance(body, str) else json.dumps(body)
    response.text = AsyncMock(return_value=text)
    if isinstance(body, dict):
        response.json = AsyncMock(return_value=body)
    else:
        response.json = AsyncMock(side_effect=ValueError("not json"))
    return response


def _ctx(response) -> MagicMock:
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=response)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


def _session(
    *, discovery_status: int = 200, discovery_body: dict | None = None
) -> MagicMock:
    session = MagicMock()
    session.get = MagicMock(
        return_value=_ctx(_response(discovery_status, discovery_body or DISCOVERY))
    )
    return session


def _token_body(
    *,
    access_token: str = "access",  # noqa: S107 - fake test value
    id_token: str | None = "id",  # noqa: S107 - fake test value
    refresh_token: str | None = "refresh",  # noqa: S107 - fake test value
    expires_in: int = 1800,
) -> dict:
    body = {"access_token": access_token, "expires_in": expires_in}
    if id_token is not None:
        body["id_token"] = id_token
    if refresh_token is not None:
        body["refresh_token"] = refresh_token
    return body


def _jwt(sub: str | None, **claims) -> str:
    payload = {"sub": sub} if sub else {}
    payload.update(claims)
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=")
    return f"header.{encoded.decode()}.sig"


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------


def test_generate_pkce_matches_s256():
    verifier, challenge = generate_pkce()
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    assert challenge == expected


def test_generate_pkce_is_fresh_every_call():
    """The ioBroker adapter's hardcoded verifier is exactly what not to do."""
    first, _ = generate_pkce()
    second, _ = generate_pkce()
    assert first != second


def test_generate_state_and_nonce_are_random():
    assert generate_state() != generate_state()
    assert generate_nonce() != generate_nonce()


def test_decode_id_token_subject():
    assert decode_id_token_subject(_jwt("abc123")) == "abc123"


def test_decode_id_token_subject_malformed_token():
    assert decode_id_token_subject("not-a-jwt") is None


def test_decode_id_token_subject_no_sub_claim():
    assert decode_id_token_subject(_jwt(None)) is None


def test_decode_id_token_subject_bad_base64():
    assert decode_id_token_subject("header.not-valid-base64!!!.sig") is None


# ---------------------------------------------------------------------------
# discovery + authorization URL
# ---------------------------------------------------------------------------


async def test_authorization_url_builds_from_discovery():
    session = _session()
    de_session = DHLDeSession(session)

    url, verifier, state = await de_session.async_authorization_url()

    parsed = urlparse(url)
    assert url.startswith(DISCOVERY["authorization_endpoint"])
    params = parse_qs(parsed.query)
    assert params["client_id"][0]
    assert params["state"][0] == state
    assert params["code_challenge_method"][0] == "S256"
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    expected_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    assert params["code_challenge"][0] == expected_challenge


async def test_discovery_is_fetched_once():
    session = _session()
    de_session = DHLDeSession(session)

    await de_session.async_authorization_url()
    await de_session.async_authorization_url()

    assert session.get.call_count == 1


async def test_discovery_failure_raises():
    session = _session(discovery_status=500)
    with pytest.raises(DHLDeSessionError):
        await DHLDeSession(session).async_authorization_url()


async def test_discovery_missing_endpoints_raises():
    session = _session(discovery_body={"issuer": "x"})
    with pytest.raises(DHLDeSessionError):
        await DHLDeSession(session).async_authorization_url()


async def test_discovery_unparseable_body_raises():
    session = _session()
    session.get = MagicMock(return_value=_ctx(_response(200, "not json")))
    with pytest.raises(DHLDeSessionError):
        await DHLDeSession(session).async_authorization_url()


# ---------------------------------------------------------------------------
# code exchange
# ---------------------------------------------------------------------------


async def test_exchange_code_stores_tokens():
    session = _session()
    session.post = MagicMock(return_value=_ctx(_response(200, _token_body())))
    de_session = DHLDeSession(session)

    payload = await de_session.async_exchange_code("code123", "verifier")

    assert payload["access_token"] == "access"
    assert de_session.refresh_token == "refresh"
    assert de_session.id_token == "id"


async def test_exchange_code_without_refresh_token_raises():
    session = _session()
    session.post = MagicMock(
        return_value=_ctx(_response(200, _token_body(refresh_token=None)))
    )
    with pytest.raises(DHLDeSessionError):
        await DHLDeSession(session).async_exchange_code("code", "verifier")


async def test_exchange_code_invalid_grant_raises_auth_error():
    session = _session()
    session.post = MagicMock(
        return_value=_ctx(_response(400, {"error": "invalid_grant"}))
    )
    with pytest.raises(DHLDeAuthError):
        await DHLDeSession(session).async_exchange_code("bad-code", "verifier")


async def test_exchange_code_unauthorized_client_warns_once(caplog):
    session = _session()
    session.post = MagicMock(
        return_value=_ctx(_response(401, {"error": "unauthorized_client"}))
    )
    with pytest.raises(DHLDeAuthError):
        await DHLDeSession(session).async_exchange_code("code", "verifier")
    assert "retired" in caplog.text.lower()


async def test_exchange_code_outage_raises_session_error():
    session = _session()
    session.post = MagicMock(return_value=_ctx(_response(503, {})))
    with pytest.raises(DHLDeSessionError):
        await DHLDeSession(session).async_exchange_code("code", "verifier")


async def test_exchange_code_missing_id_token_raises():
    session = _session()
    body = _token_body(id_token=None)
    session.post = MagicMock(return_value=_ctx(_response(200, body)))
    with pytest.raises(DHLDeSessionError):
        await DHLDeSession(session).async_exchange_code("code", "verifier")


# ---------------------------------------------------------------------------
# get / refresh
# ---------------------------------------------------------------------------


async def test_get_id_token_without_refresh_token_raises():
    with pytest.raises(DHLDeSessionError):
        await DHLDeSession(_session()).async_get_id_token()


async def test_get_id_token_refreshes_when_missing():
    session = _session()
    session.post = MagicMock(return_value=_ctx(_response(200, _token_body())))
    de_session = DHLDeSession(session, refresh_token="stored-refresh")

    token = await de_session.async_get_id_token()

    assert token == "id"
    assert session.post.call_count == 1


async def test_get_id_token_reuses_cached_token_within_margin():
    session = _session()
    session.post = MagicMock(return_value=_ctx(_response(200, _token_body())))
    de_session = DHLDeSession(session, refresh_token="stored-refresh")
    await de_session.async_get_id_token()

    await de_session.async_get_id_token()

    assert session.post.call_count == 1  # not refreshed a second time


async def test_get_id_token_refreshes_inside_margin():
    session = _session()
    session.post = MagicMock(return_value=_ctx(_response(200, _token_body())))
    de_session = DHLDeSession(session, refresh_token="stored-refresh")
    await de_session.async_get_id_token()
    de_session._expires_at = datetime.now(UTC) + timedelta(seconds=10)

    await de_session.async_get_id_token()

    assert session.post.call_count == 2


async def test_handle_unauthorized_forces_refresh():
    session = _session()
    session.post = MagicMock(return_value=_ctx(_response(200, _token_body())))
    de_session = DHLDeSession(session, refresh_token="stored-refresh")
    await de_session.async_get_id_token()

    await de_session.async_handle_unauthorized()

    assert session.post.call_count == 2


async def test_handle_unauthorized_without_refresh_token_raises():
    with pytest.raises(DHLDeSessionError):
        await DHLDeSession(_session()).async_handle_unauthorized()


async def test_refresh_token_rotation_is_flagged():
    session = _session()
    session.post = MagicMock(
        return_value=_ctx(_response(200, _token_body(refresh_token="rotated")))
    )
    de_session = DHLDeSession(session, refresh_token="original")

    await de_session.async_get_id_token()

    assert de_session.refresh_token == "rotated"
    assert de_session.pop_refresh_token_changed() is True
    assert de_session.pop_refresh_token_changed() is False


async def test_refresh_token_unchanged_is_not_flagged():
    session = _session()
    session.post = MagicMock(
        return_value=_ctx(_response(200, _token_body(refresh_token="same")))
    )
    de_session = DHLDeSession(session, refresh_token="same")

    await de_session.async_get_id_token()

    assert de_session.pop_refresh_token_changed() is False


async def test_refresh_missing_expires_in_falls_back_to_default():
    session = _session()
    body = _token_body()
    body["expires_in"] = "not-a-number"
    session.post = MagicMock(return_value=_ctx(_response(200, body)))
    de_session = DHLDeSession(session, refresh_token="stored-refresh")

    await de_session.async_get_id_token()

    assert de_session._expires_at is not None


# ---------------------------------------------------------------------------
# ID-token claim reporting — an emptied inbox's only signal
# ---------------------------------------------------------------------------


async def test_refresh_records_claim_names_and_the_id_tokens_own_expiry():
    """`expires_in` is the access token's; the `dhli` cookie is the ID token."""
    expiry = int((datetime.now(UTC) + timedelta(hours=8)).timestamp())
    token = _jwt("abc", post_number="12345", email="a@b.c", exp=expiry)
    session = _session()
    session.post = MagicMock(
        return_value=_ctx(_response(200, _token_body(id_token=token)))
    )
    de_session = DHLDeSession(session, refresh_token="stored-refresh")

    await de_session.async_get_id_token()

    assert de_session.id_token_claim_names == ["email", "exp", "post_number", "sub"]
    assert de_session.id_token_expires_at == datetime.fromtimestamp(expiry, UTC)
    assert de_session.last_refresh_at is not None


async def test_refresh_with_an_undecodable_id_token_reports_no_claims():
    session = _session()
    session.post = MagicMock(
        return_value=_ctx(_response(200, _token_body(id_token="not-a-jwt")))
    )
    de_session = DHLDeSession(session, refresh_token="stored-refresh")

    await de_session.async_get_id_token()

    assert de_session.id_token_claim_names == []
    assert de_session.id_token_expires_at is None


async def test_refresh_with_an_unparseable_exp_claim_reports_no_expiry():
    session = _session()
    session.post = MagicMock(
        return_value=_ctx(
            _response(
                200, _token_body(id_token=_jwt("abc", exp="soon", post_number="1"))
            )
        )
    )
    de_session = DHLDeSession(session, refresh_token="stored-refresh")

    await de_session.async_get_id_token()

    assert de_session.id_token_expires_at is None


async def test_refresh_without_the_account_claim_demands_reauth(caplog):
    """An inbox that answers 200-with-nothing is the only other signal there is.

    Without the account claim the session still authenticates, so nothing
    downstream fails — the reauth has to be raised here or not at all.
    """
    session = _session()
    session.post = MagicMock(
        return_value=_ctx(_response(200, _token_body(id_token=_jwt("abc"))))
    )
    de_session = DHLDeSession(session, refresh_token="stored-refresh")

    with caplog.at_level("WARNING"), pytest.raises(DHLDeAuthError):
        await de_session.async_get_id_token()

    assert de_session.account_claim_missing is True
    assert "post_number" in caplog.text


async def test_refresh_with_the_account_claim_is_accepted():
    session = _session()
    session.post = MagicMock(
        return_value=_ctx(
            _response(200, _token_body(id_token=_jwt("abc", post_number="1")))
        )
    )
    de_session = DHLDeSession(session, refresh_token="stored-refresh")

    await de_session.async_get_id_token()

    assert de_session.account_claim_missing is False


async def test_a_rotated_refresh_token_survives_the_reauth_demand():
    """The rotation happens server-side regardless, so dropping it here would
    burn the stored token as well as the new one."""
    session = _session()
    session.post = MagicMock(
        return_value=_ctx(
            _response(200, _token_body(id_token=_jwt("abc"), refresh_token="rotated"))
        )
    )
    de_session = DHLDeSession(session, refresh_token="stored-refresh")

    with pytest.raises(DHLDeAuthError):
        await de_session.async_get_id_token()

    assert de_session.refresh_token == "rotated"
    assert de_session.pop_refresh_token_changed() is True


async def test_an_undecodable_id_token_does_not_demand_reauth():
    """DHL accepted the token, so an unreadable payload is our problem."""
    session = _session()
    session.post = MagicMock(
        return_value=_ctx(_response(200, _token_body(id_token="not-a-jwt")))
    )
    de_session = DHLDeSession(session, refresh_token="stored-refresh")

    await de_session.async_get_id_token()

    assert de_session.account_claim_missing is False


async def test_refresh_logs_session_age_claims(caplog):
    """auth_time/iat date the session; sid is fingerprinted, never logged raw."""
    session = _session()
    session.post = MagicMock(
        return_value=_ctx(
            _response(
                200,
                _token_body(
                    id_token=_jwt(
                        "abc",
                        post_number="1",
                        auth_time=1_700_000_000,
                        iat=1_700_003_600,
                        sid="secret-session-id",
                    )
                ),
            )
        )
    )
    de_session = DHLDeSession(session, refresh_token="stored-refresh")

    with caplog.at_level("DEBUG"):
        await de_session.async_get_id_token()

    assert "2023-11-14T22:13:20+00:00" in caplog.text
    assert "secret-session-id" not in caplog.text
    assert hashlib.sha256(b"secret-session-id").hexdigest()[:8] in caplog.text


def test_decode_id_token_claims_returns_the_whole_payload():
    assert decode_id_token_claims(_jwt("abc", post_number="1")) == {
        "sub": "abc",
        "post_number": "1",
    }


def test_decode_id_token_claims_malformed_token():
    assert decode_id_token_claims("not-a-jwt") is None


async def test_simultaneous_token_requests_refresh_once():
    de_session = DHLDeSession(_session(), refresh_token="old")

    async def _post_token(url, body):
        await asyncio.sleep(0)
        return _token_body(refresh_token="new")

    de_session._async_post_token = AsyncMock(side_effect=_post_token)
    tokens = await asyncio.gather(
        de_session.async_get_id_token(), de_session.async_get_id_token()
    )
    assert tokens == ["id", "id"]
    de_session._async_post_token.assert_awaited_once()
