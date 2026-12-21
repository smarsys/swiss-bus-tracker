from datetime import datetime
from enum import Enum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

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
