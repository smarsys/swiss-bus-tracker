import re
from datetime import datetime
from enum import Enum
from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

# Stop identifiers as returned by /v1/stops/search or OJP (e.g. 8504200,
# ch:1:sloid:70187:0:120793).
STOP_REF_PATTERN = r"^[A-Za-z0-9:._-]+$"


class StopMatch(BaseModel):
    stop_ref: str
    name: str
    locality: str = ""
    lat: float = 0.0
    lon: float = 0.0


class DepartureStatus(str, Enum):
    on_time = "onTime"
    delayed = "delayed"
    cancelled = "cancelled"
    scheduled = "scheduled"
    unknown = "unknown"


class Departure(BaseModel):
    line: str
    destination: str
    scheduled_time: datetime
    estimated_time: datetime | None = None
    delay_minutes: int = 0
    status: DepartureStatus = DepartureStatus.unknown
    already_passed: bool = False
    stop_name: str = ""
    mode: str = ""
    onward_stops: list[str] = []

    def compute_status_and_delay(self, now: datetime) -> None:
        if self.status == DepartureStatus.cancelled:
            return
        if self.estimated_time is None:
            self.status = DepartureStatus.scheduled
            self.delay_minutes = 0
        else:
            delta = (self.estimated_time - self.scheduled_time).total_seconds()
            self.delay_minutes = max(0, int(delta / 60))
            if self.delay_minutes <= 1:
                self.status = DepartureStatus.on_time
            else:
                self.status = DepartureStatus.delayed
        effective_time = self.estimated_time or self.scheduled_time
        self.already_passed = effective_time < now


class StopSearchResponse(BaseModel):
    stops: list[StopMatch]


class DeparturesResponse(BaseModel):
    stop_ref: str
    # When the relay fetched these departures from OJP (UTC, ISO 8601 with
    # offset). Served from cache for up to CACHE_TTL_SECONDS, so the app can
    # show the age of what it displays.
    fetched_at: datetime
    departures: list[Departure]


class DeparturesRequestBody(BaseModel):
    """Body of POST /v1/departures. Unknown fields are rejected so that the
    app cannot send more than the documented data by mistake."""

    model_config = ConfigDict(extra="forbid")

    stop_ref: str = Field(min_length=1, max_length=100, pattern=STOP_REF_PATTERN)
    window_min: int = Field(default=60, ge=1, le=360)
    limit: int = Field(default=5, ge=1, le=50)


# --- /v1/stops/nearby ---------------------------------------------------------


NearbyMode = Literal["train", "metro", "tram", "bus", "other"]


class NearbyRequestBody(BaseModel):
    """Body of POST /v1/stops/nearby. The app sends a point already rounded to
    3 decimals (about 100 m); the relay rounds it again. NaN and infinity are
    refused: they would pass every bound check."""

    model_config = ConfigDict(extra="forbid")

    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lon: float = Field(ge=-180, le=180, allow_inf_nan=False)
    radius_m: int = Field(default=300, ge=100, le=1000)


class NearbyStop(BaseModel):
    stop_ref: str
    name: str
    # From the rounded point, so about 70 m off at most.
    distance_m: int
    # Empty when OJP does not say.
    modes: list[NearbyMode] = []


class NearbyResponse(BaseModel):
    stops: list[NearbyStop]


# --- /v1/trips ----------------------------------------------------------------


class TripRequestBody(BaseModel):
    """Body of POST /v1/trips. Unknown fields are rejected so that the app
    cannot send more than the documented data by mistake."""

    model_config = ConfigDict(extra="forbid")

    origin: str = Field(min_length=1, max_length=100, pattern=STOP_REF_PATTERN)
    destination: str = Field(min_length=1, max_length=100, pattern=STOP_REF_PATTERN)
    # ISO 8601 with an explicit offset (e.g. 2026-12-22T07:00:00+01:00). A
    # naive time is refused: the relay never guesses a time zone.
    datetime: AwareDatetime
    arrive_by: bool = False
    limit: int = Field(default=4, ge=1, le=6)


class WatchRef(BaseModel):
    """Stable identifier of a timed leg, for monitoring it later (#2): the
    OJP journey on its operating day, boarded at a given stop point."""

    journey_ref: str
    operating_day: str
    board_stop_ref: str


class LegCall(BaseModel):
    stop_ref: str = ""
    name: str = ""
    scheduled_time: datetime
    estimated_time: datetime | None = None
    quay: str = ""
    not_serviced: bool = False


class TripLeg(BaseModel):
    # "timed" (public transport), "transfer" (walk between two stops inside
    # a trip) or "continuous" (individual mode, e.g. walking from or to a
    # place).
    kind: str
    mode: str = ""
    line: str = ""
    destination: str = ""
    board: LegCall | None = None
    alight: LegCall | None = None
    cancelled: bool = False
    watch_ref: WatchRef | None = None
    from_name: str = ""
    from_stop_ref: str = ""
    to_name: str = ""
    to_stop_ref: str = ""
    duration_minutes: int | None = None


class Trip(BaseModel):
    start_time: datetime
    end_time: datetime
    duration_minutes: int
    transfers: int
    cancelled: bool = False
    infeasible: bool = False
    legs: list[TripLeg]


class TripsResponse(BaseModel):
    fetched_at: datetime
    trips: list[Trip]


# --- /v1/habits ---------------------------------------------------------------

# OJP journey references (e.g. ojp:96240:_x0020_:R:j26:14): printable ASCII.
JOURNEY_REF_PATTERN = r"^[!-~]+$"
APNS_TOKEN_PATTERN = r"^[0-9A-Fa-f]{64,200}$"
FCM_TOKEN_PATTERN = r"^[A-Za-z0-9_:.-]{32,1024}$"


class HabitLegBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line: str = Field(max_length=20)
    board_stop_ref: str = Field(min_length=1, max_length=100, pattern=STOP_REF_PATTERN)
    journey_ref: str = Field(min_length=1, max_length=200, pattern=JOURNEY_REF_PATTERN)
    # Planned departure, Zurich wall clock, minutes since midnight of the
    # habit's day; 1440 or more is after midnight, on the next day.
    depart_minutes: int = Field(ge=0, lt=2 * 1440)


class HabitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The app's own number for the habit: only sent back in the alert, to open
    # the right screen.
    id: str = Field(min_length=1, max_length=36, pattern=r"^[A-Za-z0-9-]+$")
    # Bit mask, Monday = 1 ... Sunday = 64.
    days: int = Field(ge=1, le=127)
    # Minimum delay to alert about; null = cancellations only.
    threshold_min: int | None = Field(ge=1, le=120)
    legs: list[HabitLegBody] = Field(min_length=1, max_length=10)


class HabitsSyncBody(BaseModel):
    """Body of PUT /v1/habits: everything to watch for one device. It replaces
    what the relay knew; an empty list erases the token and its habits."""

    model_config = ConfigDict(extra="forbid")

    platform: Literal["ios", "android"]
    token: str = Field(max_length=1024)
    # The token this device used before, when the system renewed it.
    previous_token: str | None = Field(default=None, max_length=1024)
    habits: list[HabitBody] = Field(max_length=50)

    @model_validator(mode="after")
    def _check(self) -> Self:
        pattern = APNS_TOKEN_PATTERN if self.platform == "ios" else FCM_TOKEN_PATTERN
        for value in (self.token, self.previous_token):
            if value is not None and not re.fullmatch(pattern, value):
                raise ValueError("not a push token for this platform")
        if len({h.id for h in self.habits}) != len(self.habits):
            raise ValueError("duplicate habit id")
        return self


class HabitsSyncResponse(BaseModel):
    habits: int
    # False when the relay holds no push credentials for this platform, or when
    # its watch is not running: the habits are kept but no alert can be sent,
    # and the app must say so.
    push_available: bool
    # Without contact from the app for this long, everything is erased.
    retention_days: int
