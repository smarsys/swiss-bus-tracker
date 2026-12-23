"""When to look at a watched leg, how to find it in OJP's answer, and what the
user must be told. No network, no storage: everything here is testable with
fixed times."""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from lxml import etree

from app.habit_store import Notified, WatchedLeg
from app.ojp_client import NSMAP

ZURICH = ZoneInfo("Europe/Zurich")

# A leg is watched from WATCH_BEFORE its planned departure until it has left.
WATCH_BEFORE = timedelta(minutes=30)
# Nobody is told anything later than this after the planned departure.
WATCH_AFTER_MAX = timedelta(minutes=60)
# Far from the departure, looking every minute would only waste OJP's quota.
CLOSE = timedelta(minutes=15)
FAR_INTERVAL_MINUTES = 3

SLOT_MINUTES = 5
# A departure moved a little earlier in the timetable must stay visible.
SLOT_MARGIN = timedelta(minutes=5)
# Same journey reference further away than this: another day's run.
JOURNEY_TOLERANCE = timedelta(minutes=60)

# A delay already announced is announced again when it grows by at least this
# much (or by the habit's own threshold if larger)...
WORSE_BY_MINUTES = 3
# ...or shrinks by this much: the user would otherwise miss the vehicle.
BETTER_BY_MINUTES = 2

CANCELLED = "cancelled"
NOT_SERVICED = "not_serviced"
DELAYED = "delayed"
RESTORED = "restored"
# The watched run is not in OJP's departures (timetable change, holiday).
NOT_FOUND = "not_found"
# Said once it is still missing this close to the planned departure, and was
# already missing at an earlier look: one empty answer is not enough.
NOT_FOUND_FROM = timedelta(minutes=10)
_DISRUPTED = (CANCELLED, NOT_SERVICED)


@dataclass(frozen=True)
class StopEvent:
    journey_ref: str
    stop_ref: str
    line: str
    destination: str
    stop_name: str
    mode: str
    scheduled: datetime
    estimated: datetime | None
    cancelled: bool
    not_serviced: bool

    @property
    def delay_minutes(self) -> int | None:
        """Whole minutes late, None without real time. Never negative."""
        if self.estimated is None:
            return None
        return max(0, int((self.estimated - self.scheduled).total_seconds() // 60))


@dataclass(frozen=True)
class Occurrence:
    leg: WatchedLeg
    # The habit's day, in Zurich: what "once per day" is counted on.
    service_date: date
    departure: datetime


def zurich_instant(day: date, minutes: int) -> datetime:
    """UTC instant of a Zurich wall clock time. `minutes` may go past midnight.
    On clock-change days: an hour that does not exist is read one hour later,
    an hour that happens twice is the first one (same as the app)."""
    day += timedelta(days=minutes // 1440)
    minutes %= 1440
    wall = datetime.combine(day, time(minutes // 60, minutes % 60), ZURICH)
    return wall.astimezone(UTC)


def occurrences(leg: WatchedLeg, now: datetime) -> list[Occurrence]:
    """The runs of `leg` to look at now: between WATCH_BEFORE and
    WATCH_AFTER_MAX around the planned departure."""
    today = now.astimezone(ZURICH).date()
    found = []
    # A leg after midnight belongs to the day before; one just after midnight
    # is watched from the evening before.
    for offset in (-2, -1, 0, 1):
        day = today + timedelta(days=offset)
        if not leg.days & (1 << day.weekday()):
            continue
        departure = zurich_instant(day, leg.depart_minutes)
        if departure - WATCH_BEFORE <= now <= departure + WATCH_AFTER_MAX:
            found.append(Occurrence(leg, day, departure))
    return found


def is_due(occurrence: Occurrence, now: datetime, expected: datetime | None) -> bool:
    """Whether to ask OJP now. `expected`: last known estimated departure; a
    late vehicle is followed until it leaves."""
    leaves = max(occurrence.departure, expected or occurrence.departure)
    if now > leaves + timedelta(minutes=1):
        return False
    if occurrence.departure - now > CLOSE:
        return int(now.timestamp() // 60) % FAR_INTERVAL_MINUTES == 0
    return True


_SLOID = re.compile(r"^ch:1:sloid:(\d{1,5})(?::.*)?$")


def stop_place_ref(board_stop_ref: str) -> str:
    """The whole stop of a platform. Watching the platform alone would lose a
    train moved to another one, and share less between users. A Swiss SLOID
    carries the stop's number without its country prefix 85 and leading zeros
    (ch:1:sloid:70187:0:40469 is stop 8570187). Anything else is used as is."""
    match = _SLOID.match(board_stop_ref)
    return str(8_500_000 + int(match[1])) if match else board_stop_ref


def slot_start(departure: datetime) -> datetime:
    """Start of the OJP search, common to all departures of the same slot."""
    minute = departure.minute - departure.minute % SLOT_MINUTES
    return departure.replace(minute=minute, second=0, microsecond=0) - SLOT_MARGIN


def _text(el, path: str) -> str:
    found = el.find(path, NSMAP) if el is not None else None
    return found.text.strip() if found is not None and found.text else ""


def _time(el, path: str) -> datetime | None:
    raw = _text(el, path)
    if not raw:
        return None
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        raise ValueError("OJP time without offset")
    return value


# Where OJP 2.0 says why a delivery is empty.
_PROBLEMS = (
    ".//ojp:StopEventProblemType",
    ".//ojp:OJPGenericProblemType",
    ".//siri:ErrorCondition//siri:ErrorText",
)


def parse_stop_events(xml_bytes: bytes) -> list[StopEvent]:
    """Departures with what is needed to recognise a journey. Raises
    ValueError when the answer is not a stop event delivery: an error must
    never look like "the vehicle is not there"."""
    root = etree.fromstring(xml_bytes)
    if root.find(".//ojp:OJPStopEventDelivery", NSMAP) is None:
        raise ValueError("no OJPStopEventDelivery")
    events = []
    for event in root.findall(".//ojp:StopEventResult/ojp:StopEvent", NSMAP):
        call = event.find("ojp:ThisCall/ojp:CallAtStop", NSMAP)
        service = event.find("ojp:Service", NSMAP)
        scheduled = _time(call, "ojp:ServiceDeparture/ojp:TimetabledTime")
        if service is None or scheduled is None:
            continue
        events.append(
            StopEvent(
                journey_ref=_text(service, "ojp:JourneyRef"),
                stop_ref=_text(call, "siri:StopPointRef"),
                line=_text(service, "ojp:PublishedServiceName/ojp:Text")
                or _text(service, "ojp:PublicCode"),
                destination=_text(service, "ojp:DestinationText/ojp:Text"),
                stop_name=_text(call, "ojp:StopPointName/ojp:Text"),
                mode=_text(service, "ojp:Mode/ojp:PtMode"),
                scheduled=scheduled,
                estimated=_time(call, "ojp:ServiceDeparture/ojp:EstimatedTime"),
                cancelled=_text(service, "ojp:Cancelled").lower() == "true",
                not_serviced=_text(call, "ojp:NotServicedStop").lower() == "true",
            )
        )
    if not events:
        codes = {(el.text or "").strip() for path in _PROBLEMS for el in root.iterfind(path, NSMAP)}
        if codes - {"", "STOPEVENT_NOEVENTFOUND"}:
            raise ValueError("OJP stop event delivery with an error")
    return sorted(events, key=lambda e: e.scheduled)


def find_event(occurrence: Occurrence, events: list[StopEvent]) -> StopEvent | None:
    """The watched run: same OJP journey, or else same line, platform and
    planned time (the reference may change with the timetable). None when it
    is not there: never guessed."""
    leg = occurrence.leg
    same_journey = [
        e
        for e in events
        if e.journey_ref == leg.journey_ref
        and abs(e.scheduled - occurrence.departure) <= JOURNEY_TOLERANCE
    ]
    if same_journey:
        return min(same_journey, key=lambda e: abs(e.scheduled - occurrence.departure))
    for event in events:
        if (
            event.line == leg.line
            and event.stop_ref == leg.board_stop_ref
            and event.scheduled == occurrence.departure
        ):
            return event
    return None


def decide(event: StopEvent, threshold: int | None, last: Notified | None) -> Notified | None:
    """What to tell the user now, None for nothing. `last` is what they were
    told before about this run: the same state is never sent twice, but an
    announcement that has become false is corrected."""
    if event.cancelled or event.not_serviced:
        kind = CANCELLED if event.cancelled else NOT_SERVICED
        return None if last and last.kind == kind else Notified(kind, 0)

    delay = event.delay_minutes
    if delay is None:
        # Without real time, nothing is claimed: a cancellation that vanished
        # together with the real time may still stand.
        return None
    if last and last.kind in _DISRUPTED:
        # It runs after all. A delay worth an alert is the better news to give.
        if threshold is not None and delay >= threshold:
            return Notified(DELAYED, delay)
        return Notified(RESTORED, delay)
    if threshold is None:
        return None
    if last is None or last.kind == RESTORED:
        return Notified(DELAYED, delay) if delay >= threshold else None
    grew = delay - last.delay_minutes
    crossed = last.delay_minutes < threshold <= delay
    if crossed or grew >= max(WORSE_BY_MINUTES, threshold) or -grew >= BETTER_BY_MINUTES:
        return Notified(DELAYED, delay)
    return None
