"""The watch from end to end, with a scripted OJP and scripted push senders."""

import asyncio
import logging
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from app import monitor as monitor_module
from app.habit_store import HabitStore
from app.models import HabitsSyncBody
from app.monitor import Monitor, OjpBudget, build_alert, run_forever
from app.ojp_client import OJPError
from app.push import FAILED, SENT, Outcome, PushResult
from app.watch import CANCELLED, DELAYED, NOT_SERVICED, RESTORED, Notified, Occurrence
from tests.test_v1_habits import LEG, OTHER, TOKEN, body, habit
from tests.test_watch import event, leg

DEPARTURE = datetime(2026, 4, 21, 10, 31, tzinfo=UTC)


class FakeSender:
    def __init__(self):
        self.outcomes = []
        self.sent = []

    async def send(self, token, alert):
        outcome = self.outcomes.pop(0) if self.outcomes else SENT
        self.sent.append((token, alert, outcome))
        return outcome

    @property
    def titles(self):
        return [alert.title for _, alert, _ in self.sent]


class World:
    def __init__(self, path):
        self.store = HabitStore(path)
        self.store.migrate()
        self.sender = FakeSender()
        self.events = [event(0)]
        self.fetches = []
        self.monitor = Monitor(self.store, {"ios": self.sender}, OjpBudget(25, 12000), self.fetch)

    async def fetch(self, stop_ref, start):
        self.fetches.append((stop_ref, start))
        if isinstance(self.events, Exception):
            raise self.events
        return list(self.events)

    def sync(self, payload, at=DEPARTURE - timedelta(hours=1)):
        self.store.sync(HabitsSyncBody.model_validate(payload), at)

    def look(self, minutes_before: int):
        asyncio.run(self.monitor.tick(DEPARTURE - timedelta(minutes=minutes_before)))


@pytest.fixture
def world(tmp_path):
    return World(str(tmp_path / "habits.db"))


def test_one_alert_per_change(world):
    world.sync(body(habit()))
    for delay, before in [(0, 14), (4, 13), (4, 12), (5, 11), (8, 10), (8, 9), (1, 8)]:
        world.events = [event(delay)]
        world.look(before)
    world.events = [event(None, cancelled=True)]
    world.look(7)
    world.look(6)
    assert world.sender.titles == [
        "Ligne 425 : retard de 4 min",
        "Ligne 425 : retard de 8 min",
        "Ligne 425 : retard de 1 min",
        "Ligne 425 : départ annulé",
    ]


def test_ojp_is_only_asked_around_the_departure(world):
    world.sync(body(habit()))
    for before in (600, 45, 31, -2, -90):
        world.look(before)
    assert world.fetches == []
    world.look(10)
    # The whole stop, a little before the departure.
    assert world.fetches == [("8570187", datetime(2026, 4, 21, 10, 25, tzinfo=UTC))]


def test_a_late_vehicle_is_followed_after_its_planned_time(world):
    world.sync(body(habit()))
    world.events = [event(6)]
    world.look(1)
    world.events = [event(12)]
    world.look(-3)
    assert world.sender.titles[-1] == "Ligne 425 : retard de 12 min"


def test_a_late_vehicle_cancelled_after_its_planned_time_is_said(world):
    world.sync(body(habit()))
    world.events = [event(20)]
    world.look(5)
    world.events = [event(None, cancelled=True)]
    world.look(-9)
    assert world.sender.titles[-1] == "Ligne 425 : départ annulé"
    assert world.sender.sent[-1][1].expires_at > DEPARTURE + timedelta(minutes=9)


def test_a_late_vehicle_is_still_followed_after_a_restart_and_a_new_threshold(world):
    world.sync(body(habit()))
    world.events = [event(20)]
    world.look(5)
    world.sync(body(habit(threshold_min=5)))
    world.monitor = Monitor(world.store, {"ios": world.sender}, OjpBudget(25, 12000), world.fetch)
    world.events = [event(30)]
    world.look(-4)
    assert world.sender.titles[-1] == "Ligne 425 : retard de 30 min"


def test_an_alert_that_cannot_be_recorded_is_not_repeated(world, monkeypatch, caplog):
    world.sync(body(habit()))
    world.sync(body(habit(), token=OTHER))

    def full(*_):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(world.store, "record", full)
    world.events = [event(None, cancelled=True)]
    world.look(10)
    world.look(9)
    assert sorted(token for token, _, _ in world.sender.sent) == [TOKEN, OTHER]
    assert "an alert failed: OperationalError" in caplog.text


def test_each_pass_leaves_a_heartbeat(world):
    now = DEPARTURE - timedelta(hours=5)
    assert not world.store.is_watched(now)
    world.look(300)
    assert world.store.is_watched(now + timedelta(minutes=10))
    assert not world.store.is_watched(now + timedelta(minutes=11))


def test_an_unusable_lock_is_reported_and_tried_again(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(monitor_module, "TICK_SECONDS", 0.01)

    async def scenario():
        task = asyncio.create_task(run_forever(None, str(tmp_path / "missing" / "x.lock")))
        await asyncio.sleep(0.05)
        assert not task.done()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    assert caplog.text.count("cannot lock its file: FileNotFoundError") > 1


def test_one_request_for_everyone_at_the_same_stop(world):
    world.sync(body(habit()))
    world.sync(body(habit(threshold_min=None), token=OTHER))
    world.events = [event(None, cancelled=True)]
    world.look(10)
    assert len(world.fetches) == 1
    assert {token for token, _, _ in world.sender.sent} == {TOKEN, OTHER}


def test_no_request_for_a_platform_without_credentials(world):
    world.sync(body(habit()))
    world.monitor.senders = {}
    world.look(10)
    assert world.fetches == []


def test_a_failed_push_is_tried_again_and_a_gone_token_erased(world):
    world.sync(body(habit()))
    world.events = [event(5)]
    world.sender.outcomes = [FAILED, SENT]
    for before in (12, 11, 10):
        world.look(before)
    assert [o for _, _, o in world.sender.sent] == [FAILED, SENT]
    world.events = [event(None, cancelled=True)]
    world.sender.outcomes = [Outcome(PushResult.gone)]
    world.look(9)
    assert world.store.legs() == []


def test_ojp_failure_and_unknown_departure_say_nothing(world, caplog):
    caplog.set_level(logging.INFO)
    world.sync(body(habit()))
    world.events = OJPError("down")
    world.look(12)
    world.events = []
    world.look(11)
    assert world.sender.sent == []
    assert "1 watched departures not found" in caplog.text
    for private in (TOKEN, LEG["journey_ref"], "8570187", "70187"):
        assert private not in caplog.text


def test_one_broken_stop_does_not_stop_the_others(world):
    world.sync(body(habit("1"), habit("2", legs=[LEG | {"board_stop_ref": "8504200"}])))
    good = world.fetch

    async def fetch(stop_ref, start):
        if stop_ref == "8504200":
            raise RuntimeError("bug")
        return await good(stop_ref, start)

    world.monitor._fetch = fetch
    world.events = [event(5)]
    world.look(10)
    assert len(world.sender.sent) == 1


def test_a_list_cut_by_a_big_station_is_continued(world, monkeypatch):
    monkeypatch.setattr(monitor_module, "FETCH_SIZE", 2)
    world.sync(body(habit()))
    early = [event(0, journey_ref=f"x{i}", scheduled=DEPARTURE - timedelta(minutes=4 - i)) for i in range(2)]
    pages = [early, [early[1], event(7)]]

    async def fetch(stop_ref, start):
        world.fetches.append(start)
        return pages.pop(0)

    world.monitor._fetch = fetch
    world.look(10)
    assert world.fetches[1] == early[1].scheduled
    assert world.sender.titles == ["Ligne 425 : retard de 7 min"]


def test_budget_is_per_minute_and_per_day():
    budget = OjpBudget(per_minute=2, per_day=3)
    t = datetime(2026, 4, 21, 10, tzinfo=UTC)
    assert [budget.take(t) for _ in range(3)] == [True, True, False]
    assert budget.take(t + timedelta(minutes=1))
    assert not budget.take(t + timedelta(minutes=5))
    assert budget.take(t + timedelta(days=1))


def test_soonest_departures_are_served_first_when_the_budget_runs_out(world, caplog):
    later = LEG | {"board_stop_ref": "8504200", "depart_minutes": 760}
    world.sync(body(habit("1", legs=[later]), habit("2")))
    world.monitor.budget = OjpBudget(1, 100)
    world.look(10)
    assert [stop for stop, _ in world.fetches] == ["8570187"]
    assert "1 stops skipped" in caplog.text


@pytest.mark.parametrize(
    ("state", "seen", "title", "text"),
    [
        (Notified(DELAYED, 6), event(6), "Ligne 425 : retard de 6 min", "Départ de 12:31 à Oulens, prévu à 12:37."),
        (Notified(DELAYED, 0), event(0), "Ligne 425 : de nouveau à l’heure", "Départ de 12:31 à Oulens."),
        (Notified(CANCELLED, 0), event(None), "Ligne 425 : départ annulé", "Départ de 12:31 à Oulens."),
        (Notified(NOT_SERVICED, 0), event(None), "Ligne 425 : arrêt non desservi", "Départ de 12:31 à Oulens."),
        (Notified(RESTORED, 0), event(None), "Ligne 425 : le départ est rétabli", "Départ de 12:31 à Oulens."),
    ],
)
def test_alert_texts_are_in_swiss_time(state, seen, title, text):
    alert = build_alert(Occurrence(leg(), DEPARTURE.date(), DEPARTURE), seen, state, DEPARTURE)
    assert (alert.title, alert.body) == (title, text)
    assert len(alert.tag.encode()) <= 64
    assert alert.expires_at == max(seen.scheduled, seen.estimated or seen.scheduled) + timedelta(minutes=5)


def test_only_one_process_watches(tmp_path, monkeypatch):
    monkeypatch.setattr(monitor_module, "TICK_SECONDS", 0.01)
    monkeypatch.setattr(monitor_module, "max", lambda _floor, value: value, raising=False)
    ticks = []

    class Counting:
        def __init__(self, name):
            self.name = name

        async def tick(self, _now):
            ticks.append(self.name)
            raise RuntimeError("a failed pass must not end the watch")

    async def scenario():
        lock = str(tmp_path / "habits.db.lock")
        first = asyncio.create_task(run_forever(Counting("first"), lock))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(run_forever(Counting("second"), lock))
        await asyncio.sleep(0.05)
        assert set(ticks) == {"first"} and len(ticks) > 1
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        await asyncio.sleep(0.05)
        assert "second" in ticks
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)

    asyncio.run(scenario())


def test_no_heartbeat_while_ojp_fails_or_the_budget_is_used_up(world):
    world.sync(body(habit()))
    now = DEPARTURE - timedelta(minutes=12)
    world.events = OJPError("down")
    world.look(12)
    assert not world.store.is_watched(now)
    world.events = [event(0)]
    world.monitor.budget = OjpBudget(0, 0)
    world.look(11)
    assert not world.store.is_watched(now)
    world.monitor.budget = OjpBudget(25, 12000)
    world.look(10)
    assert world.store.is_watched(now + timedelta(minutes=2))


def test_two_habits_on_the_same_departure_ring_once(world):
    world.sync(body(habit("1"), habit("2", threshold_min=5)))
    world.events = [event(5)]
    world.look(10)
    world.look(9)
    assert world.sender.titles == ["Ligne 425 : retard de 5 min"]
    world.events = [event(None, cancelled=True)]
    world.look(8)
    assert world.sender.titles == ["Ligne 425 : retard de 5 min", "Ligne 425 : départ annulé"]
    tags = {alert.tag for _, alert, _ in world.sender.sent}
    assert len(tags) == 1


def test_one_stop_refused_by_ojp_while_others_answer_keeps_the_heartbeat(world):
    world.sync(body(habit("1"), habit("2", legs=[LEG | {"board_stop_ref": "8504200"}])))
    good = world.fetch

    async def fetch(stop_ref, start):
        if stop_ref == "8504200":
            raise OJPError("unknown stop")
        return await good(stop_ref, start)

    world.monitor._fetch = fetch
    world.look(10)
    assert world.store.is_watched(DEPARTURE - timedelta(minutes=10))


def test_a_departure_missing_from_the_timetable_is_said_once_a_day(world):
    world.sync(body(habit("1"), habit("2", legs=[LEG | {"journey_ref": "other"}])))
    world.events = []
    for before in (12, 11):
        world.look(before)
    assert world.sender.sent == []  # too early: maybe a late update
    world.sender.outcomes = [FAILED]
    world.look(10)
    world.look(9)
    world.look(8)
    titles = world.sender.titles
    # Failed once, sent once, then never again that day, for both habits.
    assert titles == ["Ligne 425 : départ introuvable"] * 2
    assert [o for _, _, o in world.sender.sent] == [FAILED, SENT]
    _, alert, _ = world.sender.sent[-1]
    assert "Le départ de 12:31 n’est pas dans l’horaire du jour." in alert.body
    # The next weekday, again once.
    for before in (12, 10, 9):
        asyncio.run(world.monitor.tick(DEPARTURE + timedelta(days=1, minutes=-before)))
    assert len(world.sender.sent) == 3


def test_one_empty_answer_is_not_enough(world):
    world.sync(body(habit()))
    world.events = []
    world.look(10)
    world.events = [event(0)]
    world.look(9)
    world.events = []
    world.look(8)
    assert world.sender.sent == []
