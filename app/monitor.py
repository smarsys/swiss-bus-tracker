"""The background watch: every minute, look at the legs that leave soon and
send the alerts. One process does it, whatever the number of workers."""

import asyncio
import fcntl
import hashlib
import logging
import os
from collections import defaultdict, deque
from datetime import UTC, date, datetime, timedelta

from app.habit_store import HabitStore, Notified, WatchedLeg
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


def build_alert(occurrence: Occurrence, event: StopEvent, state: Notified) -> Alert:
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
    # At most 64 bytes for APNs, and nothing readable in it.
    leg = occurrence.leg
    tag = hashlib.sha256(
        f"{leg.habit_id}|{leg.leg_key}|{occurrence.service_date}".encode()
    ).hexdigest()[:32]
    leaves = max(event.scheduled, event.estimated or event.scheduled)
    return Alert(leg.habit_id, title, body, tag, leaves + timedelta(minutes=5))


class Monitor:
    def __init__(self, store: HabitStore, senders: Senders, budget: OjpBudget, fetch=fetch_events):
        self.store, self.senders, self.budget, self._fetch = store, senders, budget, fetch
        # Last estimated departure of each run, to follow a late vehicle.
        self._expected: dict[tuple[WatchedLeg, date], datetime] = {}
        self._purged_at: datetime | None = None

    async def tick(self, now: datetime) -> None:
        if self._purged_at is None or now - self._purged_at >= PURGE_EVERY:
            erased = await asyncio.to_thread(self.store.purge, now)
            self._purged_at = now
            if erased:
                logger.info("habit watch: %d devices erased, no contact", erased)

        # Without credentials nothing could be sent: do not spend the quota.
        legs = [g for g in await asyncio.to_thread(self.store.legs) if g.platform in self.senders]
        slots: dict[SlotKey, list[Occurrence]] = defaultdict(list)
        for leg in legs:
            for occurrence in occurrences(leg, now):
                expected = self._expected.get((leg, occurrence.service_date))
                if is_due(occurrence, now, expected):
                    key = (stop_place_ref(leg.board_stop_ref), slot_start(occurrence.departure))
                    slots[key].append(occurrence)
        self._expected = {
            k: at for k, at in self._expected.items() if now - at < 2 * WATCH_AFTER_MAX
        }

        gate = asyncio.Semaphore(PARALLEL_FETCHES)
        # Soonest departures first: they are the ones served if the budget runs out.
        ordered = sorted(slots.items(), key=lambda item: item[0][1])
        results = await asyncio.gather(
            *(self._watch_slot(gate, key, found, now) for key, found in ordered),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                logger.error("habit watch: a stop failed: %s", type(result).__name__)
        skipped = sum(r == "skipped" for r in results)
        if skipped:
            logger.warning("habit watch: %d stops skipped, OJP budget used up", skipped)
        missing = sum(r for r in results if isinstance(r, int))
        if missing:
            logger.info("habit watch: %d watched departures not found", missing)

    async def _events(self, stop_ref: str, start: datetime, now: datetime) -> list[StopEvent] | None:
        """None when the budget is used up."""
        if not self.budget.take(now):
            return None
        return await self._fetch(stop_ref, start)

    async def _watch_slot(
        self, gate: asyncio.Semaphore, key: SlotKey, found: list[Occurrence], now: datetime
    ) -> int | str:
        """One OJP request for everyone who watches this stop at this time.
        Returns the number of departures not found, or "skipped"."""
        stop_ref, start = key
        async with gate:
            try:
                events = await self._events(stop_ref, start, now)
                if events is None:
                    return "skipped"
                last = max((o.departure for o in found), default=start)
                if len(events) >= FETCH_SIZE and events[-1].scheduled <= last:
                    # A big station: the list was cut before our departures.
                    more = await self._events(stop_ref, events[-1].scheduled, now)
                    events += [e for e in more or [] if e not in events]
            except OJPError:
                return 0  # already logged; looked at again at the next tick
        missing = 0
        for occurrence in found:
            event = find_event(occurrence, events)
            if event is None:
                missing += 1
                continue
            if event.estimated:
                self._expected[(occurrence.leg, occurrence.service_date)] = event.estimated
            await self._tell(occurrence, event, now)
        return missing

    async def _tell(self, occurrence: Occurrence, event: StopEvent, now: datetime) -> None:
        leg, day = occurrence.leg, occurrence.service_date
        last = await asyncio.to_thread(self.store.notified, leg, day)
        state = decide(event, leg.threshold_min, last)
        if state is None or max(event.scheduled, event.estimated or event.scheduled) < now:
            return
        outcome = await self.senders[leg.platform].send(leg.token, build_alert(occurrence, event, state))
        # Recorded after the send: a crash in between repeats the alert (which
        # replaces itself on the phone, same tag) instead of losing it.
        if outcome.result is PushResult.sent:
            await asyncio.to_thread(self.store.record, leg, day, state)
        elif outcome.result is PushResult.gone:
            await asyncio.to_thread(self.store.forget_token, leg.token, outcome.gone_since)


async def run_forever(monitor: Monitor, lock_path: str) -> None:
    """Runs the watch in the one process that holds the lock. The kernel frees
    it if that process dies, and another worker takes over within a minute."""
    handle = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(TICK_SECONDS)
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
