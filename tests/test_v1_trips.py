import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from app.trips import (
    TripProblem,
    build_trip_request,
    duration_minutes,
    parse_trip_response,
)

FIXTURES = Path(__file__).parent / "fixtures"
TRIP_XML = (FIXTURES / "trip_response.xml").read_bytes()
NO_TRIP_XML = (FIXTURES / "trip_response_no_trip.xml").read_bytes()

# Distinctive values: they must never show up in a log record.
ORIGIN = "8570187"
DESTINATION = "8504200"
WHEN = "2026-12-22T07:00:00+01:00"
BODY = {"origin": ORIGIN, "destination": DESTINATION, "datetime": WHEN}


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    main.limiter.reset()
    # The fixture's date is fixed: open the accepted window so that route
    # tests do not depend on today's date (bounds tested separately).
    monkeypatch.setattr(main, "TRIPS_PAST", timedelta(days=36500))
    monkeypatch.setattr(main, "TRIPS_FUTURE", timedelta(days=36500))
    yield
    main.limiter.reset()


@pytest.fixture
def client():
    return TestClient(main.app, raise_server_exceptions=False)


def _ojp_answer(monkeypatch, status: int = 200, content: bytes = TRIP_XML, seen: list | None = None):
    """Real httpx stack with a mock transport, so httpx/httpcore logging runs
    as in production."""

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(status, content=content)

    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


def _when() -> datetime:
    return datetime.fromisoformat(WHEN)


# --- request ------------------------------------------------------------------


def test_request_puts_time_on_origin_or_destination():
    depart = build_trip_request(ORIGIN, DESTINATION, _when(), False, 4)
    origin_part = depart.split("<Destination>")[0]
    assert "<DepArrTime>2026-12-22T06:00:00Z</DepArrTime>" in origin_part
    assert depart.count("<DepArrTime>") == 1

    arrive = build_trip_request(ORIGIN, DESTINATION, _when(), True, 4)
    destination_part = arrive.split("<Destination>")[1]
    assert "<DepArrTime>2026-12-22T06:00:00Z</DepArrTime>" in destination_part
    assert arrive.count("<DepArrTime>") == 1


def test_request_keeps_cancelled_journeys_and_sends_no_real_name():
    xml = build_trip_request(ORIGIN, DESTINATION, _when(), False, 4)
    # Default `full` removes cancelled journeys silently.
    assert "<UseRealtimeData>explanatory</UseRealtimeData>" in xml
    assert "<NumberOfResults>4</NumberOfResults>" in xml
    assert "<Name><Text>origin</Text></Name>" in xml


def test_request_escapes_and_refuses_naive_time():
    xml = build_trip_request("a<b", "c&d", _when(), False, 4)
    assert "a&lt;b" in xml and "c&amp;d" in xml
    with pytest.raises(ValueError):
        build_trip_request(ORIGIN, DESTINATION, datetime(2026, 12, 22, 7), False, 4)


# --- parsing ------------------------------------------------------------------


def test_parse_trips_legs_and_watch_refs():
    trips = parse_trip_response(TRIP_XML, _when(), False, 4)
    # The trip leaving before 07:00 is dropped.
    assert [t.start_time for t in trips] == [
        datetime(2026, 12, 22, 6, 23, tzinfo=UTC),
        datetime(2026, 12, 22, 6, 53, tzinfo=UTC),
    ]
    first = trips[0]
    assert (first.duration_minutes, first.transfers, first.cancelled) == (57, 1, False)
    bus, walk, bus2 = first.legs
    assert (bus.kind, bus.mode, bus.line, bus.destination) == ("timed", "bus", "425", "Echallens gare")
    assert bus.board.name == "Oulens-sous-Echallens, collège"
    assert bus.board.quay == "A"
    assert bus.board.estimated_time == datetime(2026, 12, 22, 6, 26, tzinfo=UTC)
    assert bus.alight.scheduled_time == datetime(2026, 12, 22, 6, 33, tzinfo=UTC)
    assert bus.watch_ref.model_dump() == {
        "journey_ref": "ojp:96240:_x0020_:R:j26:14",
        "operating_day": "2026-12-22",
        "board_stop_ref": "ch:1:sloid:70187:0:40469",
    }
    assert (walk.kind, walk.mode, walk.duration_minutes) == ("transfer", "walk", 4)
    assert walk.from_stop_ref == "ch:1:sloid:70238:0:971355"
    assert bus2.board.estimated_time is None
    assert bus2.watch_ref.journey_ref == "ojp:96660:A:H:j26:5"


def test_parse_cancelled_trip_unknown_operating_day_and_continuous_leg():
    trips = parse_trip_response(TRIP_XML, _when(), False, 4)
    second = trips[1]
    assert second.cancelled is True
    bus, walk = second.legs
    assert bus.cancelled is True
    # OperatingDayRef "Unknown": the leg cannot be watched, said explicitly.
    assert bus.watch_ref is None
    assert (walk.kind, walk.mode, walk.to_stop_ref, walk.duration_minutes) == (
        "continuous",
        "foot",
        "8504200",
        5,
    )


def test_parse_limit_and_arrive_by():
    assert len(parse_trip_response(TRIP_XML, _when(), False, 1)) == 1
    deadline = datetime.fromisoformat("2026-12-22T08:30:00+01:00")
    arriving = parse_trip_response(TRIP_XML, deadline, True, 2)
    # Arrivals after 07:30Z are dropped; the latest ones before it are kept.
    assert [t.end_time.hour * 60 + t.end_time.minute for t in arriving] == [6 * 60 + 33, 7 * 60 + 20]
    assert [t.end_time for t in parse_trip_response(TRIP_XML, deadline, True, 1)] == [
        datetime(2026, 12, 22, 7, 20, tzinfo=UTC)
    ]


def test_parse_no_trip_found_is_empty():
    assert parse_trip_response(NO_TRIP_XML, _when(), False, 4) == []


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("TRIP_ORIGINUNKNOWN", "unknown_stop"),
        ("TRIP_DESTINATIONUNKNOWN", "unknown_stop"),
        ("TRIP_ORIGINDESTINATIONIDENTICAL", "same_stop"),
        ("TRIP_DATEOUTOFRANGE", "date_out_of_range"),
    ],
)
def test_parse_actionable_problems(code, expected):
    xml = NO_TRIP_XML.replace(b"TRIP_NOTRIPFOUND", code.encode())
    with pytest.raises(TripProblem) as info:
        parse_trip_response(xml, _when(), False, 4)
    assert info.value.code == expected


def test_parse_other_problem_is_not_an_empty_answer():
    xml = NO_TRIP_XML.replace(b"TRIP_NOTRIPFOUND", b"TRIP_OTHER")
    with pytest.raises(ValueError):
        parse_trip_response(xml, _when(), False, 4)


NS = b'xmlns="http://www.vdv.de/ojp" xmlns:siri="http://www.siri.org.uk/siri"'


def _delivery(inner: bytes) -> bytes:
    return (
        b"<OJP " + NS + b' version="2.0"><OJPResponse><siri:ServiceDelivery>'
        b"<siri:ResponseTimestamp>2026-12-21T22:00:00Z</siri:ResponseTimestamp>"
        b"<siri:ProducerRef>x</siri:ProducerRef><OJPTripDelivery>"
        b"<siri:ResponseTimestamp>2026-12-21T22:00:00Z</siri:ResponseTimestamp>"
        + inner
        + b"</OJPTripDelivery></siri:ServiceDelivery></OJPResponse></OJP>"
    )


def test_parse_siri_ojp_error_form_is_read():
    # Form of the VDV examples (TR_08_response_dog, ErrorResponse_1).
    xml = _delivery(
        b"<siri:Status>false</siri:Status><siri:ErrorCondition><OJPError>"
        b"<TripProblemType>TRIP_DESTINATIONUNKNOWN</TripProblemType></OJPError></siri:ErrorCondition>"
    )
    with pytest.raises(TripProblem) as info:
        parse_trip_response(xml, _when(), False, 4)
    assert info.value.code == "unknown_stop"


@pytest.mark.parametrize(
    "inner",
    [
        b"<siri:Status>false</siri:Status>",
        b"",
        b"<ErrorCondition><OJPGenericProblemType>OJPGENERIC_OTHER</OJPGenericProblemType></ErrorCondition>",
    ],
)
def test_parse_no_trip_without_notripfound_is_an_error(inner):
    with pytest.raises(ValueError):
        parse_trip_response(_delivery(inner), _when(), False, 4)


def test_parse_naive_time_is_refused():
    xml = TRIP_XML.replace(b"2026-12-22T06:26:00Z", b"2026-12-22T06:26:00")
    with pytest.raises(ValueError):
        parse_trip_response(xml, _when(), False, 4)


@pytest.mark.parametrize(
    ("raw", "minutes"),
    [("PT5M", 5), ("PT3M30S", 4), ("PT1H2M", 62), ("P1DT1M", 1441), ("PT0S", 0), ("PT20S", 1)],
)
def test_duration_minutes(raw, minutes):
    assert duration_minutes(raw) == minutes


@pytest.mark.parametrize("raw", ["", "P", "PT", "5M", "PTM"])
def test_duration_minutes_rejects_garbage(raw):
    with pytest.raises(ValueError):
        duration_minutes(raw)


# --- route --------------------------------------------------------------------


def test_trips_route_shape(client, monkeypatch):
    seen: list[httpx.Request] = []
    _ojp_answer(monkeypatch, seen=seen)
    resp = client.post("/v1/trips", json=BODY)
    assert resp.status_code == 200
    data = resp.json()
    assert set(data) == {"fetched_at", "trips"}
    assert len(data["trips"]) == 2
    leg = data["trips"][0]["legs"][0]
    assert leg["watch_ref"]["operating_day"] == "2026-12-22"
    assert leg["board"]["scheduled_time"] == "2026-12-22T06:23:00Z"
    # Stop identifiers go to OJP in the XML body, never in the URL.
    assert len(seen) == 1
    # A margin above `limit` (4): OJP may add a trip before the wished time.
    assert b"<NumberOfResults>6</NumberOfResults>" in seen[0].content
    assert ORIGIN not in str(seen[0].url)
    assert ORIGIN.encode() in seen[0].content


def test_trips_route_rejects_get(client, monkeypatch):
    _ojp_answer(monkeypatch)
    assert client.get("/v1/trips").status_code == 405


@pytest.mark.parametrize(
    "body",
    [
        {**BODY, "datetime": "2026-12-22T07:00:00"},  # no offset
        {**BODY, "limit": 7},
        {**BODY, "limit": 0},
        {**BODY, "origin": "8570187\n"},
        {**BODY, "origin": "a b"},
        {**BODY, "origin": "x" * 101},
        {**BODY, "name": "Maison"},  # unknown field
        {"origin": ORIGIN},
    ],
)
def test_trips_route_validation_never_echoes_input(client, monkeypatch, body):
    _ojp_answer(monkeypatch)
    resp = client.post("/v1/trips", json=body)
    assert resp.status_code == 422
    assert ORIGIN not in resp.text
    assert "Maison" not in resp.text
    for err in resp.json()["detail"]:
        assert set(err) == {"loc", "type", "msg"}


def test_other_routes_keep_default_validation_errors(client):
    resp = client.get("/v1/stops/search", params={"q": "a"})
    assert resp.status_code == 422
    assert "input" in resp.json()["detail"][0]


def test_trips_same_stop(client, monkeypatch):
    _ojp_answer(monkeypatch)
    resp = client.post("/v1/trips", json={**BODY, "destination": ORIGIN})
    assert resp.status_code == 422
    assert resp.json() == {"detail": "same_stop"}


@pytest.mark.parametrize(
    "when",
    ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:00-01:00"],
)
def test_trips_extreme_dates_are_422(client, monkeypatch, when):
    _ojp_answer(monkeypatch)
    resp = client.post("/v1/trips", json={**BODY, "datetime": when})
    assert resp.status_code == 422
    assert resp.json() == {"detail": "date_out_of_range"}


def test_trips_date_window_uses_real_clock(client, monkeypatch):
    monkeypatch.setattr(main, "TRIPS_PAST", timedelta(days=1))
    monkeypatch.setattr(main, "TRIPS_FUTURE", timedelta(days=400))
    _ojp_answer(monkeypatch, content=NO_TRIP_XML)
    now = datetime.now(UTC)
    for delta, status in ((-2, 422), (0, 200), (399, 200), (401, 422)):
        when = (now + timedelta(days=delta)).isoformat()
        assert client.post("/v1/trips", json={**BODY, "datetime": when}).status_code == status


def test_trips_unknown_stop_from_ojp(client, monkeypatch):
    _ojp_answer(monkeypatch, content=NO_TRIP_XML.replace(b"TRIP_NOTRIPFOUND", b"TRIP_ORIGINUNKNOWN"))
    resp = client.post("/v1/trips", json=BODY)
    assert resp.status_code == 422
    assert resp.json() == {"detail": "unknown_stop"}


def test_trips_no_trip_found(client, monkeypatch):
    _ojp_answer(monkeypatch, content=NO_TRIP_XML)
    resp = client.post("/v1/trips", json=BODY)
    assert resp.status_code == 200
    assert resp.json()["trips"] == []


@pytest.mark.parametrize(
    ("status", "content"),
    [(500, b"<html>OJP down " + ORIGIN.encode() + b"</html>"), (200, b"not xml"), (200, b"<OJP/>")],
)
def test_trips_upstream_error_is_generic(client, monkeypatch, status, content):
    _ojp_answer(monkeypatch, status=status, content=content)
    resp = client.post("/v1/trips", json=BODY)
    assert resp.status_code == 502
    assert resp.json() == {"detail": "upstream_unavailable"}


def test_trips_rate_limited(client, monkeypatch):
    _ojp_answer(monkeypatch)
    monkeypatch.setattr(main.limiter, "limit", 1)
    assert client.post("/v1/trips", json=BODY).status_code == 200
    resp = client.post("/v1/trips", json=BODY)
    assert resp.status_code == 429
    assert resp.headers["Retry-After"]


LOGGERS = ["", "app", "app.trips", "app.ojp_client", "httpx", "httpcore", "uvicorn", "uvicorn.error", "uvicorn.access", "fastapi"]


@pytest.mark.parametrize(
    ("status", "content", "body"),
    [
        (200, TRIP_XML, BODY),
        (200, NO_TRIP_XML.replace(b"TRIP_NOTRIPFOUND", b"TRIP_OTHER"), BODY),
        (200, NO_TRIP_XML.replace(b"TRIP_NOTRIPFOUND", b"TRIP_ORIGINUNKNOWN"), BODY),
        (503, b"busy", BODY),
        (200, b"not xml", BODY),
        (200, TRIP_XML, {**BODY, "datetime": "2026-12-22T07:00:00"}),
    ],
)
def test_trip_fields_and_ojp_xml_never_logged(client, monkeypatch, caplog, status, content, body):
    """Every logger at DEBUG, the real httpx stack: nothing from the body nor
    from the OJP XML reaches a log record. The access log of uvicorn is not
    run by TestClient: it logs the path only (no body), see README."""
    _ojp_answer(monkeypatch, status=status, content=content)
    levels = {name: logging.getLogger(name).level for name in LOGGERS}
    try:
        for name in LOGGERS:
            logging.getLogger(name).setLevel(logging.DEBUG)
        with caplog.at_level(logging.DEBUG):
            client.post("/v1/trips", json=body)
    finally:
        for name, level in levels.items():
            logging.getLogger(name).setLevel(level)
    logged = "\n".join(
        f"{r.name} {r.getMessage()} {r.exc_text or ''}" for r in caplog.records
    )
    # The real httpx stack ran (so its DEBUG records were capturable).
    assert any(r.name.startswith("httpcore") or r.name.startswith("httpx") for r in caplog.records) or body is not BODY
    for secret in (ORIGIN, DESTINATION, "Oulens", "<OJP", "StopPlaceRef", "TRIP_"):
        assert secret not in logged


def test_transfers_computed_when_missing():
    xml = TRIP_XML.replace(b"<Transfers>1</Transfers>", b"")
    first = parse_trip_response(xml, _when(), False, 4)[0]
    assert first.transfers == 1
