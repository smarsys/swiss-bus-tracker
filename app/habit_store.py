"""SQLite storage of the watched habits (decision of 2026-12-20).

What is kept, per device: the anonymous push token, the watched legs and which
alerts were already sent. No name, no position, no address. Everything about a
device goes when the app asks, when the push service says the token is gone,
or after RETENTION without contact (decision of 2026-12-22).

Every operation opens its own connection: the callers run in worker threads
and in two uvicorn processes. The default rollback journal is kept on purpose
(WAL needs shared memory, which a network volume may not offer).
"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.models import HabitsSyncBody

RETENTION = timedelta(days=90)
# Long enough for a redeployment, short enough to be told before a trip.
HEARTBEAT_MAX = timedelta(minutes=10)
SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE devices (
    token TEXT PRIMARY KEY NOT NULL,
    platform TEXT NOT NULL,
    last_contact_at INTEGER NOT NULL
);
CREATE TABLE legs (
    token TEXT NOT NULL REFERENCES devices (token) ON DELETE CASCADE,
    habit_id TEXT NOT NULL,
    leg_key TEXT NOT NULL,
    days INTEGER NOT NULL,
    threshold_min INTEGER,
    line TEXT NOT NULL,
    board_stop_ref TEXT NOT NULL,
    journey_ref TEXT NOT NULL,
    depart_minutes INTEGER NOT NULL,
    PRIMARY KEY (token, habit_id, leg_key)
);
-- What the user was last told about a leg on a given day. Kept apart from
-- `legs` so that a sync, which replaces the legs, never re-sends an alert.
CREATE TABLE sent (
    token TEXT NOT NULL REFERENCES devices (token) ON DELETE CASCADE,
    habit_id TEXT NOT NULL,
    leg_key TEXT NOT NULL,
    service_date TEXT NOT NULL,
    kind TEXT NOT NULL,
    delay_minutes INTEGER NOT NULL,
    PRIMARY KEY (token, habit_id, leg_key, service_date)
);
-- One row: when the watch last completed a pass.
CREATE TABLE heartbeat (id INTEGER PRIMARY KEY CHECK (id = 1), at INTEGER NOT NULL);
"""


@dataclass(frozen=True)
class WatchedLeg:
    token: str
    platform: str
    habit_id: str
    leg_key: str
    days: int
    threshold_min: int | None
    line: str
    board_stop_ref: str
    journey_ref: str
    depart_minutes: int


# Which leg of which device, on which day.
RunKey = tuple[str, str, str, str]


def run_key(leg: WatchedLeg, service_date: date) -> RunKey:
    return (leg.token, leg.habit_id, leg.leg_key, service_date.isoformat())


@dataclass(frozen=True)
class Notified:
    """Last state the user was told about."""

    kind: str
    delay_minutes: int


class HabitStore:
    def __init__(self, path: str):
        self.path = path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """One transaction: committed on success, rolled back on any error."""
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            db.execute("PRAGMA foreign_keys = ON")
            # Erased means erased: freed pages are overwritten.
            db.execute("PRAGMA secure_delete = ON")
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        finally:
            db.close()

    def migrate(self) -> None:
        with self._connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError(f"habit database v{version} is newer than this relay")
            if version == 0:
                # Not executescript: it would commit our transaction first.
                for statement in _SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def sync(self, body: HabitsSyncBody, now: datetime) -> None:
        """Replace everything known about a device by `body`. No habit left
        means nothing to watch: the token itself is erased."""
        with self._connect() as db:
            renewed = (
                body.previous_token != body.token
                and db.execute(
                    "SELECT 1 FROM devices WHERE token = ?", (body.previous_token,)
                ).fetchone()
            )
            # Only while the old token is there: the app may send the same
            # request twice, when it did not get our answer.
            if renewed:
                # A renewed token keeps what the user was already told.
                db.execute("DELETE FROM devices WHERE token = ?", (body.token,))
                db.execute("PRAGMA defer_foreign_keys = ON")
                for table in ("devices", "legs", "sent"):
                    db.execute(
                        f"UPDATE {table} SET token = ? WHERE token = ?",
                        (body.token, body.previous_token),
                    )
            if not body.habits:
                db.execute("DELETE FROM devices WHERE token = ?", (body.token,))
                return
            db.execute(
                "INSERT INTO devices (token, platform, last_contact_at) VALUES (?, ?, ?) "
                "ON CONFLICT (token) DO UPDATE SET platform = excluded.platform, "
                "last_contact_at = excluded.last_contact_at",
                (body.token, body.platform, int(now.timestamp())),
            )
            db.execute("DELETE FROM legs WHERE token = ?", (body.token,))
            for habit in body.habits:
                for leg in habit.legs:
                    # The same leg listed twice is one leg to watch.
                    db.execute(
                        "INSERT OR IGNORE INTO legs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            body.token,
                            habit.id,
                            json.dumps([leg.journey_ref, leg.board_stop_ref, leg.depart_minutes]),
                            habit.days,
                            habit.threshold_min,
                            leg.line,
                            leg.board_stop_ref,
                            leg.journey_ref,
                            leg.depart_minutes,
                        ),
                    )
            db.execute(
                "DELETE FROM sent WHERE token = ? AND habit_id NOT IN "
                "(SELECT habit_id FROM legs WHERE token = ?)",
                (body.token, body.token),
            )

    def legs(self) -> list[WatchedLeg]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT l.token, d.platform, l.habit_id, l.leg_key, l.days, l.threshold_min, "
                "l.line, l.board_stop_ref, l.journey_ref, l.depart_minutes "
                "FROM legs l JOIN devices d ON d.token = l.token"
            ).fetchall()
        return [WatchedLeg(*row) for row in rows]

    def notified(self) -> dict[RunKey, Notified]:
        """What each device was last told, for the days still kept."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT token, habit_id, leg_key, service_date, kind, delay_minutes FROM sent"
            ).fetchall()
        return {row[:4]: Notified(*row[4:]) for row in rows}

    def beat(self, now: datetime) -> None:
        with self._connect() as db:
            db.execute("INSERT OR REPLACE INTO heartbeat VALUES (1, ?)", (int(now.timestamp()),))

    def is_watched(self, now: datetime) -> bool:
        """Whether some process completed a pass lately. Any worker can tell."""
        with self._connect() as db:
            row = db.execute("SELECT at FROM heartbeat").fetchone()
        return row is not None and now.timestamp() - row[0] <= HEARTBEAT_MAX.total_seconds()

    def record(self, leg: WatchedLeg, service_date: date, state: Notified) -> None:
        with self._connect() as db:
            # The device may have been erased while the push was on its way.
            db.execute(
                "INSERT OR REPLACE INTO sent SELECT ?, ?, ?, ?, ?, ? "
                "WHERE EXISTS (SELECT 1 FROM devices WHERE token = ?)",
                (
                    leg.token,
                    leg.habit_id,
                    leg.leg_key,
                    service_date.isoformat(),
                    state.kind,
                    state.delay_minutes,
                    leg.token,
                ),
            )

    def forget_token(self, token: str, gone_since: datetime | None = None) -> None:
        """The push service refused the token. `gone_since`: when it stopped
        being valid; a device that contacted us later is kept."""
        with self._connect() as db:
            if gone_since is None:
                db.execute("DELETE FROM devices WHERE token = ?", (token,))
            else:
                db.execute(
                    "DELETE FROM devices WHERE token = ? AND last_contact_at <= ?",
                    (token, int(gone_since.timestamp())),
                )

    def purge(self, now: datetime) -> int:
        """Erase devices without contact for RETENTION, and the alert history
        of past days. Returns the number of devices erased."""
        with self._connect() as db:
            erased = db.execute(
                "DELETE FROM devices WHERE last_contact_at < ?",
                (int((now - RETENTION).timestamp()),),
            ).rowcount
            db.execute(
                "DELETE FROM sent WHERE service_date < ?",
                ((now - timedelta(days=3)).date().isoformat(),),
            )
        return erased
