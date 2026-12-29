"""POST /v1/departures: the stop in the body, for stops around the user."""

import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from app.models import Departure

PATH = "/v1/departures"
REF = "ch:1:sloid:92050:0:1"


@pytest.fixture(autouse=True)
def clean_state():
    main.limiter.reset()
    main.cache.clear()
    yield
    main.limiter.reset()
    main.cache.clear()


@pytest.fixture
def client():
    return TestClient(main.app, raise_server_exceptions=False)


def _departure() -> Departure:
    now = datetime.now(UTC)
    return Departure(
        line="M2",
        destination="Croisettes",
        scheduled_time=now + timedelta(minutes=5),
        estimated_time=None,
        delay_minutes=0,
        status="scheduled",
        already_passed=False,
        stop_name="Lausanne-Flon",
        mode="metro",
        onward_stops=[],
    )


def test_same_answer_and_same_cache_as_the_get(client):
    with patch("app.main.get_stop_events", new_callable=AsyncMock) as mock:
        mock.return_value = [_departure()]
        posted = client.post(PATH, json={"stop_ref": REF, "window_min": 120, "limit": 50})
        got = client.get(PATH, params={"stop_ref": REF, "window_min": 120, "limit": 50})
    assert posted.status_code == 200
    assert posted.json()["departures"][0]["line"] == "M2"
    assert posted.json() == got.json()
    mock.assert_awaited_once_with(REF, 120, main.OJP_FETCH_SIZE)


@pytest.mark.parametrize(
    "body",
    [
        {"stop_ref": "secret stop"},
        {"stop_ref": ""},
        {"stop_ref": REF, "limit": 51},
        {"stop_ref": REF, "window_min": 361},
        {"stop_ref": REF, "lat": 46.516612},
        {},
    ],
)
def test_validation_never_echoes_input(client, body):
    resp = client.post(PATH, json=body)
    assert resp.status_code == 422
    for error in resp.json()["detail"]:
        assert set(error) == {"loc", "type", "msg"}
    for secret in ("secret stop", REF, "46.516612"):
        assert secret not in resp.text


def test_the_get_keeps_its_own_validation_answer(client):
    detail = client.get(PATH).json()["detail"]
    assert "input" in detail[0]


@pytest.mark.parametrize(("status", "content"), [(503, b"busy"), (200, b"not xml")])
def test_upstream_error_is_generic_and_the_stop_never_logged(
    client, monkeypatch, caplog, status, content
):
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        transport = httpx.MockTransport(lambda _: httpx.Response(status, content=content))
        return real_client(*args, **{**kwargs, "transport": transport})

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    with caplog.at_level(logging.DEBUG):
        resp = client.post(PATH, json={"stop_ref": REF})
    assert resp.status_code == 502
    assert resp.json() == {"detail": "upstream_unavailable"}
    assert caplog.records
    assert REF not in "\n".join(f"{r.getMessage()} {r.exc_text or ''}" for r in caplog.records)


def test_rate_limited(client, monkeypatch):
    monkeypatch.setattr(main.limiter, "limit", 1)
    client.post(PATH, json={})
    assert client.post(PATH, json={}).status_code == 429
