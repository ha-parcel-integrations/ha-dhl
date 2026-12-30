"""Tests for DHL Germany transport, selection, status map and normalize_parcel_de.

Fixtures come from ``tests/payloads.py``. Every still-contested field
(raw_status) is tested on both branches rather than just the preferred one.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from custom_components.dhl.account.countries import de as de_module
from custom_components.dhl.account.countries.de import (
    async_get_by_number_envelope,
    async_get_inbox_envelope,
    find_element_by_id,
    is_not_found,
    is_outgoing_element,
    is_tracked_letter_element,
    live_position_de,
    map_parcel_status_de,
    normalize_parcel_de,
    select_active_elements,
)
from custom_components.dhl.account.countries.de.session import (
    DHLDeAuthError,
    DHLDeSession,
    DHLDeSessionError,
)
from custom_components.dhl.const import DHLApiError, DHLAuthError, ParcelStatus
from tests.payloads import (
    ACTIVE_CODE,
    active_sample,
    archived_sample,
    delivered_sample,
    element,
    event,
    letter_sample,
    not_found_sample,
)

BERLIN = ZoneInfo("Europe/Berlin")


@pytest.fixture(autouse=True)
def _reset_one_shot_state():
    """Keep countries/de's one-shot WARNING dedup state isolated per test."""
    de_module._sendungsliste_values_logged.clear()
    de_module._sendungsrichtung_values_logged.clear()
    de_module._unmapped_fortschritt_logged.clear()
    de_module._maximal_fortschritt_logged = False
    de_module._unexpected_keys_logged.clear()
    de_module._delivered_conflict_logged.clear()
    de_module._raw_status_kurz_status_logged = False
    de_module._delivery_window_keys_logged.clear()
    de_module._timestamp_parse_failed_logged = False
    de_module._live_tracking_window_logged = False
    de_module._live_tracking_countdown_keys_logged.clear()
    de_module._outgoing_status_unconfirmed_logged = False
    yield
    de_module._sendungsliste_values_logged.clear()
    de_module._sendungsrichtung_values_logged.clear()
    de_module._unmapped_fortschritt_logged.clear()
    de_module._maximal_fortschritt_logged = False
    de_module._unexpected_keys_logged.clear()
    de_module._delivered_conflict_logged.clear()
    de_module._raw_status_kurz_status_logged = False
    de_module._delivery_window_keys_logged.clear()
    de_module._timestamp_parse_failed_logged = False
    de_module._live_tracking_window_logged = False
    de_module._live_tracking_countdown_keys_logged.clear()
    de_module._outgoing_status_unconfirmed_logged = False


# ---------------------------------------------------------------------------
# element selection
# ---------------------------------------------------------------------------


def test_select_active_elements_filters_archived():
    elements = [active_sample(), archived_sample()]
    survivors = select_active_elements(elements)
    assert [e["id"] for e in survivors] == [ACTIVE_CODE]


def test_select_active_elements_falls_back_when_all_archived():
    elements = [archived_sample("A"), archived_sample("B")]
    assert len(select_active_elements(elements)) == 2


def test_select_active_elements_ignores_non_dict_entries():
    assert select_active_elements([active_sample(), "junk", None]) == [active_sample()]


def test_select_active_elements_warns_unrecognised_sendungsliste_value(caplog):
    unknown = element(ACTIVE_CODE, fortschritt=4, sendungsliste="WHATEVER")
    select_active_elements([unknown])
    assert "sendungsliste" in caplog.text.lower()


def test_select_active_elements_does_not_warn_on_known_sendungsliste_values(caplog):
    select_active_elements([active_sample(), archived_sample()])
    assert "sendungsliste" not in caplog.text.lower()


def test_find_element_by_id_matches():
    elements = [active_sample("A"), active_sample("B")]
    assert find_element_by_id(elements, "B")["id"] == "B"


def test_find_element_by_id_falls_back_to_first():
    elements = [active_sample("A"), active_sample("B")]
    assert find_element_by_id(elements, "NOPE")["id"] == "A"


def test_find_element_by_id_empty_list():
    assert find_element_by_id([], "A") is None


def test_is_not_found_explicit_marker():
    assert is_not_found(not_found_sample()) is True


def test_is_not_found_structural_backstop():
    empty = {"id": "X", "sendungsdetails": {"sendungsverlauf": {}}}
    assert is_not_found(empty) is True


def test_is_not_found_false_for_real_parcel():
    assert is_not_found(active_sample()) is False


def test_is_not_found_true_when_no_sendungsdetails():
    assert is_not_found({"id": "X"}) is True


# ---------------------------------------------------------------------------
# transport
# ---------------------------------------------------------------------------


def _response(status: int, body: dict) -> AsyncMock:
    response = AsyncMock()
    response.status = status
    response.json = AsyncMock(return_value=body)
    return response


def _session_returning(status: int, body: dict) -> MagicMock:
    response = _response(status, body)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=response)
    ctx.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.get = MagicMock(return_value=ctx)
    return session


def _de_session(id_token: str = "id-token") -> MagicMock:  # noqa: S107 - fake test value
    de_session = MagicMock(spec=DHLDeSession)
    de_session.async_get_id_token = AsyncMock(return_value=id_token)
    de_session.async_handle_unauthorized = AsyncMock(return_value=id_token)
    return de_session


async def test_get_inbox_envelope_returns_body():
    session = _session_returning(200, {"sendungen": [], "rateLimited": False})
    envelope = await async_get_inbox_envelope(session, _de_session())
    assert envelope == {"sendungen": [], "rateLimited": False}


async def test_get_by_number_envelope_sends_piececode():
    session = _session_returning(200, {"sendungen": [active_sample()]})
    await async_get_by_number_envelope(session, _de_session(), ACTIVE_CODE)
    params = session.get.call_args.kwargs["params"]
    assert params["piececode"] == ACTIVE_CODE
    assert params["cid"] == "app"


async def test_transport_retries_once_on_401():
    de_session = _de_session()
    response_401 = _response(401, {})
    response_200 = _response(200, {"sendungen": []})
    ctx_401 = MagicMock()
    ctx_401.__aenter__ = AsyncMock(return_value=response_401)
    ctx_401.__aexit__ = AsyncMock(return_value=False)
    ctx_200 = MagicMock()
    ctx_200.__aenter__ = AsyncMock(return_value=response_200)
    ctx_200.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.get = MagicMock(side_effect=[ctx_401, ctx_200])

    envelope = await async_get_inbox_envelope(session, de_session)

    assert envelope == {"sendungen": []}
    de_session.async_handle_unauthorized.assert_awaited_once()


async def test_transport_raises_dhl_api_error_on_other_status():
    session = _session_returning(503, {})
    with pytest.raises(DHLApiError):
        await async_get_inbox_envelope(session, _de_session())


async def test_transport_raises_dhl_api_error_on_non_object_body():
    session = _session_returning(200, [])
    with pytest.raises(DHLApiError):
        await async_get_inbox_envelope(session, _de_session())


async def test_transport_converts_rejected_refresh_token_to_auth_error():
    de_session = MagicMock(spec=DHLDeSession)
    de_session.async_get_id_token = AsyncMock(
        side_effect=DHLDeAuthError("refresh token rejected")
    )
    with pytest.raises(DHLAuthError):
        await async_get_inbox_envelope(_session_returning(200, {}), de_session)


# ---------------------------------------------------------------------------
# status map — the fortschritt ladder
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fortschritt", "expected"),
    [
        (0, ParcelStatus.REGISTERED),
        (1, ParcelStatus.REGISTERED),
        (2, ParcelStatus.IN_TRANSIT),  # settled: "Im Zustellzentrum"
        (3, ParcelStatus.IN_TRANSIT),
        (4, ParcelStatus.OUT_FOR_DELIVERY),
        (5, ParcelStatus.DELIVERED),
    ],
)
def test_status_ladder(fortschritt, expected):
    assert map_parcel_status_de(fortschritt, 5) == expected


def test_status_out_of_range_warns_and_returns_unknown(caplog):
    assert map_parcel_status_de(9, 5) == ParcelStatus.UNKNOWN
    assert "unrecognised" in caplog.text.lower()


def test_status_missing_fortschritt_is_unknown():
    assert map_parcel_status_de(None, 5) == ParcelStatus.UNKNOWN


def test_maximal_fortschritt_defaults_when_absent():
    assert map_parcel_status_de(5, None) == ParcelStatus.DELIVERED


def test_maximal_fortschritt_defaults_when_non_positive():
    assert map_parcel_status_de(0, 0) == ParcelStatus.REGISTERED


def test_maximal_fortschritt_unexpected_value_warns_once(caplog):
    map_parcel_status_de(6, 6)
    assert "maximalfortschritt=6" in caplog.text.lower()


def test_value_equal_to_maximal_is_always_delivered():
    assert map_parcel_status_de(6, 6) == ParcelStatus.DELIVERED


# ---------------------------------------------------------------------------
# normalize_parcel_de
# ---------------------------------------------------------------------------


def test_normalize_active_parcel():
    parcel = normalize_parcel_de(active_sample())
    assert parcel["carrier"] == "DHL"
    assert parcel["barcode"] == ACTIVE_CODE
    assert parcel["status"] == ParcelStatus.OUT_FOR_DELIVERY
    assert parcel["raw_status"] == "Die Sendung befindet sich im Zustellfahrzeug."
    assert parcel["delivered"] is False
    assert parcel["delivered_at"] is None
    assert parcel["planned_from"] == "2026-04-29T11:00:00+00:00"
    assert parcel["planned_to"] == "2026-04-29T13:00:00+00:00"
    assert parcel["weight"] is None
    assert parcel["dimensions"] is None
    assert parcel["pickup_point"] is None
    assert parcel["sender"] is None
    assert parcel["receiver"] is None
    assert parcel["url"] == (
        "https://www.dhl.de/de/privatkunden/pakete-empfangen/verfolgen.html"
        f"?piececode={ACTIVE_CODE}"
    )
    assert parcel["raw"]["id"] == ACTIVE_CODE


def test_normalize_delivered_parcel_clears_eta():
    parcel = normalize_parcel_de(delivered_sample())
    assert parcel["status"] == ParcelStatus.DELIVERED
    assert parcel["delivered"] is True
    assert parcel["delivered_at"] == "2026-04-29T11:12:42+00:00"
    assert parcel["planned_from"] is None
    assert parcel["planned_to"] is None


def test_normalize_incoming_maps_sendungsname_to_sender():
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        sendungsname="Example Shop GmbH",
        sendungsrichtung="ANKOMMEND",
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["sender"] == "Example Shop GmbH"
    assert parcel["receiver"] is None


def test_normalize_eingehend_also_maps_sendungsname_to_sender():
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        sendungsname="Example Shop GmbH",
        sendungsrichtung="EINGEHEND",
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["sender"] == "Example Shop GmbH"
    assert parcel["receiver"] is None


def test_normalize_outgoing_maps_sendungsname_to_receiver():
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        sendungsname="Jane Doe",
        sendungsrichtung="AUSGEHEND",
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["sender"] is None
    assert parcel["receiver"] == "Jane Doe"


def test_normalize_abgehend_is_outgoing(caplog):
    """ABGEHEND is the value a real account returns for an outgoing parcel."""
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        sendungsname="Jane Doe",
        sendungsrichtung="ABGEHEND",
    )
    parcel = normalize_parcel_de(raw)
    assert is_outgoing_element(raw) is True
    assert parcel["sender"] is None
    assert parcel["receiver"] == "Jane Doe"
    assert "sendungsrichtung" not in caplog.text.lower()


def test_normalize_outgoing_falls_back_to_pan_empfaenger_for_receiver():
    """A real element can carry panEmpfaenger and no sendungsname (issue #18)."""
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        sendungsrichtung="ABGEHEND",
        pan_empfaenger={"name": "Erika M &amp; Co", "ort": "Musterstadt"},
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["sender"] is None
    assert parcel["receiver"] == "Erika M & Co"


def test_normalize_falls_back_to_versender_for_sender():
    """An element can carry versender and no sendungsname (issue #26)."""
    raw = element(
        ACTIVE_CODE,
        fortschritt=3,
        sendungsrichtung="ANKOMMEND",
        versender={"name": "Muster G &amp; Co"},
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["sender"] == "Muster G & Co"
    assert parcel["receiver"] is None


def test_normalize_versender_names_the_sender_of_an_outgoing_parcel():
    """sendungsname names the recipient there, so versender still fills sender."""
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        sendungsname="Jane Doe",
        sendungsrichtung="ABGEHEND",
        versender={"name": "Muster GmbH"},
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["sender"] == "Muster GmbH"
    assert parcel["receiver"] == "Jane Doe"


def test_normalize_prefers_sendungsname_over_versender():
    raw = element(
        ACTIVE_CODE,
        fortschritt=3,
        sendungsname="Muster GmbH",
        sendungsrichtung="ANKOMMEND",
        versender={"name": "Someone Else"},
    )
    assert normalize_parcel_de(raw)["sender"] == "Muster GmbH"


@pytest.mark.parametrize("versender", ["Muster GmbH", {}, {"name": ""}, {"ort": "X"}])
def test_normalize_unusable_versender_leaves_sender_none(versender):
    raw = element(
        ACTIVE_CODE, fortschritt=3, sendungsrichtung="ANKOMMEND", versender=versender
    )
    assert normalize_parcel_de(raw)["sender"] is None


def test_normalize_prefers_sendungsname_over_pan_empfaenger():
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        sendungsname="Jane Doe",
        sendungsrichtung="ABGEHEND",
        pan_empfaenger={"name": "Erika Musterfrau"},
    )
    assert normalize_parcel_de(raw)["receiver"] == "Jane Doe"


@pytest.mark.parametrize("pan", ["Erika Musterfrau", {}, {"name": ""}, {"ort": "X"}])
def test_normalize_unusable_pan_empfaenger_leaves_receiver_none(pan):
    raw = element(
        ACTIVE_CODE, fortschritt=4, sendungsrichtung="ABGEHEND", pan_empfaenger=pan
    )
    assert normalize_parcel_de(raw)["receiver"] is None


def test_normalize_pan_empfaenger_and_heavy_package_are_recognised_keys(caplog):
    """Both were reported as unrecognised fields in issue #18."""
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        pan_empfaenger={"name": "Erika Musterfrau", "ort": "Musterstadt"},
        is_heavy_package=True,
    )
    normalize_parcel_de(raw)
    assert "unrecognised field" not in caplog.text.lower()


def test_normalize_is_no_packstation_and_live_tracking_are_recognised_keys(caplog):
    """Both were reported as unrecognised fields in issue #7."""
    raw = element(ACTIVE_CODE, fortschritt=4, is_no_packstation=False, live_tracking={})
    normalize_parcel_de(raw)
    assert "unrecognised field" not in caplog.text.lower()


def test_normalize_ps_direct_address_small_parcel_is_a_recognised_key(caplog):
    """Reported as an unrecognised field in issue #33."""
    raw = element(ACTIVE_CODE, fortschritt=4, ps_direct_address_small_parcel=False)
    normalize_parcel_de(raw)
    assert "unrecognised field" not in caplog.text.lower()


def test_normalize_produkt_is_a_recognised_key(caplog):
    raw = element(ACTIVE_CODE, fortschritt=4, produkt="KEINENACHBARSCHAFTSZUSTELLUNG")
    parcel = normalize_parcel_de(raw)
    assert (
        parcel["raw"]["sendungsdetails"]["produkt"] == "KEINENACHBARSCHAFTSZUSTELLUNG"
    )
    assert "unrecognised field" not in caplog.text.lower()


def test_normalize_versender_and_one_time_code_are_recognised_keys(caplog):
    """Both were reported as unrecognised fields in issue #26."""
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        versender={"name": "Muster GmbH"},
        one_time_code=True,
    )
    normalize_parcel_de(raw)
    assert "unrecognised field" not in caplog.text.lower()


def test_normalize_unrecognised_sendungsrichtung_leaves_both_none(caplog):
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        sendungsname="Example Shop GmbH",
        sendungsrichtung="WHATEVER",
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["sender"] is None
    assert parcel["receiver"] is None
    assert "sendungsrichtung" in caplog.text.lower()


def test_normalize_outgoing_status_is_unknown_and_warns_once(caplog):
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        sendungsname="Jane Doe",
        sendungsrichtung="AUSGEHEND",
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["status"] == ParcelStatus.UNKNOWN
    assert "outgoing" in caplog.text.lower()


def test_normalize_outgoing_status_warning_fires_only_once(caplog):
    a = element(
        "A", fortschritt=4, sendungsname="Jane Doe", sendungsrichtung="AUSGEHEND"
    )
    b = element(
        "B", fortschritt=4, sendungsname="John Doe", sendungsrichtung="AUSGEHEND"
    )
    normalize_parcel_de(a)
    normalize_parcel_de(b)
    assert caplog.text.lower().count("fortschritt ladder was only ever confirmed") == 1


_DROP_OFF_EVENTS = [
    {
        "datum": "2026-12-11T18:02:00+01:00",
        "status": "Die Sendung wurde elektronisch angekündigt.",
    },
    {
        "datum": "2026-12-12T08:14:00+01:00",
        "status": "Die Sendung wurde vom Absender in die Packstation eingeliefert.",
    },
]


@pytest.mark.parametrize(
    ("status_text", "events"),
    [
        ("Einlieferung in Packstation", _DROP_OFF_EVENTS),
        ("Einlieferung in Packstation", []),
        ("Die Sendung wird zum Zielort transportiert.", _DROP_OFF_EVENTS),
    ],
)
def test_normalize_outgoing_packstation_drop_off_is_in_transit(
    caplog, status_text, events
):
    """A sender's Packstation drop-off is the hand-over to DHL (issue #59)."""
    raw = element(
        ACTIVE_CODE,
        fortschritt=1,
        ist_zugestellt=False,
        status_text=status_text,
        events=events,
        sendungsname="DHL Retoure",
        sendungsrichtung="ABGEHEND",
        retoure=True,
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["status"] == ParcelStatus.IN_TRANSIT
    assert parcel["delivered"] is False
    assert "fortschritt ladder was only ever confirmed" not in caplog.text


def test_normalize_outgoing_delivered_after_drop_off_is_delivered():
    raw = element(
        ACTIVE_CODE,
        fortschritt=5,
        ist_zugestellt=True,
        events=_DROP_OFF_EVENTS,
        sendungsname="Jane Doe",
        sendungsrichtung="ABGEHEND",
    )
    assert normalize_parcel_de(raw)["status"] == ParcelStatus.DELIVERED


def test_incoming_packstation_drop_off_text_keeps_the_ladder():
    raw = element(
        ACTIVE_CODE,
        fortschritt=1,
        status_text="Einlieferung in Packstation",
        sendungsrichtung="ANKOMMEND",
    )
    assert normalize_parcel_de(raw)["status"] == ParcelStatus.REGISTERED


def test_normalize_outgoing_retoure_does_not_set_returning():
    raw = element(
        ACTIVE_CODE,
        fortschritt=3,
        sendungsname="Jane Doe",
        sendungsrichtung="AUSGEHEND",
        retoure=True,
    )
    assert normalize_parcel_de(raw)["status"] == ParcelStatus.UNKNOWN


@pytest.mark.parametrize("finished", [False, True])
def test_normalize_outgoing_ruecksendung_is_returning(finished):
    """A sent parcel on its way back to its sender (issue #30)."""
    raw = element(
        ACTIVE_CODE,
        fortschritt=5 if finished else 3,
        ist_zugestellt=finished,
        sendungsname="Jane Doe",
        sendungsrichtung="ABGEHEND",
        retoure=False,
        ruecksendung=True,
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["status"] == ParcelStatus.RETURNING
    assert parcel["delivered"] is finished


def test_normalize_outgoing_delivered_retoure_is_delivered():
    raw = element(
        ACTIVE_CODE,
        fortschritt=5,
        ist_zugestellt=True,
        sendungsname="Jane Doe",
        sendungsrichtung="AUSGEHEND",
        retoure=True,
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["status"] == ParcelStatus.DELIVERED
    assert parcel["delivered"] is True


def test_is_outgoing_element_true_for_ausgehend():
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        sendungsname="Jane Doe",
        sendungsrichtung="AUSGEHEND",
    )
    assert is_outgoing_element(raw) is True


def test_is_outgoing_element_false_for_incoming_and_unknown():
    incoming = element(
        ACTIVE_CODE, fortschritt=4, sendungsname="Shop", sendungsrichtung="ANKOMMEND"
    )
    no_direction = element(ACTIVE_CODE, fortschritt=4)
    assert is_outgoing_element(incoming) is False
    assert is_outgoing_element(no_direction) is False


def test_normalize_missing_barcode_url_is_bare():
    raw = active_sample()
    raw["id"] = None
    parcel = normalize_parcel_de(raw)
    assert parcel["url"] == (
        "https://www.dhl.de/de/privatkunden/pakete-empfangen/verfolgen.html"
    )


# --- the delivered flag: contested -------------------------------------


def test_delivered_flag_read_when_present_and_true():
    raw = element(ACTIVE_CODE, fortschritt=3, ist_zugestellt=True)
    assert normalize_parcel_de(raw)["delivered"] is True


def test_delivered_derived_when_flag_absent():
    raw = element(ACTIVE_CODE, fortschritt=5)
    assert "istZugestellt" not in raw["sendungsdetails"]
    assert normalize_parcel_de(raw)["delivered"] is True


def test_delivered_conflict_between_flag_and_derivation_warns_once(caplog):
    raw = element(
        ACTIVE_CODE, fortschritt=5, maximal_fortschritt=5, ist_zugestellt=False
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["delivered"] is False  # explicit flag wins
    assert "disagrees" in caplog.text.lower()


# --- raw_status: contested ----------------------------------------------


def test_raw_status_prefers_status_over_kurz_status():
    raw = element(
        ACTIVE_CODE, fortschritt=3, status_text="Status Text", kurz_status="Kurz"
    )
    assert normalize_parcel_de(raw)["raw_status"] == "Status Text"


def test_raw_status_falls_back_to_kurz_status():
    raw = element(ACTIVE_CODE, fortschritt=3, status_text=None, kurz_status="Kurz")
    assert normalize_parcel_de(raw)["raw_status"] == "Kurz"


def test_kurz_status_presence_warns_once(caplog):
    raw = element(ACTIVE_CODE, fortschritt=3, status_text="Status", kurz_status="Kurz")
    normalize_parcel_de(raw)
    assert "kurzstatus" in caplog.text.lower()


# --- delivery window: contested ------------------------------------------


def test_delivery_window_prefers_von_bis_pair():
    raw = element(
        ACTIVE_CODE,
        fortschritt=3,
        zustellung={
            "zustellzeitfensterVon": "2026-04-29T13:00:00+02:00",
            "zustellzeitfensterBis": "2026-04-29T15:00:00+02:00",
            "zustellzeitfenster": "13-15 Uhr",
        },
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["planned_from"] == "2026-04-29T11:00:00+00:00"
    assert parcel["planned_to"] == "2026-04-29T13:00:00+00:00"


def test_delivery_window_falls_back_to_singular_fenster():
    raw = element(
        ACTIVE_CODE,
        fortschritt=3,
        zustellung={"zustellzeitfenster": "2026-04-29T13:00:00+02:00"},
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["planned_from"] == "2026-04-29T11:00:00+00:00"
    # End of that day in Germany, wherever Home Assistant itself is set.
    assert parcel["planned_to"] == "2026-04-29T23:59:59+02:00"


def test_delivery_window_falls_back_to_zustelldatum():
    raw = element(
        ACTIVE_CODE,
        fortschritt=3,
        zustellung={"zustelldatum": "2026-04-29T00:00:00+02:00"},
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["planned_from"] == "2026-04-28T22:00:00+00:00"


def test_out_for_delivery_without_a_window_covers_that_day():
    # Live tracking running, no window named (ha-parcel-aggregator#47).
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        datum_aktueller_status="2026-12-22T00:39:44+01:00",
        zustellung={},
        live_tracking={"countdownTextKey": "CD30", "countdown": None},
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["status"] == ParcelStatus.OUT_FOR_DELIVERY
    assert parcel["planned_from"] == "2026-12-21T23:00:00+00:00"
    assert parcel["planned_to"] == "2026-12-22T23:59:59+01:00"


def test_out_for_delivery_without_a_window_or_status_time_is_none():
    raw = element(
        ACTIVE_CODE, fortschritt=4, datum_aktueller_status=None, zustellung={}
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["planned_from"] is None
    assert parcel["planned_to"] is None


def test_delivery_window_absent_is_none():
    raw = element(ACTIVE_CODE, fortschritt=3, zustellung={})
    parcel = normalize_parcel_de(raw)
    assert parcel["planned_from"] is None
    assert parcel["planned_to"] is None


def test_delivery_window_von_bis_pair_does_not_warn(caplog):
    """The pair arrived on a real account (issue #26) as bare dates — silent."""
    raw = element(
        ACTIVE_CODE,
        fortschritt=3,
        zustellung={
            "zustellzeitfensterVon": "2026-04-29",
            "zustellzeitfensterBis": "2026-04-29",
        },
    )
    normalize_parcel_de(raw)
    assert "delivery window" not in caplog.text.lower()
    assert "delivery-window" not in caplog.text.lower()


def test_timed_delivery_window_pair_is_used_silently(caplog):
    """Seen live with a time of day (issue #41)."""
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        zustellung={
            "zustellzeitfensterVon": "2026-11-24T11:20:00+01:00",
            "zustellzeitfensterBis": "2026-11-24T12:50:00+01:00",
        },
        live_tracking={"timeframe": {"from": "10:00", "to": "11:00"}},
    )
    parcel = normalize_parcel_de(raw)
    assert "delivery window" not in caplog.text.lower()
    assert "live tracking" not in caplog.text.lower()
    assert parcel["planned_from"] == "2026-11-24T10:20:00+00:00"
    assert parcel["planned_to"] == "2026-11-24T11:50:00+00:00"


def test_live_tracking_is_never_logged(caplog):
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        live_tracking={"distance": 1.5, "tourCoords": {"lat": 52.1, "lng": 13.4}},
    )
    normalize_parcel_de(raw)
    assert "live tracking" not in caplog.text.lower()
    assert "52.1" not in caplog.text


def _out_for_delivery(**live_tracking) -> dict:
    return element(
        ACTIVE_CODE,
        fortschritt=4,
        status_text="Die Sendung wurde in das Zustellfahrzeug geladen.",
        ist_zugestellt=False,
        live_tracking={"authorized": True, "state": "reduced", **live_tracking},
    )


@pytest.mark.parametrize(
    ("key", "countdown", "stops", "minimum"),
    [
        ("CD01", None, 1, False),
        ("CD02", 2, 2, False),
        ("CD02", 5, 5, False),
        ("CD02", "4", 4, False),
        ("CD10", None, 10, True),
        ("CD20", None, 20, True),
        ("CD50", None, 50, True),
    ],
)
def test_live_tracking_countdown_is_the_stop_count(
    caplog, key, countdown, stops, minimum
):
    live = {"countdownTextKey": key}
    if countdown is not None:
        live["countdown"] = countdown
    parcel = normalize_parcel_de(_out_for_delivery(**live))
    assert parcel["raw"]["stops_away"] == stops
    assert parcel["raw"]["stops_away_is_minimum"] is minimum
    assert "stop count" not in caplog.text


@pytest.mark.parametrize(
    ("key", "countdown"),
    [("CD03", None), ("CD25", None), ("XY", None), ("CD02", None), ("CD02", True)],
)
def test_an_unreadable_countdown_leaves_the_stops_empty_and_warns_once(
    caplog, key, countdown
):
    live = {"countdownTextKey": key, "countdown": countdown}
    for _ in range(2):
        parcel = normalize_parcel_de(_out_for_delivery(**live))
        assert parcel["raw"]["stops_away"] is None
    assert caplog.text.count("stop countdown we cannot read") == 1


@pytest.mark.parametrize("live_tracking", [None, {}, {"authorized": False}, "x"])
def test_no_countdown_means_no_stop_count(live_tracking, caplog):
    raw = element(ACTIVE_CODE, fortschritt=4, live_tracking=live_tracking)
    parcel = normalize_parcel_de(raw)
    assert parcel["raw"]["stops_away"] is None
    assert parcel["raw"]["stops_away_is_minimum"] is False
    assert "stop" not in caplog.text


def test_a_stop_count_only_counts_while_out_for_delivery():
    raw = element(
        ACTIVE_CODE,
        fortschritt=5,
        ist_zugestellt=True,
        live_tracking={"countdownTextKey": "CD01"},
    )
    assert normalize_parcel_de(raw)["raw"]["stops_away"] is None


@pytest.mark.parametrize(
    ("timeframe", "warnings"),
    [
        ({"from": "11:20", "to": "12:50"}, 1),
        ({"from": "2026-11-24T11:20:00+01:00", "to": "2026-11-24T12:50:00+01:00"}, 0),
    ],
)
def test_live_tracking_timeframe_fills_a_date_only_pair(caplog, timeframe, warnings):
    """A date-only pair next to a timed live-tracking timeframe (issue #38)."""
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        zustellung={
            "zustellzeitfensterVon": "2026-11-24",
            "zustellzeitfensterBis": "2026-11-24",
        },
        live_tracking={"timeframe": timeframe, "tourCoords": {"lat": 52.1}},
    )
    parcel = normalize_parcel_de(raw)
    normalize_parcel_de(raw)
    assert parcel["planned_from"] == "2026-11-24T10:20:00+00:00"
    assert parcel["planned_to"] == "2026-11-24T11:50:00+00:00"
    assert caplog.text.count("came from its live tracking") == warnings
    assert "52.1" not in caplog.text


def test_live_tracking_iso_timeframe_wins_over_a_timed_pair(caplog):
    """dhl.de shows the live timeframe when both are timed (issue #60)."""
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        zustellung={
            "zustellzeitfensterVon": "2026-12-12T13:50:00+01:00",
            "zustellzeitfensterBis": "2026-12-12T15:20:00+01:00",
        },
        live_tracking={
            "timeframe": {
                "from": "2026-12-12T13:40:00+01:00",
                "to": "2026-12-12T15:10:00+01:00",
            }
        },
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["planned_from"] == "2026-12-12T12:40:00+00:00"
    assert parcel["planned_to"] == "2026-12-12T14:10:00+00:00"
    assert "live tracking" not in caplog.text.lower()


def test_live_tracking_bare_time_without_a_day_is_not_guessed():
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        zustellung={},
        live_tracking={"timeframe": {"from": "11:20", "to": "12:50"}},
    )
    parcel = normalize_parcel_de(raw)
    # The time is left out; only the day the parcel went out is known.
    assert parcel["planned_from"] == "2026-04-28T22:00:00+00:00"
    assert parcel["planned_to"] == "2026-04-29T23:59:59+02:00"


@pytest.mark.parametrize(
    "timeframe",
    [{"from": "gleich", "to": "12:50"}, {"from": "2026-11-24Tx", "to": None}],
)
def test_live_tracking_unreadable_timeframe_keeps_the_pair_and_warns(caplog, timeframe):
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        zustellung={
            "zustellzeitfensterVon": "2026-11-24",
            "zustellzeitfensterBis": "2026-11-24",
        },
        live_tracking={"timeframe": timeframe},
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["planned_from"] == "2026-11-23T23:00:00+00:00"
    assert "came from its live tracking" in caplog.text


@pytest.mark.parametrize(
    "live_tracking", [None, "x", {"timeframe": None}, {"timeframe": {"to": "12:50"}}]
)
def test_live_tracking_without_a_timeframe_keeps_the_pair(live_tracking):
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        zustellung={"zustellzeitfensterVon": "2026-11-24"},
        live_tracking=live_tracking,
    )
    assert normalize_parcel_de(raw)["planned_from"] == "2026-11-23T23:00:00+00:00"


def test_delivery_window_shape_warns_once(caplog):
    raw = element(
        ACTIVE_CODE,
        fortschritt=3,
        zustellung={"zustellzeitfenster": "2026-04-29T13:00:00+02:00"},
    )
    normalize_parcel_de(raw)
    assert "delivery-window" in caplog.text.lower()


# --- returning: candidate mechanism --------------------------------------


def test_retoure_true_maps_to_returning():
    raw = element(ACTIVE_CODE, fortschritt=3, retoure=True)
    assert normalize_parcel_de(raw)["status"] == ParcelStatus.RETURNING


def test_ruecksendung_true_maps_to_returning():
    raw = element(ACTIVE_CODE, fortschritt=3, ruecksendung=True)
    assert normalize_parcel_de(raw)["status"] == ParcelStatus.RETURNING


# --- history: sorted defensively, status always None --------------------


def test_history_sorted_oldest_to_newest_regardless_of_wire_order():
    raw = element(
        ACTIVE_CODE,
        fortschritt=3,
        events=[
            event("newest", "2026-04-29T13:00:00+02:00"),
            event("oldest", "2026-04-27T10:00:00+02:00"),
            event("middle", "2026-04-28T10:00:00+02:00"),
        ],
    )
    history = normalize_parcel_de(raw, include_history=True)["history"]
    assert [entry["raw_status"] for entry in history] == ["oldest", "middle", "newest"]


def test_history_status_is_always_none():
    raw = element(
        ACTIVE_CODE, fortschritt=3, events=[event("x", "2026-04-29T13:00:00+02:00")]
    )
    history = normalize_parcel_de(raw, include_history=True)["history"]
    assert history[0]["status"] is None


def test_history_capped_at_20():
    events = [event(f"e{i}", f"2026-04-{i + 1:02d}T00:00:00+02:00") for i in range(25)]
    raw = element(ACTIVE_CODE, fortschritt=3, events=events)
    history = normalize_parcel_de(raw, include_history=True)["history"]
    assert len(history) == 20


def test_history_skips_unparseable_timestamps(caplog):
    raw = element(
        ACTIVE_CODE,
        fortschritt=3,
        events=[{"datum": "not-a-date", "status": "x"}],
    )
    history = normalize_parcel_de(raw, include_history=True)["history"]
    assert history == []
    assert "could not parse" in caplog.text.lower()


def test_history_none_when_option_off():
    raw = active_sample()
    assert normalize_parcel_de(raw, include_history=False)["history"] is None


def test_naive_event_timestamp_assumed_berlin():
    raw = element(
        ACTIVE_CODE,
        fortschritt=3,
        events=[event("x", "2026-06-15T12:00:00")],  # naive, CEST in June
    )
    history = normalize_parcel_de(raw, include_history=True)["history"]
    assert history[0]["timestamp"] == "2026-06-15T10:00:00+00:00"


# --- unexpected keys / payload shape -------------------------------------


def test_unexpected_sendungsdetails_key_warns_once(caplog):
    raw = active_sample()
    raw["sendungsdetails"]["neverSeenBefore"] = "x"
    normalize_parcel_de(raw)
    assert "neverseenbefore" in caplog.text.lower()


# ---------------------------------------------------------------------------
# every one-shot WARNING only fires once, even across many calls
# ---------------------------------------------------------------------------


async def test_transport_generic_session_error_becomes_api_error():

    de_session = MagicMock(spec=DHLDeSession)
    de_session.async_get_id_token = AsyncMock(side_effect=DHLDeSessionError("outage"))
    with pytest.raises(DHLApiError):
        await async_get_inbox_envelope(_session_returning(200, {}), de_session)


def test_sendungsliste_warning_fires_only_once(caplog):
    unknown_a = element("A", fortschritt=4, sendungsliste="WHATEVER")
    unknown_b = element("B", fortschritt=4, sendungsliste="WHATEVER")
    select_active_elements([unknown_a, unknown_b])
    assert caplog.text.lower().count("sendungsliste") == 1


def test_unexpected_sendungsdetails_key_fires_only_once(caplog):
    raw1 = active_sample("A")
    raw1["sendungsdetails"]["neverSeenBefore"] = "x"
    raw2 = active_sample("B")
    raw2["sendungsdetails"]["neverSeenBefore"] = "y"
    normalize_parcel_de(raw1)
    normalize_parcel_de(raw2)
    assert caplog.text.lower().count("unrecognised field") == 1


def test_delivered_conflict_warns_once_per_barcode(caplog):
    raw = element(
        ACTIVE_CODE, fortschritt=5, maximal_fortschritt=5, ist_zugestellt=False
    )
    normalize_parcel_de(raw)
    normalize_parcel_de(raw)
    assert caplog.text.lower().count("disagrees") == 1


def test_kurz_status_warning_fires_only_once(caplog):
    raw = element(ACTIVE_CODE, fortschritt=3, status_text="Status", kurz_status="Kurz")
    normalize_parcel_de(raw)
    normalize_parcel_de(raw)
    assert caplog.text.lower().count("carried kurzstatus for the first time") == 1


def test_delivery_window_warning_fires_only_once(caplog):
    raw = element(
        ACTIVE_CODE,
        fortschritt=3,
        zustellung={"zustellzeitfenster": "2026-04-29T13:00:00+02:00"},
    )
    normalize_parcel_de(raw)
    normalize_parcel_de(raw)
    assert caplog.text.lower().count("delivery-window") == 1


def test_maximal_fortschritt_warning_fires_only_once(caplog):
    map_parcel_status_de(6, 6)
    map_parcel_status_de(6, 6)
    assert caplog.text.lower().count("maximalfortschritt=6") == 1


def test_derived_delivered_defaults_to_status_when_fortschritt_unparseable():
    raw = element(ACTIVE_CODE, fortschritt="not-a-number", maximal_fortschritt=5)
    parcel = normalize_parcel_de(raw)
    assert parcel["status"] == ParcelStatus.UNKNOWN
    assert parcel["delivered"] is False


def test_delivery_window_pair_of_bare_dates_spans_the_whole_day():
    """A real account sends the pair date-only (issue #26), not as timestamps."""
    raw = element(
        ACTIVE_CODE,
        fortschritt=3,
        zustellung={
            "zustellzeitfensterVon": "2026-11-11",
            "zustellzeitfensterBis": "2026-11-11",
        },
    )
    parcel = normalize_parcel_de(raw)
    # Midnight in Germany, through to the last second of the same German day.
    assert parcel["planned_from"] == "2026-11-10T23:00:00+00:00"
    assert parcel["planned_to"] == "2026-11-11T23:59:59+01:00"


async def test_delivery_window_bare_date_day_is_germanys_not_home_assistants(hass):
    """Home Assistant's own zone must not move a naive German date's day."""
    await hass.config.async_set_time_zone("America/Los_Angeles")
    raw = element(
        ACTIVE_CODE,
        fortschritt=3,
        zustellung={"zustelldatum": "2026-11-11"},
    )
    parcel = normalize_parcel_de(raw)
    assert parcel["planned_to"] == "2026-11-11T23:59:59+01:00"


# ---------------------------------------------------------------------------
# live position of the van (live-tracking option)
# ---------------------------------------------------------------------------


def _live(**live_tracking) -> dict:
    return element(ACTIVE_CODE, fortschritt=4, live_tracking=live_tracking)


def test_live_position_reads_the_van_not_the_destination():
    position = live_position_de(
        _live(
            state="ok",
            countdownTextKey="CD20",
            tourCoords={"lat": 50.5, "lng": 6.25},
            destinationCoords={"lat": 50.6, "lng": 6.3},
        )
    )
    assert position == {
        "latitude": 50.5,
        "longitude": 6.25,
        "stops_away": 20,
        "stops_away_is_minimum": True,
    }


def test_normalized_raw_carries_no_live_coordinates():
    """The coordinates reach sensor attributes and every parcel event via ``raw``."""
    raw = _live(
        state="ok",
        countdownTextKey="CD03",
        tourCoords={"lat": 50.5, "lng": 6.25},
        destinationCoords={"lat": 50.6, "lng": 6.3},
    )

    parcel = normalize_parcel_de(raw)

    live = parcel["raw"]["sendungsdetails"]["liveTracking"]
    assert live == {"state": "ok", "countdownTextKey": "CD03"}
    # The coordinator still reads the van from the untouched element.
    assert "tourCoords" in raw["sendungsdetails"]["liveTracking"]
    assert live_position_de(raw) is not None


def test_published_raw_has_no_other_position_and_no_token():
    raw = _live(
        state="reduced",
        countdownTextKey="CD20",
        distance=0.5,
        vehicle={"lat": 52.3, "lng": 13.6},
    )
    raw["sendungsdetails"]["services"] = {
        "statusbenachrichtigung": {"authenticationRequired": True},
        "verfuegen": {"zsmShipmentToken": "eyJraWQiOiJ4In0..abc", "other": 1},
    }

    published = normalize_parcel_de(raw)["raw"]

    assert published["sendungsdetails"]["liveTracking"] == {
        "state": "reduced",
        "countdownTextKey": "CD20",
        "distance": 0.5,
    }
    assert published["sendungsdetails"]["services"] == {
        "statusbenachrichtigung": {"authenticationRequired": True},
        "verfuegen": {"other": 1},
    }
    assert "52.3" not in str(published)
    assert "eyJraWQ" not in str(published)
    # DHL's own answer is left as it came.
    assert "zsmShipmentToken" in raw["sendungsdetails"]["services"]["verfuegen"]


def test_published_raw_without_details_is_a_copy():
    raw = {"id": ACTIVE_CODE, "sendungsdetails": "x"}
    published = normalize_parcel_de(raw)["raw"]
    assert published["sendungsdetails"] == "x"
    assert published is not raw


def test_normalized_raw_without_live_tracking_is_unchanged():
    raw = element(ACTIVE_CODE, fortschritt=3)
    parcel = normalize_parcel_de(raw)
    assert parcel["raw"]["sendungsdetails"] == raw["sendungsdetails"]


def test_live_position_with_integer_coordinates_and_no_countdown():
    position = live_position_de(_live(state="ok", tourCoords={"lat": 50, "lng": 6}))
    assert position is not None
    assert (position["latitude"], position["longitude"]) == (50.0, 6.0)
    assert position["stops_away"] is None


@pytest.mark.parametrize(
    "live_tracking",
    [
        {"state": "off", "tourCoords": {"lat": 50.5, "lng": 6.25}},
        {"state": "ok"},
        {"state": "ok", "tourCoords": "50.5,6.25"},
        {"state": "ok", "tourCoords": {"lat": 50.5}},
        {"state": "ok", "tourCoords": {"lat": True, "lng": 6.25}},
        {"state": "ok", "tourCoords": {"lat": "50.5", "lng": "6.25"}},
    ],
)
def test_live_position_needs_an_ok_state_and_both_coordinates(live_tracking):
    assert live_position_de(_live(**live_tracking)) is None


def test_live_position_without_live_tracking():
    assert live_position_de(element(ACTIVE_CODE, fortschritt=4)) is None
    assert live_position_de({"id": ACTIVE_CODE, "sendungsdetails": "x"}) is None


# --- tracked letters (issue #53) ----------------------------------------


@pytest.mark.parametrize(
    ("fortschritt", "expected"),
    [
        (0, ParcelStatus.REGISTERED),
        (1, ParcelStatus.IN_TRANSIT),
        (2, ParcelStatus.OUT_FOR_DELIVERY),
    ],
)
@pytest.mark.parametrize("direction", ["ABGEHEND", "ANKOMMEND"])
def test_letter_follows_its_two_step_ladder(freezer, fortschritt, expected, direction):
    freezer.move_to("2026-12-03T12:00:00+01:00")
    parcel = normalize_parcel_de(
        letter_sample(fortschritt=fortschritt, sendungsrichtung=direction)
    )
    assert parcel["status"] == expected
    assert parcel["delivered"] is False
    assert parcel["delivered_at"] is None


def test_letter_at_its_top_rung_logs_nothing(freezer, caplog):
    freezer.move_to("2026-12-03T12:00:00+01:00")
    normalize_parcel_de(letter_sample())
    assert caplog.text == ""


def test_letter_delivered_flag_still_wins():
    raw = letter_sample()
    raw["sendungsdetails"]["istZugestellt"] = True
    parcel = normalize_parcel_de(raw)
    assert parcel["status"] == ParcelStatus.DELIVERED
    assert parcel["delivered"] is True


def test_letter_unmapped_rung_is_unknown_and_warns(caplog):
    parcel = normalize_parcel_de(letter_sample(fortschritt=3))
    assert parcel["status"] == ParcelStatus.UNKNOWN
    assert "fortschritt=3" in caplog.text


def test_letter_flag_without_the_short_ladder_uses_the_parcel_ladder():
    raw = element(ACTIVE_CODE, fortschritt=4, ist_zugestellt=False)
    raw["sendungsdetails"]["briefSendung"] = True
    assert is_tracked_letter_element(raw) is False
    assert normalize_parcel_de(raw)["status"] == ParcelStatus.OUT_FOR_DELIVERY


def test_letter_needs_a_letter_flag():
    raw = letter_sample()
    raw["sendungsdetails"]["briefSendung"] = False
    raw["sendungsdetails"]["eingeschraenkteVerfolgung"] = False
    assert is_tracked_letter_element(raw) is False
    assert is_tracked_letter_element(None) is False
    assert is_tracked_letter_element({"sendungsdetails": None}) is False


def test_letter_with_unreadable_fortschritt_is_unknown():
    raw = letter_sample()
    raw["sendungsdetails"]["sendungsverlauf"]["fortschritt"] = None
    assert normalize_parcel_de(raw)["status"] == ParcelStatus.UNKNOWN


def test_letter_with_unreadable_maximal_is_not_a_letter():
    raw = letter_sample()
    raw["sendungsdetails"]["sendungsverlauf"]["maximalFortschritt"] = "x"
    assert is_tracked_letter_element(raw) is False


def test_letter_is_delivered_two_days_after_going_into_delivery(freezer):
    freezer.move_to("2026-12-03T23:59:59+01:00")
    assert normalize_parcel_de(letter_sample())["status"] == (
        ParcelStatus.OUT_FOR_DELIVERY
    )

    freezer.move_to("2026-12-04T00:00:00+01:00")
    parcel = normalize_parcel_de(letter_sample())
    assert parcel["status"] == ParcelStatus.DELIVERED
    assert parcel["delivered"] is True
    assert parcel["delivered_at"] == "2026-12-01T23:00:00+00:00"
    assert parcel["planned_from"] is None


def test_letter_in_transit_is_never_presumed_delivered(freezer):
    freezer.move_to("2027-01-01T12:00:00+01:00")
    parcel = normalize_parcel_de(letter_sample(fortschritt=1))
    assert parcel["status"] == ParcelStatus.IN_TRANSIT


def test_letter_delivery_day_falls_back_to_the_status_time(freezer):
    raw = letter_sample()
    verlauf = raw["sendungsdetails"]["sendungsverlauf"]
    verlauf["status"] = "Ihre Sendung ist in der Zustellung."
    verlauf["datumAktuellerStatus"] = "2026-12-02T06:10:00+01:00"
    freezer.move_to("2026-12-03T12:00:00+01:00")
    assert normalize_parcel_de(raw)["status"] == ParcelStatus.OUT_FOR_DELIVERY
    freezer.move_to("2026-12-04T00:00:00+01:00")
    assert normalize_parcel_de(raw)["delivered_at"] == "2026-12-01T23:00:00+00:00"


def test_letter_with_an_impossible_text_date_uses_the_status_time(freezer):
    raw = letter_sample()
    verlauf = raw["sendungsdetails"]["sendungsverlauf"]
    verlauf["status"] = "Ihre Sendung geht am 32.13.2026 in die Zustellung."
    verlauf["datumAktuellerStatus"] = "2026-12-02T06:10:00+01:00"
    freezer.move_to("2026-12-04T00:00:00+01:00")
    assert normalize_parcel_de(raw)["status"] == ParcelStatus.DELIVERED


def test_letter_without_any_date_stays_out_for_delivery(freezer):
    raw = letter_sample()
    raw["sendungsdetails"]["sendungsverlauf"]["status"] = "In der Zustellung."
    freezer.move_to("2027-01-01T12:00:00+01:00")
    parcel = normalize_parcel_de(raw)
    assert parcel["status"] == ParcelStatus.OUT_FOR_DELIVERY
    assert parcel["delivered"] is False


# ---------------------------------------------------------------------------
# chosen delivery day (Wunschtag, issue #55)
# ---------------------------------------------------------------------------

STORED_FOR_CHOSEN_DAY = "Paket lagert und wird am gewünschten Liefertag zugestellt"


def _moved_to_chosen_day(wunschtag: str | None, **kwargs) -> dict:
    raw = element(
        ACTIVE_CODE,
        fortschritt=4,
        status_text=STORED_FOR_CHOSEN_DAY,
        ist_zugestellt=False,
        zustellung={
            "zustellzeitfensterVon": "2026-12-03",
            "zustellzeitfensterBis": "2026-12-03",
        },
        **kwargs,
    )
    raw["sendungsdetails"]["services"] = {"wunschtag": wunschtag}
    return raw


def test_later_chosen_day_replaces_dhls_stale_window():
    parcel = normalize_parcel_de(_moved_to_chosen_day("2026-12-05T00:00:00+01:00"))
    assert parcel["planned_from"] == "2026-12-04T23:00:00+00:00"
    assert parcel["planned_to"] == "2026-12-05T23:59:59+01:00"


def test_chosen_day_not_later_than_the_window_keeps_the_window():
    parcel = normalize_parcel_de(_moved_to_chosen_day("2026-12-03T00:00:00+01:00"))
    assert parcel["planned_from"] == "2026-12-02T23:00:00+00:00"
    assert parcel["planned_to"] == "2026-12-03T23:59:59+01:00"


def test_chosen_day_fills_an_absent_window():
    raw = _moved_to_chosen_day("2026-12-05")
    raw["sendungsdetails"]["zustellung"] = {}
    parcel = normalize_parcel_de(raw)
    assert parcel["planned_to"] == "2026-12-05T23:59:59+01:00"


@pytest.mark.parametrize("wunschtag", [None, "", "morgen"])
def test_unusable_chosen_day_keeps_the_window(wunschtag):
    parcel = normalize_parcel_de(_moved_to_chosen_day(wunschtag))
    assert parcel["planned_to"] == "2026-12-03T23:59:59+01:00"


def test_parcel_stored_for_its_chosen_day_is_not_out_for_delivery():
    parcel = normalize_parcel_de(_moved_to_chosen_day("2026-12-05T00:00:00+01:00"))
    assert parcel["status"] == ParcelStatus.IN_TRANSIT
    assert parcel["raw_status"] == STORED_FOR_CHOSEN_DAY
