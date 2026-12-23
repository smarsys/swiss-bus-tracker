"""The background watch: every minute, look at the legs that leave soon and
send the alerts. One process does it, whatever the number of workers."""

import asyncio
import fcntl
import hashlib
import logging
import os
from collections import defaultdict, deque
from datetime import UTC, date, datetime, timedelta

from app.habit_store import HabitStore, Notified, RunKey, run_key
from app.ojp_client import (
    OJPError,
    _get_config,
    _parse_or_raise,
    _post_ojp,
    build_stop_event_request,
)
from app.push import Alert, PushResult, Senders
from app.watch import (
    CANCELLED,
    DELAYED,
    NOT_FOUND,
    NOT_FOUND_FROM,
    NOT_SERVICED,
    RESTORED,
    WATCH_AFTER_MAX,
    ZURICH,
    Occurrence,
    StopEvent,
    decide,
    find_event,
    is_due,
    occurrences,
    parse_stop_events,
    slot_start,
    stop_place_ref,
)

logger = logging.getLogger(__name__)

TICK_SECONDS = 60
PURGE_EVERY = timedelta(hours=1)
FETCH_SIZE = 50
PARALLEL_FETCHES = 5
# A slow push service must not hold back the other alerts.
PARALLEL_PUSHES = 20
SlotKey = tuple[str, datetime]


class OjpBudget:
    """Keeps the watch from using up the OJP quota (50 requests a minute and
    20,000 a day per key), which the app's own searches share."""

    def __init__(self, per_minute: int, per_day: int):
        self.per_minute, self.per_day = per_minute, per_day
        self._minute: deque[datetime] = deque()
        self._day: tuple[date, int] = (date.min, 0)

    def take(self, now: datetime) -> bool:
        while self._minute and now - self._minute[0] >= timedelta(minutes=1):
            self._minute.popleft()
        if self._day[0] != now.date():
            self._day = (now.date(), 0)
        if len(self._minute) >= self.per_minute or self._day[1] >= self.per_day:
            return False
        self._minute.append(now)
        self._day = (now.date(), self._day[1] + 1)
        return True


async def fetch_events(stop_ref: str, start: datetime) -> list[StopEvent]:
    endpoint, api_key, user_agent = _get_config()
    when = start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    xml = build_stop_event_request(stop_ref, when, FETCH_SIZE)
    return _parse_or_raise(parse_stop_events, await _post_ojp(endpoint, api_key, user_agent, xml))


def _clock(value: datetime) -> str:
    return value.astimezone(ZURICH).strftime("%H:%M")


def build_alert(
    occurrence: Occurrence, event: StopEvent, state: Notified, now: datetime
) -> Alert:
    line = event.line or occurrence.leg.line
    name = f"Ligne {line}" if line else "Ton transport"
    planned = f"Départ de {_clock(event.scheduled)}"
    if event.stop_name:
        planned += f" à {event.stop_name}"
    estimated = f", prévu à {_clock(event.estimated)}" if event.estimated else ""
    if state.kind == CANCELLED:
        title, body = f"{name} : départ annulé", f"{planned}."
    elif state.kind == NOT_SERVICED:
        title, body = f"{name} : arrêt non desservi", f"{planned}."
    elif state.kind == RESTORED:
        title, body = f"{name} : le départ est rétabli", f"{planned}{estimated}."
    elif state.delay_minutes == 0:
        title, body = f"{name} : de nouveau à l’heure", f"{planned}."
    else:
        title, body = f"{name} : retard de {state.delay_minutes} min", f"{planned}{estimated}."
    # At most 64 bytes for APNs, and nothing readable in it. Per departure,
    # not per habit: a newer alert on the same vehicle replaces the older one.
    leg = occurrence.leg
    tag = hashlib.sha256(
        f"{leg.journey_ref}|{leg.board_stop_ref}|{occurrence.service_date}".encode()
    ).hexdigest()[:32]
    leaves = max(event.scheduled, event.estimated or event.scheduled, now)
    return Alert(leg.habit_id, title, body, tag, leaves + timedelta(minutes=5))


def build_missing_alert(occurrence: Occurrence) -> Alert:
    """The watched departure is not in the timetable today. Said once a day
    per phone: the habit may need a new base itinerary."""
    leg = occurrence.leg
    name = f"Ligne {leg.line}" if leg.line else "Ton transport"
    title = f"{name} : départ introuvable"
    body = (
        f"Le départ de {_clock(occurrence.departure)} n’est pas dans l’horaire du jour. "
        "Vérifie ton trajet dans l’app."
    )
    tag = hashlib.sha256(
        f"{leg.journey_ref}|{leg.board_stop_ref}|{occurrence.service_date}".encode()
    ).hexdigest()[:32]
    return Alert(leg.habit_id, title, body, tag, occurrence.departure + timedelta(minutes=5))


class Monitor:
    def __init__(self, store: HabitStore, senders: Senders, budget: OjpBudget, fetch=fetch_events):
        self.store, self.senders, self.budget, self._fetch = store, senders, budget, fetch
        # Last known departure of each run, to follow a late vehicle.
        self._expected: dict[RunKey, datetime] = {}
        # What was told since this process started. The database says it too,
        # unless it could not be written (disk full): never repeat an alert
        # every minute because of that.
        self._told: dict[RunKey, Notified] = {}
        self._purged_at: datetime | None = None
        # Runs not found at a previous look (one empty answer is not enough).
        self._missed: dict[RunKey, datetime] = {}
        # (token, service day) whose "not found" alert is being sent: two
        # stops of one tick must not both send it.
        self._sending_missing: set[tuple[str, str]] = set()

    async def tick(self, now: datetime) -> None:
        if self._purged_at is None or now - self._purged_at >= PURGE_EVERY:
            erased = await asyncio.to_thread(self.store.purge, now)
            self._purged_at = now
            if erased:
                logger.info("habit watch: %d devices erased, no contact", erased)

        # Without credentials nothing could be sent: do not spend the quota.
        legs = [g for g in await asyncio.to_thread(self.store.legs) if g.platform in self.senders]
        told = await asyncio.to_thread(self.store.notified) | self._told
        slots: dict[SlotKey, list[Occurrence]] = defaultdict(list)
        for leg in legs:
            for occurrence in occurrences(leg, now):
                run = run_key(leg, occurrence.service_date)
                expected = self._expected.get(run)
                if expected is None and run in told and told[run].kind == DELAYED:
                    # Announced late before a restart: still to be followed.
                    expected = occurrence.departure + timedelta(minutes=told[run].delay_minutes)
                if is_due(occurrence, now, expected):
                    key = (stop_place_ref(leg.board_stop_ref), slot_start(occurrence.departure))
                    slots[key].append(occurrence)
        self._expected = {
            k: at for k, at in self._expected.items() if now - at < 2 * WATCH_AFTER_MAX
        }

        oldest = (now - timedelta(days=3)).date().isoformat()
        self._told = {k: state for k, state in self._told.items() if k[3] >= oldest}
        self._missed = {k: at for k, at in self._missed.items() if k[3] >= oldest}

        fetching = asyncio.Semaphore(PARALLEL_FETCHES)
        pushing = asyncio.Semaphore(PARALLEL_PUSHES)
        # Soonest departures first: they are the ones served if the budget runs out.
        ordered = sorted(slots.items(), key=lambda item: item[0][1])
        results = await asyncio.gather(
            *(self._watch_slot(fetching, pushing, key, found, told, now) for key, found in ordered),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                logger.error("habit watch: a stop failed: %s", type(result).__name__)
        skipped = sum(r == "skipped" for r in results)
        if skipped:
            logger.warning("habit watch: %d stops skipped, OJP budget used up", skipped)
        failed = sum(r == "failed" or isinstance(r, BaseException) for r in results)
        missing = sum(r for r in results if isinstance(r, int))
        if missing:
            logger.info("habit watch: %d watched departures not found", missing)
        answered = sum(isinstance(r, int) for r in results)
        if skipped or (failed and not answered):
            # No heartbeat: if OJP stays down or the budget stays used up,
            # push_available turns false within HEARTBEAT_MAX instead of
            # claiming alerts that cannot go out. One stop that OJP refuses
            # (removed, or made up) while others answer is not an outage: it
            # must not stop the alerts of every phone.
            return
        await asyncio.to_thread(self.store.beat, now)

    async def _events(self, stop_ref: str, start: datetime, now: datetime) -> list[StopEvent] | None:
        """None when the budget is used up."""
        if not self.budget.take(now):
            return None
        return await self._fetch(stop_ref, start)

    async def _watch_slot(
        self,
        fetching: asyncio.Semaphore,
        pushing: asyncio.Semaphore,
        key: SlotKey,
        found: list[Occurrence],
        told: dict[RunKey, Notified],
        now: datetime,
    ) -> int | str:
        """One OJP request for everyone who watches this stop at this time.
        Returns the number of departures not found, "skipped" or "failed"."""
        stop_ref, start = key
        async with fetching:
            try:
                events = await self._events(stop_ref, start, now)
                if events is None:
                    return "skipped"
                last = max((o.departure for o in found), default=start)
                if len(events) >= FETCH_SIZE and events[-1].scheduled <= last:
                    # A big station: the list was cut before our departures.
                    more = await self._events(stop_ref, events[-1].scheduled, now)
                    if more is None:
                        return "skipped"
                    events += [e for e in more if e not in events]
            except OJPError:
                return "failed"  # already logged; looked at again at the next tick
        missing = 0
        lost: list[Occurrence] = []
        # One alert per device and departure: the same vehicle watched by two
        # habits of one phone must not ring twice.
        same: dict[tuple[str, str, str, str, int | None], list[Occurrence]] = {}
        states: dict[tuple[str, str, str, str, int | None], tuple[StopEvent, Notified]] = {}
        for occurrence in found:
            event = find_event(occurrence, events)
            if event is None:
                missing += 1
                run = run_key(occurrence.leg, occurrence.service_date)
                if run in self._missed and occurrence.departure - now <= NOT_FOUND_FROM:
                    lost.append(occurrence)
                self._missed.setdefault(run, now)
                continue
            run = run_key(occurrence.leg, occurrence.service_date)
            self._missed.pop(run, None)
            if event.estimated or run not in self._expected:
                self._expected[run] = event.estimated or event.scheduled
            state = decide(event, occurrence.leg.threshold_min, told.get(run))
            gone = max(event.scheduled, event.estimated or event.scheduled) < now
            # A late vehicle can be cancelled after its planned time: always
            # said. A delay is no news once the vehicle has left.
            if state and (state.kind in (CANCELLED, NOT_SERVICED) or not gone):
                leg = occurrence.leg
                key = (leg.token, leg.journey_ref, stop_ref, state.kind, state.delay_minutes)
                same.setdefault(key, []).append(occurrence)
                states[key] = (event, state)
        alerts = [
            self._tell(pushing, group, *states[key], now) for key, group in same.items()
        ]
        by_phone: dict[tuple[str, str], list[Occurrence]] = {}
        for occurrence in lost:
            phone_day = (occurrence.leg.token, occurrence.service_date.isoformat())
            if not self._told_missing(phone_day, told) and phone_day not in self._sending_missing:
                by_phone.setdefault(phone_day, []).append(occurrence)
        for phone_day, group in by_phone.items():
            self._sending_missing.add(phone_day)
            alerts.append(self._tell_missing(pushing, phone_day, group))
        # Each on its own: one device's problem is never another's.
        for result in await asyncio.gather(*alerts, return_exceptions=True):
            if isinstance(result, BaseException):
                logger.error("habit watch: an alert failed: %s", type(result).__name__)
        return missing

    def _told_missing(self, phone_day: tuple[str, str], told: dict[RunKey, Notified]) -> bool:
        """Whether this phone was already told of a missing departure that day."""
        token, day = phone_day
        return any(
            k[0] == token and k[3] == day and state.kind == NOT_FOUND
            for source in (told, self._told)
            for k, state in source.items()
        )

    async def _tell_missing(
        self, pushing: asyncio.Semaphore, phone_day: tuple[str, str], group: list[Occurrence]
    ) -> None:
        """At most one "not found" alert per phone and day, whatever the number
        of habits or legs missing."""
        leg = group[0].leg
        state = Notified(NOT_FOUND, 0)
        try:
            async with pushing:
                outcome = await self.senders[leg.platform].send(
                    leg.token, build_missing_alert(group[0])
                )
            if outcome.result is PushResult.sent:
                for occurrence in group:
                    day = occurrence.service_date
                    self._told[run_key(occurrence.leg, day)] = state
                    await asyncio.to_thread(self.store.record, occurrence.leg, day, state)
            elif outcome.result is PushResult.gone:
                await asyncio.to_thread(self.store.forget_token, leg.token, outcome.gone_since)
        finally:
            self._sending_missing.discard(phone_day)

    async def _tell(
        self,
        pushing: asyncio.Semaphore,
        group: list[Occurrence],
        event: StopEvent,
        state: Notified,
        now: datetime,
    ) -> None:
        """One alert for the habits of one device that watch this departure,
        recorded for each of them."""
        leg = group[0].leg
        async with pushing:
            alert = build_alert(group[0], event, state, now)
            outcome = await self.senders[leg.platform].send(leg.token, alert)
        # Recorded after the send: a crash in between repeats the alert (which
        # replaces itself on the phone, same tag) instead of losing it.
        if outcome.result is PushResult.sent:
            for occurrence in group:
                day = occurrence.service_date
                self._told[run_key(occurrence.leg, day)] = state
                await asyncio.to_thread(self.store.record, occurrence.leg, day, state)
        elif outcome.result is PushResult.gone:
            await asyncio.to_thread(self.store.forget_token, leg.token, outcome.gone_since)


def _try_lock(path: str) -> int | None:
    """The open lock file, or None when another process holds it."""
    handle = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException as e:
        os.close(handle)
        if isinstance(e, BlockingIOError):
            return None
        raise
    return handle


async def run_forever(monitor: Monitor, lock_path: str) -> None:
    """Runs the watch in the one process that holds the lock. The kernel frees
    it if that process dies, and another worker takes over within a minute."""
    handle = None
    while handle is None:
        try:
            handle = _try_lock(lock_path)
        except OSError as e:
            # Said every minute: until it is fixed, no alert goes out (and
            # push_available turns false, for lack of a heartbeat).
            logger.error("habit watch: cannot lock its file: %s", type(e).__name__)
        if handle is None:
            await asyncio.sleep(TICK_SECONDS)
    try:
        logger.info("habit watch: running in this process")
        while True:
            started = datetime.now(UTC)
            try:
                await monitor.tick(started)
            except Exception as e:  # noqa: BLE001 - the watch must survive anything
                logger.error("habit watch: pass failed: %s", type(e).__name__)
            spent = (datetime.now(UTC) - started).total_seconds()
            await asyncio.sleep(max(1.0, TICK_SECONDS - spent))
    finally:
        os.close(handle)
