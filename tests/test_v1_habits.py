"""PUT /v1/habits and what is kept in the database."""

import logging
import sqlite3
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import main
from app.habit_store import HabitStore, Notified, run_key

TOKEN = "ab" * 32
OTHER = "cd" * 32
FCM = "fcm-token_0123456789:abcdefghijklmnopqrstuvwxyz"
NOW = datetime(2026, 4, 21, 10, 0, tzinfo=UTC)
LEG = {
    "line": "425",
    "board_stop_ref": "ch:1:sloid:70187:0:40469",
    "journey_ref": "ojp:96240:_x0020_:R:j26:14",
    "depart_minutes": 751,
}


def habit(habit_id: str = "1", **changes) -> dict:
    return {"id": habit_id, "days": 31, "threshold_min": 3, "legs": [LEG]} | changes


def body(*habits: dict, **changes) -> dict:
    return {"platform": "ios", "token": TOKEN, "habits": list(habits)} | changes


@pytest.fixture
def store(tmp_path, monkeypatch):
    store = HabitStore(str(tmp_path / "habits.db"))
    store.migrate()
    store.beat(datetime.now(UTC))
    monkeypatch.setattr(main, "habit_store", store)
    monkeypatch.setattr(main, "push_senders", {"ios": object()})
    main.limiter.reset()
    yield store
    main.limiter.reset()


@pytest.fixture
def client():
    return TestClient(main.app, raise_server_exceptions=False)


def _tokens(store) -> set[str]:
    with sqlite3.connect(store.path) as db:
        return {t for (t,) in db.execute("SELECT token FROM devices")}


def test_register_edit_and_delete(client, store):
    answer = client.put("/v1/habits", json=body(habit("1"), habit("2", threshold_min=None)))
    assert answer.status_code == 200
    assert answer.json() == {"habits": 2, "push_available": True, "retention_days": 90}
    assert {(g.habit_id, g.threshold_min) for g in store.legs()} == {("1", 3), ("2", None)}

    client.put("/v1/habits", json=body(habit("1", days=96)))
    assert [(g.habit_id, g.days) for g in store.legs()] == [("1", 96)]

    assert client.put("/v1/habits", json=body()).json()["habits"] == 0
    assert store.legs() == [] and _tokens(store) == set()


def test_says_when_no_alert_can_be_sent(client, store):
    answer = client.put("/v1/habits", json=body(habit(), platform="android", token=FCM))
    assert answer.json()["push_available"] is False


def test_says_when_the_watch_is_not_running(client, store):
    store.beat(datetime.now(UTC) - timedelta(minutes=11))
    assert client.put("/v1/habits", json=body(habit())).json()["push_available"] is False
    with sqlite3.connect(store.path) as db:
        db.execute("DELETE FROM heartbeat")
    assert client.put("/v1/habits", json=body(habit())).json()["push_available"] is False


def test_off_without_a_database(client, monkeypatch):
    monkeypatch.setattr(main, "habit_store", None)
    answer = client.put("/v1/habits", json=body(habit()))
    assert (answer.status_code, answer.json()) == (503, {"detail": "habits_unavailable"})


@pytest.mark.parametrize(
    "bad",
    [
        body(habit(), token="not-a-token"),
        body(habit(), platform="web"),
        body(habit(), name="Alice"),
        body(habit(days=0)),
        body(habit(legs=[])),
        body(habit(legs=[LEG | {"depart_minutes": 2880}])),
        body(habit("1"), habit("1")),
        body(*[habit(str(i)) for i in range(51)]),
    ],
)
def test_refuses_without_echo_or_trace(client, store, bad, caplog):
    caplog.set_level(logging.DEBUG)
    answer = client.put("/v1/habits", json=bad)
    assert answer.status_code == 422
    for secret in (TOKEN, "not-a-token", "Alice", LEG["journey_ref"]):
        assert secret not in answer.text
        assert secret not in caplog.text
    assert store.legs() == []


def test_a_database_failure_is_a_503_without_details(client, store, monkeypatch, caplog):
    def broken(*_):
        raise sqlite3.OperationalError(f"disk I/O error near {TOKEN}")

    monkeypatch.setattr(store, "sync", broken)
    answer = client.put("/v1/habits", json=body(habit()))
    assert answer.status_code == 503
    assert TOKEN not in caplog.text and TOKEN not in answer.text


def _notified(store, leg, day: date) -> Notified | None:
    return store.notified().get(run_key(leg, day))


def _sync(store, payload: dict, at: datetime = NOW) -> None:
    store.sync(main.HabitsSyncBody.model_validate(payload), at)


def test_a_sync_never_forgets_what_was_told(store):
    _sync(store, body(habit()))
    (leg,) = store.legs()
    store.record(leg, date(2026, 4, 21), Notified("delayed", 4))
    # Opening the app from the alert syncs again: same leg, new threshold.
    _sync(store, body(habit(threshold_min=5)))
    (leg,) = store.legs()
    assert _notified(store, leg, date(2026, 4, 21)) == Notified("delayed", 4)
    assert _notified(store, leg, date(2026, 4, 22)) is None
    # Another departure is another story.
    _sync(store, body(habit(legs=[LEG | {"depart_minutes": 781}])))
    assert _notified(store, store.legs()[0], date(2026, 4, 21)) is None


def test_a_renewed_token_replaces_the_old_one(store):
    _sync(store, body(habit()))
    store.record(store.legs()[0], date(2026, 4, 21), Notified("cancelled", 0))
    _sync(store, body(habit(), token=OTHER, previous_token=TOKEN))
    assert _tokens(store) == {OTHER}
    (leg,) = store.legs()
    assert _notified(store, leg, date(2026, 4, 21)) == Notified("cancelled", 0)
    # The same request again (our answer was lost): nothing is forgotten.
    _sync(store, body(habit(), token=OTHER, previous_token=TOKEN))
    assert _notified(store, leg, date(2026, 4, 21)) == Notified("cancelled", 0)
    # Turning the alerts off with both tokens leaves nothing.
    _sync(store, body(token=TOKEN, previous_token=OTHER))
    assert _tokens(store) == set()


def test_erased_after_90_days_without_contact(store):
    _sync(store, body(habit()), NOW)
    _sync(store, body(habit(), token=OTHER), NOW + timedelta(days=1))
    assert store.purge(NOW + timedelta(days=90)) == 0
    assert store.purge(NOW + timedelta(days=90, seconds=1)) == 1
    assert _tokens(store) == {OTHER}
    # Any sync counts as a contact.
    _sync(store, body(habit(), token=OTHER), NOW + timedelta(days=80))
    assert store.purge(NOW + timedelta(days=150)) == 0


def test_a_gone_token_is_erased_unless_it_came_back(store):
    _sync(store, body(habit()), NOW)
    store.forget_token(TOKEN, NOW - timedelta(hours=1))
    assert _tokens(store) == {TOKEN}
    store.forget_token(TOKEN, NOW + timedelta(hours=1))
    assert _tokens(store) == set()


def test_nothing_readable_stays_in_the_file_after_erasure(store):
    _sync(store, body(habit()))
    _sync(store, body())
    with open(store.path, "rb") as f:
        content = f.read()
    assert TOKEN.encode() not in content and LEG["journey_ref"].encode() not in content


def test_recording_for_an_erased_device_keeps_nothing(store):
    _sync(store, body(habit()))
    (leg,) = store.legs()
    _sync(store, body())
    store.record(leg, date(2026, 4, 21), Notified("delayed", 4))
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM sent").fetchone() == (0,)


def test_a_newer_database_is_never_touched(store):
    with sqlite3.connect(store.path) as db:
        db.execute("PRAGMA user_version = 99")
    with pytest.raises(RuntimeError):
        store.migrate()


def test_startup_with_and_without_configuration(tmp_path, monkeypatch):
    for name in ("HABITS_DB_PATH", "APNS_PRIVATE_KEY", "FCM_SERVICE_ACCOUNT_JSON"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(main, "habit_store", None)
    monkeypatch.setattr(main, "push_senders", {})
    with TestClient(main.app) as client:
        assert client.get("/health").status_code == 200
        assert client.put("/v1/habits", json=body(habit())).status_code == 503
    # An unusable path turns the watch off, not the timetable.
    monkeypatch.setenv("HABITS_DB_PATH", str(tmp_path / "missing" / "habits.db"))
    with TestClient(main.app) as client:
        assert client.get("/health").status_code == 200
        assert client.put("/v1/habits", json=body(habit())).status_code == 503
    monkeypatch.setenv("HABITS_DB_PATH", str(tmp_path / "habits.db"))
    with TestClient(main.app) as client:
        answer = client.put("/v1/habits", json=body(habit()))
        assert answer.json()["push_available"] is False
