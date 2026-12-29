import asyncio
import contextlib
import logging
import os
import re
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.cache import TTLCache
from app.habit_store import RETENTION, HabitStore
from app.logsetup import configure_logging
from app.models import (
    Departure,
    DeparturesRequestBody,
    DeparturesResponse,
    HabitsSyncBody,
    HabitsSyncResponse,
    NearbyRequestBody,
    NearbyResponse,
    StopMatch,
    StopSearchResponse,
    TripRequestBody,
    TripsResponse,
)
from app.monitor import Monitor, OjpBudget, run_forever
from app.nearby import get_nearby_stops, in_area, round_point
from app.ojp_client import OJPError, get_stop_events, search_stops
from app.push import Senders, senders_from_env
from app.ratelimit import (
    SlidingWindowLimiter,
    client_key,
    forwarded_hosts,
    retry_after_header,
)
from app.trips import TripProblem, get_trips

load_dotenv()

configure_logging()
logger = logging.getLogger("app")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "")
    try:
        return int(raw) if raw.strip() else default
    except ValueError:
        logger.warning("%s is not an integer, using %d", name, default)
        return default

VERSION = "0.6.0"

# Habit watch (Pro). Off, with a 503 on its route, until HABITS_DB_PATH points
# to a file on a persistent volume: on the container's own disk every
# redeployment would silently erase the habits.
habit_store: HabitStore | None = None
push_senders: Senders = {}


def _open_habit_store() -> HabitStore | None:
    path = os.getenv("HABITS_DB_PATH", "").strip()
    if not path:
        logger.info("habit watch: off, HABITS_DB_PATH is not set")
        return None
    store = HabitStore(path)
    try:
        store.migrate()
    except Exception as e:  # noqa: BLE001 - the timetable must keep working
        logger.error("habit watch: off, database unusable: %s", type(e).__name__)
        return None
    return store


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    global habit_store, push_senders
    habit_store = _open_habit_store()
    task = None
    if habit_store is not None:
        push_senders = senders_from_env()
        logger.info(
            "habit watch: on, ios=%s android=%s", "ios" in push_senders, "android" in push_senders
        )
        budget = OjpBudget(
            _env_int("WATCH_OJP_PER_MINUTE", 25), _env_int("WATCH_OJP_PER_DAY", 12000)
        )
        monitor = Monitor(habit_store, push_senders, budget)
        task = asyncio.create_task(run_forever(monitor, f"{habit_store.path}.lock"))
    yield
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


app = FastAPI(title="Swiss Bus Tracker", version=VERSION, lifespan=lifespan)

cors_origins = os.getenv("CORS_ORIGINS", "")
if cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in cors_origins.split(",")],
        allow_methods=["GET"],
        allow_headers=["*"],
    )

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
cache = TTLCache(ttl_seconds=int(os.getenv("CACHE_TTL_SECONDS", "20")))
stop_search_cache = TTLCache(ttl_seconds=_env_int("STOP_SEARCH_CACHE_TTL_SECONDS", 300))

# Rate limiting: RATE_LIMIT_PER_MINUTE requests per client and per worker
# (0 disables it). RATE_LIMIT_PROXY_HOPS = number of trusted reverse proxies
# in front of the app (see app/ratelimit.py, client_key).
limiter = SlidingWindowLimiter(_env_int("RATE_LIMIT_PER_MINUTE", 120))
RATE_LIMIT_PROXY_HOPS = _env_int("RATE_LIMIT_PROXY_HOPS", 1)
RATE_LIMITED_PREFIXES = ("/api/", "/v1/")
_forwarded_shape_logged = False


def debug_endpoints_enabled() -> bool:
    return os.getenv("ENABLE_DEBUG_ENDPOINTS", "") == "1"


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    global _forwarded_shape_logged
    path = request.url.path
    if not path.startswith(RATE_LIMITED_PREFIXES):
        return await call_next(request)
    if not _forwarded_shape_logged:
        # Once per worker, without any address: lets the operator check that
        # RATE_LIMIT_PROXY_HOPS matches the number of proxies in front.
        _forwarded_shape_logged = True
        logger.info(
            "rate limit: first request has %d X-Forwarded-For entries, RATE_LIMIT_PROXY_HOPS=%d",
            len(forwarded_hosts(request.headers)),
            RATE_LIMIT_PROXY_HOPS,
        )
    peer = request.client.host if request.client else None
    retry_after = limiter.check(client_key(request.headers, peer, RATE_LIMIT_PROXY_HOPS))
    if retry_after is not None:
        return JSONResponse(
            status_code=429,
            content={"detail": "rate_limited"},
            headers={"Retry-After": retry_after_header(retry_after)},
        )
    return await call_next(request)


@app.get("/health")
async def health():
    return {"status": "ok", "version": VERSION}


@app.get("/api/debug/now", include_in_schema=False)
async def debug_now():
    if not debug_endpoints_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    utc_now = datetime.now(UTC)
    naive_now = datetime.now()
    local_tz_name = time.tzname[time.daylight] if time.daylight else time.tzname[0]
    return {
        "server_now_utc_iso": utc_now.isoformat(),
        "server_now_local_iso": utc_now.astimezone().isoformat(),
        "server_tz": local_tz_name,
        "python_naive_now_iso_BAD": naive_now.isoformat(),
    }


@app.get("/api/stops/search", response_model=list[StopMatch])
async def api_search_stops(
    q: str = Query(..., min_length=2, description="Stop name to search"),
    limit: int = Query(10, ge=1, le=50),
):
    _reject_control_chars(q, "q")
    try:
        return await search_stops(q, limit)
    except OJPError as e:
        raise HTTPException(status_code=502, detail=str(e))


OJP_FETCH_SIZE = 50
UPSTREAM_UNAVAILABLE = "upstream_unavailable"
# Control characters are not valid in XML 1.0: reject them before OJP does.
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _reject_control_chars(value: str | None, field: str) -> None:
    if value and _CONTROL_CHARS.search(value):
        raise HTTPException(status_code=422, detail=f"invalid characters in {field}")


async def _fetch_departures(stop_ref: str, window_min: int) -> tuple[datetime, list[Departure]]:
    """OJP departures for a stop, cached for CACHE_TTL_SECONDS. Returns the
    time the relay fetched them (UTC) with the list; a cache hit keeps the
    original fetch time."""
    cache_key = f"departures:{stop_ref}:{window_min}"
    lock = cache.get_lock(cache_key)
    async with lock:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
        # Taken before the call, so the reported age is never too young.
        fetched_at = datetime.now(UTC)
        departures = await get_stop_events(stop_ref, window_min, OJP_FETCH_SIZE)
        entry = (fetched_at, departures)
        cache.set(cache_key, entry)
        return entry


def _filter_departures(
    departures: list[Departure],
    window_min: int,
    line: str | None,
    direction: str | None,
    limit: int,
) -> list[Departure]:
    cutoff = datetime.now(UTC) + timedelta(minutes=window_min)
    departures = [d for d in departures if d.scheduled_time <= cutoff]

    if line:
        departures = [d for d in departures if d.line == line]
    if direction:
        direction_lower = direction.lower()
        departures = [
            d for d in departures
            if direction_lower in d.destination.lower()
            or any(direction_lower in s.lower() for s in d.onward_stops)
        ]

    return departures[:limit]


@app.get("/api/departures", response_model=list[Departure])
async def api_departures(
    stop_ref: str = Query(..., alias="stopRef"),
    line: str | None = Query(None),
    direction: str | None = Query(None),
    window_min: int = Query(60, ge=1, le=360),
    num_results: int = Query(5, ge=1, le=50),
):
    _reject_control_chars(stop_ref, "stopRef")
    try:
        _, departures = await _fetch_departures(stop_ref, window_min)
    except OJPError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return _filter_departures(departures, window_min, line, direction, num_results)


# --- API v1, for the mobile app -------------------------------------------


@app.get("/v1/stops/search", response_model=StopSearchResponse)
async def v1_search_stops(
    q: str = Query(..., min_length=2, max_length=100, description="Stop name to search"),
    limit: int = Query(8, ge=1, le=20),
):
    _reject_control_chars(q, "q")
    query = q.strip()
    if len(query) < 2:
        raise HTTPException(status_code=422, detail="q must have at least 2 characters")
    cache_key = f"stops:{query.casefold()}:{limit}"
    lock = stop_search_cache.get_lock(cache_key)
    async with lock:
        stops = stop_search_cache.get(cache_key)
        if stops is None:
            try:
                stops = await search_stops(query, limit)
            except OJPError:
                raise HTTPException(status_code=502, detail=UPSTREAM_UNAVAILABLE)
            stop_search_cache.set(cache_key, stops)
    return StopSearchResponse(stops=stops)


@app.get("/v1/departures", response_model=DeparturesResponse)
async def v1_departures(
    stop_ref: str = Query(..., min_length=1, max_length=100),
    line: str | None = Query(None, max_length=20),
    direction: str | None = Query(None, max_length=100),
    window_min: int = Query(60, ge=1, le=360),
    limit: int = Query(5, ge=1, le=50),
):
    for value, field in ((stop_ref, "stop_ref"), (line, "line"), (direction, "direction")):
        _reject_control_chars(value, field)
    return await _departures_response(stop_ref, window_min, line, direction, limit)


async def _departures_response(
    stop_ref: str, window_min: int, line: str | None, direction: str | None, limit: int
) -> DeparturesResponse:
    try:
        fetched_at, departures = await _fetch_departures(stop_ref, window_min)
    except OJPError:
        raise HTTPException(status_code=502, detail=UPSTREAM_UNAVAILABLE)
    return DeparturesResponse(
        stop_ref=stop_ref,
        fetched_at=fetched_at,
        departures=_filter_departures(departures, window_min, line, direction, limit),
    )


DEPARTURES_PATH = "/v1/departures"


@app.post(DEPARTURES_PATH, response_model=DeparturesResponse)
async def v1_departures_private(body: DeparturesRequestBody):
    """Same answer as GET /v1/departures, with the stop in the body: for the
    stops around the user, which together tell where they are. The access log
    keeps the URL of a GET; of this route it keeps the path only."""
    return await _departures_response(body.stop_ref, body.window_min, None, None, body.limit)


TRIPS_PATH = "/v1/trips"
HABITS_PATH = "/v1/habits"
NEARBY_PATH = "/v1/stops/nearby"
# Routes whose body is private: a 422 never echoes it.
PRIVATE_BODY_PATHS = (TRIPS_PATH, HABITS_PATH, NEARBY_PATH, DEPARTURES_PATH)
TRIPS_PAST = timedelta(days=1)
TRIPS_FUTURE = timedelta(days=400)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    """On PRIVATE_BODY_PATHS, a 422 never echoes what was sent (FastAPI's default puts
    each invalid value, or the whole body, in `input`): only where and why."""
    # A GET has no body; what it sends is in its URL already.
    if request.method == "GET" or request.url.path not in PRIVATE_BODY_PATHS:
        return await request_validation_exception_handler(request, exc)
    detail = [
        {"loc": list(err.get("loc", ())), "type": err.get("type", ""), "msg": err.get("msg", "")}
        for err in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": detail})


@app.post(NEARBY_PATH, response_model=NearbyResponse)
async def v1_stops_nearby(body: NearbyRequestBody):
    """Stops around a point, nearest first.

    Privacy (decisions of 2026-12-27): the position comes in the body, never
    in the URL, is rounded to about 100 m before anything else, and is neither
    logged nor kept. No cache on purpose: a cache would keep it in memory."""
    lat, lon = point = round_point(body.lat, body.lon)
    if not in_area(point):
        raise HTTPException(status_code=422, detail="outside_area")
    try:
        stops = await get_nearby_stops(lat, lon, body.radius_m)
    except OJPError:
        raise HTTPException(status_code=502, detail=UPSTREAM_UNAVAILABLE)
    return NearbyResponse(stops=stops)


@app.post(TRIPS_PATH, response_model=TripsResponse)
async def v1_trips(body: TripRequestBody):
    """Itineraries between two stops (OJP TripRequest), for Pro habits.

    Privacy (decision of 2026-12-20): origin and destination come in the body,
    never in the URL, and are neither logged nor kept. No cache on purpose: a
    cache would keep the pair in memory."""
    if body.origin == body.destination:
        raise HTTPException(status_code=422, detail="same_stop")
    fetched_at = datetime.now(UTC)
    # OJP timetables cover about a year; also keeps absurd years (overflow
    # when converting to UTC) out of the request builder.
    if not (fetched_at - TRIPS_PAST <= body.datetime <= fetched_at + TRIPS_FUTURE):
        raise HTTPException(status_code=422, detail="date_out_of_range")
    try:
        trips = await get_trips(
            body.origin, body.destination, body.datetime, body.arrive_by, body.limit
        )
    except TripProblem as problem:
        raise HTTPException(status_code=422, detail=problem.code)
    except OJPError:
        raise HTTPException(status_code=502, detail=UPSTREAM_UNAVAILABLE)
    return TripsResponse(fetched_at=fetched_at, trips=trips)


@app.put(HABITS_PATH, response_model=HabitsSyncResponse)
def v1_habits(body: HabitsSyncBody):
    """Everything to watch for one device, in one go (Pro habits).

    Privacy: the push token and the legs come in the body, never in the URL,
    and are not logged. An empty list erases the device."""
    if habit_store is None:
        raise HTTPException(status_code=503, detail="habits_unavailable")
    try:
        now = datetime.now(UTC)
        habit_store.sync(body, now)
        watched = habit_store.is_watched(now)
    except sqlite3.Error as e:
        # Never the message nor a traceback: only what kind of failure.
        logger.error("habit sync failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="habits_unavailable") from None
    return HabitsSyncResponse(
        habits=len(body.habits),
        push_available=watched and body.platform in push_senders,
        retention_days=RETENTION.days,
    )


@app.get("/static/sw.js")
async def service_worker():
    return FileResponse(
        str(STATIC_DIR / "sw.js"),
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/"},
    )


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def root():
    return FileResponse(str(STATIC_DIR / "index.html"))
