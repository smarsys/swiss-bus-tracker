import logging
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from lxml import etree

from app import main
from app.nearby import (
    OJP_RESULTS,
    build_nearby_request,
    distance_m,
    parse_nearby_response,
    round_point,
)

LAUSANNE_XML = (Path(__file__).parent / "fixtures" / "location_lausanne_real.xml").read_bytes()
PATH = "/v1/stops/nearby"
# Exact points on purpose: their digits must not go further than the relay.
LAT, LON = 46.516612, 6.629087
CENTER = (46.517, 6.629)
BODY = {"lat": LAT, "lon": LON, "radius_m": 300}

NS = b'xmlns="http://www.vdv.de/ojp" xmlns:siri="http://www.siri.org.uk/siri"'


def _delivery(inner: bytes = b"", before: bytes = b"") -> bytes:
    return (
        b"<OJP " + NS + b' version="2.0"><OJPResponse><siri:ServiceDelivery>' + before
        + b"<OJPLocationInformationDelivery>" + inner
        + b"</OJPLocationInformationDelivery></siri:ServiceDelivery></OJPResponse></OJP>"
    )


def _place(ref="1", name="Stop", lat="46.517", lon="6.629", modes=("bus",)) -> bytes:
    mode_xml = "".join(f"<Mode><PtMode>{m}</PtMode></Mode>" for m in modes)
    return (
        f"<PlaceResult><Place><StopPlace><StopPlaceRef>{ref}</StopPlaceRef>"
        f"<StopPlaceName><Text>{name}</Text></StopPlaceName></StopPlace>"
        f"<Name><Text>{name} (Town)</Text></Name><GeoPosition><siri:Longitude>{lon}</siri:Longitude>"
        f"<siri:Latitude>{lat}</siri:Latitude></GeoPosition>{mode_xml}</Place>"
        "<Complete>true</Complete></PlaceResult>"
    ).encode()


NO_RESULTS = _delivery(
    b"<siri:ErrorCondition><LocationProblemType>LOCATION_NORESULTS</LocationProblemType>"
    b"</siri:ErrorCondition>"
)


@pytest.fixture(autouse=True)
def clean_state():
    main.limiter.reset()
    yield
    main.limiter.reset()


@pytest.fixture
def client():
    return TestClient(main.app, raise_server_exceptions=False)


def _ojp_answer(monkeypatch, status: int = 200, content: bytes = LAUSANNE_XML):
    """Real httpx stack with a mock transport. Returns the requests sent."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, content=content)

    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return seen


# --- request ------------------------------------------------------------------


def test_request_builder_rounds_and_follows_the_schema_order():
    xml = build_nearby_request(LAT, LON, 300)
    root = etree.fromstring(xml.encode())
    names = [etree.QName(el).localname for el in root.iter()]
    start = names.index("InitialInput")
    assert names[start:] == [
        "InitialInput", "GeoRestriction", "Circle", "Center", "Longitude", "Latitude", "Radius",
        "Restrictions", "Type", "NumberOfResults", "IncludePtModes",
    ]
    assert root.findtext(".//{*}Longitude") == "6.629"
    assert root.findtext(".//{*}Latitude") == "46.517"
    assert root.findtext(".//{*}Radius") == "300"
    assert root.findtext(".//{*}Type") == "stop"
    assert "46.5166" not in xml and "6.62908" not in xml


def test_whole_degrees_keep_three_decimals():
    xml = build_nearby_request(46, 7, 100)
    assert ">46.000<" in xml and ">7.000<" in xml


# --- parsing ------------------------------------------------------------------


def test_parse_real_places_sorted_with_modes():
    stops = parse_nearby_response(LAUSANNE_XML, CENTER, 600)
    # The answer lists them by match (Lausanne, Grey is second): here by distance.
    assert [s.model_dump() for s in stops] == [
        {"stop_ref": "8501120", "name": "Lausanne", "distance_m": 24, "modes": ["train"]},
        {"stop_ref": "8592050", "name": "Lausanne, gare", "distance_m": 84, "modes": ["metro", "bus"]},
        {"stop_ref": "8501181", "name": "Lausanne-Flon", "distance_m": 435, "modes": ["train"]},
        {"stop_ref": "8592024", "name": "Lausanne, Cour", "distance_m": 551, "modes": ["bus"]},
    ]
    assert [s.name for s in parse_nearby_response(LAUSANNE_XML, CENTER, 300)] == [
        "Lausanne", "Lausanne, gare",
    ]


def test_distance():
    assert distance_m((46.5, 6.6), (46.5, 6.6)) == 0
    assert distance_m((46.0, 7.0), (47.0, 7.0)) == pytest.approx(111_195, abs=1)
    assert distance_m((46.517, 6.629), (46.517, 6.630)) == pytest.approx(77, abs=1)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("trolleybusService", "bus"), ("trolleyBusService", "bus"), ("coach", "bus"),
        ("tramService", "tram"), ("underground", "metro"), ("metroService", "metro"),
        ("railwayService", "train"), ("suburbanRailwayService", "train"), ("rackRailService", "train"),
        ("funicular", "other"), ("water", "other"), ("undefinedModeOfTransport", "other"),
    ],
)
def test_modes(raw, expected):
    [stop] = parse_nearby_response(_delivery(_place(modes=(raw,))), CENTER, 300)
    assert stop.modes == [expected]


def test_modes_not_given_or_repeated():
    [stop] = parse_nearby_response(_delivery(_place(modes=())), CENTER, 300)
    assert stop.modes == []
    [stop] = parse_nearby_response(_delivery(_place(modes=("bus", "coach", "rail"))), CENTER, 300)
    assert stop.modes == ["train", "bus"]


def test_at_most_twenty_nearest_without_duplicates():
    places = [_place(ref=str(i), lat=f"{46.517 + i * 0.0001:.4f}") for i in reversed(range(25))]
    stops = parse_nearby_response(_delivery(b"".join(places + places[:3])), CENTER, 1000)
    assert [s.stop_ref for s in stops] == [str(i) for i in range(20)]


@pytest.mark.parametrize("xml", [_delivery(), NO_RESULTS, _delivery(b"<siri:Status>true</siri:Status>")])
def test_no_stop_is_an_empty_list(xml):
    assert parse_nearby_response(xml, CENTER, 100) == []


@pytest.mark.parametrize(
    "xml",
    [
        b"<OJP/>",
        _delivery(b"<siri:Status>false</siri:Status>"),
        _delivery(before=b"<siri:Status>false</siri:Status>"),
        NO_RESULTS.replace(b"LOCATION_NORESULTS", b"LOCATION_UNSUPPORTEDCOMBINATION"),
        _delivery(b"<ErrorCondition><OJPGenericProblemType>OJPGENERIC_OTHER</OJPGenericProblemType></ErrorCondition>"),
        _delivery(b"<siri:ErrorCondition><siri:OtherError><siri:ErrorText>oops</siri:ErrorText></siri:OtherError></siri:ErrorCondition>"),
        # Places, but none usable, or all far away: the circle was not applied.
        _delivery(_place(lat="")),
        _delivery(_place(ref="")),
        _delivery(_place(lat="47.4")),
        _delivery(_place(lat="46.5215")),  # 500 m away
        _delivery(_place(lat="") + _place(ref="2", lat="46.5198")),  # unusable + just past the edge
        _delivery(b"<PlaceResult><Complete>true</Complete></PlaceResult>"),
        _delivery(_place(lat="north")),
    ],
)
def test_a_failure_is_never_an_empty_list(xml):
    with pytest.raises(ValueError):
        parse_nearby_response(xml, CENTER, 300)


def test_places_just_past_the_edge_are_no_stop():
    # 311 m from the centre: OJP may measure a little differently.
    assert parse_nearby_response(_delivery(_place(lat="46.5198")), CENTER, 300) == []


def test_a_repeated_stop_keeps_its_nearest_position():
    xml = _delivery(_place(lat="46.5173") + _place(lat="46.5190"))
    [stop] = parse_nearby_response(xml, CENTER, 300)
    assert stop.distance_m == 33


def test_an_unusable_place_does_not_hide_the_others():
    xml = _delivery(_place(ref="", name="broken") + _place(ref="2"))
    assert [s.stop_ref for s in parse_nearby_response(xml, CENTER, 300)] == ["2"]


def test_full_answer_is_said_in_the_log(caplog):
    xml = _delivery(b"".join(_place(ref=str(i)) for i in range(OJP_RESULTS)))
    parse_nearby_response(xml, CENTER, 300)
    assert "answer full" in caplog.text


# --- route --------------------------------------------------------------------


def test_route_rounds_the_point_before_ojp(client, monkeypatch):
    seen = _ojp_answer(monkeypatch)
    resp = client.post(PATH, json=BODY)
    assert resp.status_code == 200
    assert [s["stop_ref"] for s in resp.json()["stops"]] == ["8501120", "8592050"]
    assert set(resp.json()["stops"][0]) == {"stop_ref", "name", "distance_m", "modes"}
    [request] = seen
    assert b"<siri:Latitude>46.517</siri:Latitude>" in request.content
    assert b"<siri:Longitude>6.629</siri:Longitude>" in request.content
    for exact in (str(LAT), str(LON)):
        assert exact.encode() not in request.content
    assert "46.5" not in str(request.url)


def test_route_default_radius_and_no_cache(client, monkeypatch):
    seen = _ojp_answer(monkeypatch)
    for _ in range(2):
        assert client.post(PATH, json={"lat": LAT, "lon": LON}).status_code == 200
    # Twice the same point, two requests: nothing was kept.
    assert len(seen) == 2
    assert b"<Radius>300</Radius>" in seen[0].content


@pytest.mark.parametrize(
    ("lat", "lon", "status"),
    [
        (45.7, 5.8, 200), (47.9, 10.6, 200), (45.6996, 7, 200),
        (45.699, 7, 422), (47.901, 7, 422), (46.5, 5.799, 422), (46.5, 10.601, 422),
    ],
)
def test_area(client, monkeypatch, lat, lon, status):
    seen = _ojp_answer(monkeypatch, content=NO_RESULTS)
    resp = client.post(PATH, json={"lat": lat, "lon": lon})
    assert resp.status_code == status
    if status == 422:
        assert resp.json() == {"detail": "outside_area"}
        assert seen == []


@pytest.mark.parametrize(
    "raw",
    [
        '{"lat": 46.516612, "lon": 6.629087, "radius_m": 99}',
        '{"lat": 46.516612, "lon": 6.629087, "radius_m": 1001}',
        '{"lat": 46.516612, "lon": 6.629087, "name": "Maison"}',
        '{"lat": 46.516612}',
        '{"lat": NaN, "lon": 6.629087}',
        '{"lat": 46.516612, "lon": Infinity}',
        '{"lat": 146.516612, "lon": 6.629087}',
        '{"lat": 46.516612, "lon": 6.629087',
        # A lone surrogate as a field name: the 422 itself must not fail.
        '{"lat": 46.516612, "\\ud800": 1}',
    ],
)
def test_validation_never_echoes_input(client, monkeypatch, raw):
    seen = _ojp_answer(monkeypatch)
    resp = client.post(PATH, content=raw, headers={"content-type": "application/json"})
    assert resp.status_code == 422
    assert seen == []
    for value in ("46.5166", "6.6290", "Maison"):
        assert value not in resp.text
    for err in resp.json()["detail"]:
        assert set(err) == {"loc", "type", "msg"}


def test_get_is_refused(client):
    assert client.get(PATH).status_code == 405


@pytest.mark.parametrize(
    ("status", "content"), [(500, b"down"), (200, b"not xml"), (200, b"<OJP/>")]
)
def test_upstream_error_is_generic(client, monkeypatch, status, content):
    _ojp_answer(monkeypatch, status=status, content=content)
    resp = client.post(PATH, json=BODY)
    assert resp.status_code == 502
    assert resp.json() == {"detail": "upstream_unavailable"}


def test_rate_limited(client, monkeypatch):
    _ojp_answer(monkeypatch)
    monkeypatch.setattr(main.limiter, "limit", 1)
    assert client.post(PATH, json=BODY).status_code == 200
    resp = client.post(PATH, json=BODY)
    assert resp.status_code == 429
    assert resp.headers["Retry-After"]


LOGGERS = [
    "", "app", "app.nearby", "app.ojp_client", "httpx", "httpcore", "uvicorn", "uvicorn.error",
    "uvicorn.access", "fastapi",
]


@pytest.mark.parametrize(
    ("status", "content", "body"),
    [
        (200, LAUSANNE_XML, BODY),
        (200, NO_RESULTS, BODY),
        (200, NO_RESULTS.replace(b"NORESULTS", b"OTHER"), BODY),
        (200, _delivery(_place() * OJP_RESULTS), BODY),
        (503, b"busy", BODY),
        (200, b"not xml", BODY),
        (200, LAUSANNE_XML, {**BODY, "radius_m": 5}),
        (200, LAUSANNE_XML, {**BODY, "lat": 40.123456}),
    ],
)
def test_position_and_stops_never_logged(client, monkeypatch, caplog, status, content, body):
    """Every logger at DEBUG, the real httpx stack. The access log of uvicorn
    is not run by TestClient: it logs the path only (no body), see README."""
    _ojp_answer(monkeypatch, status=status, content=content)
    levels = {name: logging.getLogger(name).level for name in LOGGERS}
    try:
        for name in LOGGERS:
            logging.getLogger(name).setLevel(logging.DEBUG)
        with caplog.at_level(logging.DEBUG):
            client.post(PATH, json=body)
    finally:
        for name, level in levels.items():
            logging.getLogger(name).setLevel(level)
    logged = "\n".join(f"{r.name} {r.getMessage()} {r.exc_text or ''}" for r in caplog.records)
    # Something was capturable: the test client itself logs through httpx.
    assert caplog.records
    lat, lon = round_point(body["lat"], body["lon"])
    for secret in (str(body["lat"]), str(body["lon"]), str(lat), str(lon), "Lausanne", "85011", "<OJP"):
        assert secret not in logged
