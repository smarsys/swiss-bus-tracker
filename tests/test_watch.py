"""Planning (when to look), matching (which vehicle) and decision (what to say)."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from app.habit_store import Notified, WatchedLeg
from app.watch import (
    CANCELLED,
    DELAYED,
    NOT_SERVICED,
    RESTORED,
    Occurrence,
    StopEvent,
    decide,
    find_event,
    is_due,
    occurrences,
    parse_stop_events,
    slot_start,
    stop_place_ref,
    zurich_instant,
)

REAL_XML = (Path(__file__).parent / "fixtures" / "real_stop_event_response.xml").read_bytes()
JOURNEY = "ojp:96240:_x0020_:R:j26:14"
QUAY = "ch:1:sloid:70187:0:40469"
WEEKDAYS = 31


def leg(**changes) -> WatchedLeg:
    values = {
        "token": "a" * 64, "platform": "ios", "habit_id": "1", "leg_key": "k",
        "days": WEEKDAYS, "threshold_min": 3, "line": "425", "board_stop_ref": QUAY,
        "journey_ref": JOURNEY, "depart_minutes": 12 * 60 + 31,
    }
    return WatchedLeg(**(values | changes))


def event(delay: int | None = 0, **changes) -> StopEvent:
    scheduled = datetime(2026, 4, 21, 10, 31, tzinfo=UTC)
    values = {
        "journey_ref": JOURNEY, "stop_ref": QUAY, "line": "425", "destination": "Echallens gare",
        "stop_name": "Oulens", "mode": "bus", "scheduled": scheduled,
        "estimated": None if delay is None else scheduled + timedelta(minutes=delay),
        "cancelled": False, "not_serviced": False,
    }
    return StopEvent(**(values | changes))


# --- when ---------------------------------------------------------------------


def test_watched_from_30_minutes_before_on_the_habit_days_only():
    # Tuesday 21 April 2026, 12:31 in Zurich = 10:31 UTC.
    departure = datetime(2026, 4, 21, 10, 31, tzinfo=UTC)
    assert occurrences(leg(), departure - timedelta(minutes=31)) == []
    found = occurrences(leg(), departure - timedelta(minutes=30))
    assert [(o.service_date, o.departure) for o in found] == [(date(2026, 4, 21), departure)]
    assert occurrences(leg(days=WEEKDAYS & ~2), departure) == []  # not on Tuesdays


def test_leg_after_midnight_belongs_to_the_previous_day():
    # Friday habit (16), leg at 00:10 the next day.
    late = leg(days=16, depart_minutes=1440 + 10)
    friday_evening = datetime(2026, 4, 24, 21, 45, tzinfo=UTC)  # 23:45 in Zurich
    found = occurrences(late, friday_evening)
    assert [(o.service_date, o.departure) for o in found] == [
        (date(2026, 4, 24), datetime(2026, 4, 24, 22, 10, tzinfo=UTC))
    ]
    # Saturday 00:05, still Friday's habit.
    assert occurrences(late, datetime(2026, 4, 24, 22, 5, tzinfo=UTC))[0].service_date == date(2026, 4, 24)
    assert occurrences(late, datetime(2026, 4, 23, 21, 45, tzinfo=UTC)) == []


def test_departure_just_after_midnight_is_watched_from_the_evening_before():
    early_saturday = leg(days=32, depart_minutes=10)
    found = occurrences(early_saturday, datetime(2026, 4, 24, 21, 45, tzinfo=UTC))
    assert [o.service_date for o in found] == [date(2026, 4, 25)]


def test_clock_changes_follow_the_app():
    # 29 March 2026: 02:30 does not exist, read as 03:30 CEST.
    assert zurich_instant(date(2026, 3, 29), 150) == datetime(2026, 3, 29, 1, 30, tzinfo=UTC)
    # 25 October 2026: 02:30 happens twice, the first one.
    assert zurich_instant(date(2026, 10, 25), 150) == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    # Same wall clock in winter and summer.
    assert zurich_instant(date(2026, 1, 5), 420).hour == 6
    assert zurich_instant(date(2026, 7, 6), 420).hour == 5


def test_due_every_minute_when_close_and_until_a_late_vehicle_leaves():
    departure = datetime(2026, 4, 21, 10, 30, tzinfo=UTC)
    occurrence = Occurrence(leg(), date(2026, 4, 21), departure)
    far = [is_due(occurrence, departure - timedelta(minutes=m), None) for m in range(16, 31)]
    assert sum(far) == 5  # one minute in three
    assert all(is_due(occurrence, departure - timedelta(minutes=m), None) for m in range(16))
    after = departure + timedelta(minutes=8)
    assert not is_due(occurrence, after, None)
    assert is_due(occurrence, after, departure + timedelta(minutes=10))


# --- where --------------------------------------------------------------------


def test_the_whole_stop_is_asked_as_ojp_numbers_it():
    # Same pair as ParentRef in the recorded answer.
    assert f"<siri:StopPointRef>{QUAY}</siri:StopPointRef>".encode() in REAL_XML
    assert b"<ParentRef>8570187</ParentRef>" in REAL_XML
    assert stop_place_ref(QUAY) == "8570187"
    assert stop_place_ref("ch:1:sloid:4200:0:1") == "8504200"
    # Not a Swiss platform: never invented.
    for other in ("8504200", "ch:1:sloid:8595126:0:1", "de:08336:6508"):
        assert stop_place_ref(other) == other


def test_slot_is_shared_and_starts_before_the_departure():
    a = slot_start(datetime(2026, 4, 21, 10, 31, tzinfo=UTC))
    assert a == slot_start(datetime(2026, 4, 21, 10, 34, 59, tzinfo=UTC))
    assert a == datetime(2026, 4, 21, 10, 25, tzinfo=UTC)


# --- which vehicle ------------------------------------------------------------


def test_finds_the_journey_in_a_recorded_answer():
    events = parse_stop_events(REAL_XML)
    assert len(events) == 5
    at = datetime(2026, 4, 21, 10, 31, tzinfo=UTC)
    found = find_event(Occurrence(leg(), at.date(), at), events)
    assert (found.journey_ref, found.stop_ref, found.scheduled) == (JOURNEY, QUAY, at)
    assert found.delay_minutes is None  # no real time in this answer


def test_same_journey_wins_over_a_changed_platform_but_not_another_day():
    at = event().scheduled
    occurrence = Occurrence(leg(), at.date(), at)
    moved = event(stop_ref="ch:1:sloid:70187:0:1", scheduled=at + timedelta(minutes=2))
    assert find_event(occurrence, [moved]) is moved
    tomorrow = event(scheduled=at + timedelta(days=1))
    assert find_event(occurrence, [tomorrow]) is None


def test_without_the_journey_only_the_exact_departure_matches():
    at = event().scheduled
    occurrence = Occurrence(leg(journey_ref="ojp:old"), at.date(), at)
    assert find_event(occurrence, [event()]) is not None
    assert find_event(occurrence, [event(line="426")]) is None
    assert find_event(occurrence, [event(stop_ref="ch:1:sloid:70187:0:120793")]) is None
    assert find_event(occurrence, [event(scheduled=at + timedelta(minutes=1))]) is None


def test_cancelled_and_not_serviced_are_read():
    call_end, service = b"<Order>8</Order></CallAtStop>", b"<Service>"
    cancelled = REAL_XML.replace(b"</DestinationText></Service>", b"</DestinationText><Cancelled>true</Cancelled></Service>")
    assert service in cancelled and all(e.cancelled for e in parse_stop_events(cancelled))
    skipped = REAL_XML.replace(call_end, b"<Order>8</Order><NotServicedStop>true</NotServicedStop></CallAtStop>")
    assert all(e.not_serviced for e in parse_stop_events(skipped))


def test_an_answer_that_is_not_a_delivery_is_an_error():
    with pytest.raises(ValueError):
        parse_stop_events(b'<OJP xmlns="http://www.vdv.de/ojp"/>')
    empty = (
        '<OJP xmlns="http://www.vdv.de/ojp"><OJPStopEventDelivery><ErrorCondition>'
        "<StopEventProblemType>{}</StopEventProblemType></ErrorCondition></OJPStopEventDelivery></OJP>"
    )
    assert parse_stop_events(empty.format("STOPEVENT_NOEVENTFOUND").encode()) == []
    with pytest.raises(ValueError):
        parse_stop_events(empty.format("STOPEVENT_LOCATIONUNKNOWN").encode())


# --- what to say --------------------------------------------------------------


@pytest.mark.parametrize(
    ("delay", "threshold", "last", "told"),
    [
        (2, 3, None, None),
        (3, 3, None, Notified(DELAYED, 3)),
        (20, None, None, None),  # cancellations only
        (None, 3, None, None),  # no real time: nothing is claimed
        # Once per change.
        (3, 3, Notified(DELAYED, 3), None),
        (5, 3, Notified(DELAYED, 3), None),
        (6, 3, Notified(DELAYED, 3), Notified(DELAYED, 6)),
        (14, 10, Notified(DELAYED, 10), None),
        (20, 10, Notified(DELAYED, 10), Notified(DELAYED, 20)),
        # What was said is no longer true: the user would miss it.
        (7, 5, Notified(DELAYED, 8), None),
        (1, 3, Notified(DELAYED, 3), Notified(DELAYED, 1)),
        (0, 3, Notified(DELAYED, 1), None),
        (None, 3, Notified(DELAYED, 8), None),
        # Runs after all.
        (None, 3, Notified(CANCELLED, 0), None),  # the real time may just be down
        (0, 3, Notified(CANCELLED, 0), Notified(RESTORED, 0)),
        # Back over the threshold after "2 min": said, even if it grew little.
        (11, 10, Notified(DELAYED, 2), Notified(DELAYED, 11)),
        (1, 3, Notified(CANCELLED, 0), Notified(RESTORED, 1)),
        (4, 3, Notified(NOT_SERVICED, 0), Notified(DELAYED, 4)),
        (20, None, Notified(CANCELLED, 0), Notified(RESTORED, 20)),
        (1, 3, Notified(RESTORED, 0), None),
        (3, 3, Notified(RESTORED, 0), Notified(DELAYED, 3)),
    ],
)
def test_delay_decisions(delay, threshold, last, told):
    assert decide(event(delay), threshold, last) == told


@pytest.mark.parametrize("threshold", [None, 3])
def test_a_cancellation_is_told_once_whatever_the_threshold(threshold):
    cancelled = event(None, cancelled=True)
    assert decide(cancelled, threshold, None) == Notified(CANCELLED, 0)
    assert decide(cancelled, threshold, Notified(DELAYED, 9)) == Notified(CANCELLED, 0)
    assert decide(cancelled, threshold, Notified(CANCELLED, 0)) is None
    skipped = event(0, not_serviced=True)
    assert decide(skipped, threshold, None) == Notified(NOT_SERVICED, 0)
    assert decide(skipped, threshold, Notified(NOT_SERVICED, 0)) is None


def test_delay_is_in_whole_minutes_and_never_negative():
    scheduled = event().scheduled
    assert event(estimated=scheduled + timedelta(seconds=179)).delay_minutes == 2
    assert event(estimated=scheduled - timedelta(minutes=2)).delay_minutes == 0
