import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from app.logsetup import IpAnonymizingFilter, anonymize_ip, configure_logging
from app.models import Departure, DepartureStatus, StopMatch
from app.ojp_client import (
    OJPError,
    build_location_request,
    build_stop_event_request,
    get_stop_events,
    search_stops,
)
from app.ratelimit import SlidingWindowLimiter, client_key

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def clean_state():
    main.cache.clear()
    main.stop_search_cache.clear()
    main.limiter.reset()
    yield
    main.cache.clear()
    main.stop_search_cache.clear()
    main.limiter.reset()


@pytest.fixture
def client():
    return TestClient(main.app)


def _departure(line: str = "S1", minutes: int = 5) -> Departure:
    return Departure(
        line=line,
        destination="Yverdon-les-Bains",
        scheduled_time=datetime.now(UTC) + timedelta(minutes=minutes),
        status=DepartureStatus.delayed,
        delay_minutes=3,
        mode="rail",
        onward_stops=["Chavornay", "Yverdon-les-Bains"],
    )


# --- rate limiting -----------------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_limiter_blocks_after_limit_and_window_slides():
    clock = FakeClock()
    limiter = SlidingWindowLimiter(3, clock=clock)
    assert [limiter.check("a") for _ in range(3)] == [None, None, None]
    retry = limiter.check("a")
    assert retry == pytest.approx(60.0)
    assert limiter.check("b") is None  # other clients unaffected
    clock.now += 59.0
    assert limiter.check("a") == pytest.approx(1.0)
    clock.now += 1.0
    assert limiter.check("a") is None


def test_limiter_disabled_with_zero():
    limiter = SlidingWindowLimiter(0)
    assert all(limiter.check("a") is None for _ in range(1000))


def test_limiter_prunes_idle_clients():
    clock = FakeClock()
    limiter = SlidingWindowLimiter(5, clock=clock)
    for i in range(500):
        limiter.check(f"client-{i}")
    clock.now += 61.0
    for _ in range(500):
        limiter.check("steady")
    assert len(limiter) == 1


def test_http_429_after_limit(client, monkeypatch):
    monkeypatch.setattr(main.limiter, "limit", 3)
    with patch("app.main.get_stop_events", new_callable=AsyncMock) as mock:
        mock.return_value = [_departure()]
        codes = [client.get("/v1/departures?stop_ref=8504200").status_code for _ in range(4)]
        legacy = client.get("/api/departures?stopRef=8504200")
    assert codes == [200, 200, 200, 429]
    assert legacy.status_code == 429  # PWA routes share the limit
    blocked = client.get("/v1/departures?stop_ref=8504200")
    assert blocked.json() == {"detail": "rate_limited"}
    assert 1 <= int(blocked.headers["Retry-After"]) <= 60


def test_health_and_static_not_rate_limited(client, monkeypatch):
    monkeypatch.setattr(main.limiter, "limit", 1)
    assert all(client.get("/health").status_code == 200 for _ in range(5))


def test_forged_forwarded_for_does_not_reset_bucket(client, monkeypatch):
    """With one trusted proxy, only the rightmost X-Forwarded-For entry counts:
    a client rotating the left part stays in the same bucket."""
    monkeypatch.setattr(main.limiter, "limit", 2)
    monkeypatch.setattr(main, "RATE_LIMIT_PROXY_HOPS", 1)
    with patch("app.main.get_stop_events", new_callable=AsyncMock) as mock:
        mock.return_value = []
        codes = [
            client.get(
                "/v1/departures?stop_ref=1",
                headers={"X-Forwarded-For": f"10.0.0.{i}, 198.51.100.7"},
            ).status_code
            for i in range(3)
        ]
    assert codes == [200, 200, 429]


def test_client_key_selection():
    xff = {"x-forwarded-for": "1.1.1.1, 203.0.113.9, 10.0.0.2"}
    assert client_key(xff, "10.0.0.3", 1) == "10.0.0.2"
    assert client_key(xff, "10.0.0.3", 2) == "203.0.113.9"
    assert client_key({}, "192.0.2.4", 1) == "192.0.2.4"
    assert client_key(xff, "192.0.2.4", 0) == "192.0.2.4"
    assert client_key({}, None, 1) == "unknown"
    # IPv6 clients are grouped per /64.
    assert client_key({}, "2001:db8:1:2:aaaa::1", 0) == client_key({}, "2001:db8:1:2:bbbb::9", 0)
    assert client_key({}, "2001:db8:1:2::1", 0) != client_key({}, "2001:db8:1:3::1", 0)


# --- logging -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("203.0.113.57:51234", "203.0.113.0"),
        ("203.0.113.57", "203.0.113.0"),
        ("2001:db8:85a3:8d3:1319:8a2e:370:7348:443", "2001:db8:85a3::"),
        ("[2001:db8:85a3::7348]:443", "2001:db8:85a3::"),
        ("2001:db8:85a3::7348", "2001:db8:85a3::"),
        ("::ffff:198.51.100.23:80", "198.51.100.0"),
        ("", "-"),
        ("not-an-ip:80", "-"),
        ("<script>", "-"),
    ],
)
def test_anonymize_ip(raw, expected):
    assert anonymize_ip(raw) == expected


def test_access_log_filter_truncates_client_address():
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0,
        '%s - "%s %s HTTP/%s" %d', ("203.0.113.57:51234", "GET", "/v1/departures", "1.1", 200), None,
    )
    assert IpAnonymizingFilter().filter(record) is True
    message = record.getMessage()
    assert "203.0.113.57" not in message
    assert message.startswith("203.0.113.0 - ")


def test_access_log_filter_never_raises():
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "%s", (object(),), None)
    assert IpAnonymizingFilter().filter(record) is True
    record.getMessage()


def test_logging_defaults_to_info_with_access_filter(monkeypatch):
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    configure_logging()
    assert logging.getLogger().level == logging.INFO
    assert logging.getLogger("httpx").level >= logging.WARNING
    filters = logging.getLogger("uvicorn.access").filters
    assert sum(isinstance(f, IpAnonymizingFilter) for f in filters) == 1


@pytest.mark.asyncio
async def test_ojp_xml_is_never_logged(caplog, monkeypatch):
    sent = {}

    async def fake_post(self, url, content=None, headers=None):
        sent["body"] = content
        return httpx.Response(200, content=b"<OJP xmlns='http://www.vdv.de/ojp'/>")

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    with caplog.at_level(logging.DEBUG):
        await search_stops("Yverdon", 8)
        await get_stop_events("8504200", 60, 10)
    assert sent["body"]
    assert "<OJP" not in caplog.text
    assert "StopPlaceRef" not in caplog.text


# --- debug route ---------------------------------------------------------------


def test_debug_route_hidden_by_default(client, monkeypatch):
    monkeypatch.delenv("ENABLE_DEBUG_ENDPOINTS", raising=False)
    assert client.get("/api/debug/now").status_code == 404
    assert "/api/debug/now" not in client.get("/openapi.json").json()["paths"]


def test_debug_route_opt_in(client, monkeypatch):
    monkeypatch.setenv("ENABLE_DEBUG_ENDPOINTS", "1")
    assert client.get("/api/debug/now").status_code == 200


# --- v1 shapes -------------------------------------------------------------------


def test_v1_stop_search_shape_and_cache(client):
    stops = [StopMatch(stop_ref="8504200", name="Yverdon-les-Bains", locality="Yverdon-les-Bains")]
    with patch("app.main.search_stops", new_callable=AsyncMock) as mock:
        mock.return_value = stops
        first = client.get("/v1/stops/search?q=Yverdon")
        second = client.get("/v1/stops/search?q=yverdon")
    assert first.status_code == 200
    body = first.json()
    assert body == {
        "stops": [
            {"stop_ref": "8504200", "name": "Yverdon-les-Bains", "locality": "Yverdon-les-Bains",
             "lat": 0.0, "lon": 0.0}
        ]
    }
    assert second.json() == body
    mock.assert_awaited_once_with("Yverdon", 8)


def test_v1_stop_search_validation(client):
    assert client.get("/v1/stops/search?q=a").status_code == 422
    assert client.get("/v1/stops/search?q=%20a%20").status_code == 422
    assert client.get("/v1/stops/search?q=ab%01").status_code == 422
    assert client.get("/v1/stops/search?q=" + "a" * 101).status_code == 422
    assert client.get("/v1/stops/search?q=ab&limit=21").status_code == 422


def test_v1_upstream_error_is_generic(client):
    with patch("app.main.search_stops", new_callable=AsyncMock) as mock:
        mock.side_effect = OJPError("OJP returned 500")
        resp = client.get("/v1/stops/search?q=Yverdon")
    assert resp.status_code == 502
    assert resp.json() == {"detail": "upstream_unavailable"}


def test_v1_departures_shape(client):
    with patch("app.main.get_stop_events", new_callable=AsyncMock) as mock:
        mock.return_value = [_departure("S1", 5), _departure("IR15", 10)]
        resp = client.get("/v1/departures?stop_ref=8504200&line=S1")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"stop_ref", "fetched_at", "departures"}
    assert body["stop_ref"] == "8504200"
    fetched = datetime.fromisoformat(body["fetched_at"])
    assert fetched.utcoffset() == timedelta(0)
    [dep] = body["departures"]
    for field in ("line", "destination", "scheduled_time", "estimated_time", "delay_minutes",
                  "status", "already_passed", "stop_name", "mode", "onward_stops"):
        assert field in dep
    assert dep["mode"] == "rail"
    assert dep["delay_minutes"] == 3
    assert dep["onward_stops"] == ["Chavornay", "Yverdon-les-Bains"]


def test_v1_fetched_at_kept_on_cache_hit(client):
    with patch("app.main.get_stop_events", new_callable=AsyncMock) as mock:
        mock.return_value = [_departure()]
        first = client.get("/v1/departures?stop_ref=1").json()["fetched_at"]
        second = client.get("/v1/departures?stop_ref=1").json()["fetched_at"]
    assert first == second
    mock.assert_awaited_once()


def test_legacy_departures_unchanged_shape(client):
    with patch("app.main.get_stop_events", new_callable=AsyncMock) as mock:
        mock.return_value = [_departure()]
        resp = client.get("/api/departures?stopRef=1")
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)


# --- OJP client hardening --------------------------------------------------------


def test_request_builders_escape_user_input():
    from lxml import etree

    xml = build_location_request('a<b & "c"', 8)
    root = etree.fromstring(xml.encode())
    name = root.find(".//{http://www.vdv.de/ojp}InitialInput/{http://www.vdv.de/ojp}Name")
    assert name.text == 'a<b & "c"'
    etree.fromstring(build_stop_event_request("1</StopPlaceRef>", "2026-12-17T00:00:00Z").encode())


@pytest.mark.asyncio
async def test_transport_error_becomes_ojp_error(monkeypatch):
    async def boom(self, *args, **kwargs):
        raise httpx.ConnectTimeout("timeout")

    monkeypatch.setattr(httpx.AsyncClient, "post", boom)
    with pytest.raises(OJPError):
        await search_stops("Yverdon")


@pytest.mark.asyncio
async def test_upstream_body_not_in_error(monkeypatch):
    async def bad(self, *args, **kwargs):
        return httpx.Response(401, text="secret upstream detail")

    monkeypatch.setattr(httpx.AsyncClient, "post", bad)
    with pytest.raises(OJPError) as exc:
        await search_stops("Yverdon")
    assert "secret" not in str(exc.value)


@pytest.mark.asyncio
async def test_unparsable_response_becomes_ojp_error(monkeypatch):
    async def garbage(self, *args, **kwargs):
        return httpx.Response(200, content=b"not xml")

    monkeypatch.setattr(httpx.AsyncClient, "post", garbage)
    with pytest.raises(OJPError):
        await get_stop_events("1")


def test_cache_prunes_expired_entries_and_locks(monkeypatch):
    from app.cache import TTLCache

    cache = TTLCache(ttl_seconds=20)
    for i in range(100):
        cache.set(f"k{i}", i)
        cache.get_lock(f"k{i}")
    now = __import__("time").time() + 21
    monkeypatch.setattr("app.cache.time.time", lambda: now)
    cache.prune()
    assert len(cache) == 0
    assert cache._locks == {}


def test_forged_line_before_proxy_line_is_ignored(client, monkeypatch):
    """A proxy that adds its own X-Forwarded-For line (instead of appending)
    must still win over the client's forged line."""
    monkeypatch.setattr(main.limiter, "limit", 2)
    monkeypatch.setattr(main, "RATE_LIMIT_PROXY_HOPS", 1)
    with patch("app.main.get_stop_events", new_callable=AsyncMock) as mock:
        mock.return_value = []
        codes = [
            client.get(
                "/v1/departures?stop_ref=1",
                headers=[("X-Forwarded-For", f"10.0.0.{i}"), ("X-Forwarded-For", "198.51.100.7")],
            ).status_code
            for i in range(3)
        ]
    assert codes == [200, 200, 429]


@pytest.mark.asyncio
async def test_naive_timestamp_becomes_ojp_error(monkeypatch):
    xml = (FIXTURES / "stop_event_response.xml").read_bytes()
    naive = re.sub(rb"(<TimetabledTime>[^<]*?)(Z|[+-]\d\d:\d\d)(</TimetabledTime>)", rb"\1\3", xml)
    assert naive != xml

    async def fake_post(self, *args, **kwargs):
        return httpx.Response(200, content=naive)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    with pytest.raises(OJPError):
        await get_stop_events("1")


def test_a_cancelled_departure_without_offset_is_an_upstream_error_not_a_500(client, monkeypatch):
    xml = (FIXTURES / "stop_event_response.xml").read_bytes()
    xml = xml.replace(b"<Cancelled>false</Cancelled>", b"<Cancelled>true</Cancelled>")
    naive = re.sub(
        rb"(<(Timetabled|Estimated)Time>[^<]*?)(Z|[+-]\d\d:\d\d)(</(Timetabled|Estimated)Time>)",
        rb"\1\4",
        xml,
    )
    assert naive != xml

    async def fake_post(self, *args, **kwargs):
        return httpx.Response(200, content=naive)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    response = client.get("/v1/departures", params={"stop_ref": "8570187"})
    assert response.status_code == 502


def test_env_int_falls_back_on_garbage(monkeypatch):
    monkeypatch.setenv("SBT_TEST_INT", "abc")
    assert main._env_int("SBT_TEST_INT", 7) == 7
    monkeypatch.setenv("SBT_TEST_INT", "")
    assert main._env_int("SBT_TEST_INT", 7) == 7
    monkeypatch.setenv("SBT_TEST_INT", "3")
    assert main._env_int("SBT_TEST_INT", 7) == 3
