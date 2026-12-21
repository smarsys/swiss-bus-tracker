"""OJP 2.0 TripRequest: build the request and parse the delivery.

Privacy: the origin and destination of a trip search are never logged nor
kept (decision of 2026-12-20). Nothing in this module logs; errors carry only
fixed messages or OJP problem codes, never the request or the response XML.
"""

import re
from datetime import UTC, datetime
from xml.sax.saxutils import escape

from lxml import etree

from app.models import LegCall, Trip, TripLeg, WatchRef
from app.ojp_client import (
    NSMAP,
    OJPError,
    _get_config,
    _parse_or_raise,
    _post_ojp,
    _utc_now_iso,
)

_OPERATING_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DURATION = re.compile(
    r"^P(?:(?P<d>\d+)D)?(?:T(?:(?P<h>\d+)H)?(?:(?P<m>\d+)M)?(?:(?P<s>\d+(?:\.\d+)?)S)?)?$"
)

# OJP's NumberOfResults is a minimum and may include a trip before the wished
# departure (dropped here): ask for a margin so that `limit` trips remain.
EXTRA_RESULTS = 2

# OJP problem codes, when the delivery has no trip at all.
NO_TRIP_CODES = {"TRIP_NOTRIPFOUND"}
UNKNOWN_STOP_CODES = {
    "TRIP_ORIGINUNKNOWN",
    "TRIP_DESTINATIONUNKNOWN",
    "TRIP_NOORIGIN",
    "TRIP_NODESTINATION",
}
SAME_STOP_CODES = {"TRIP_ORIGINDESTINATIONIDENTICAL"}
BAD_DATE_CODES = {"TRIP_DATEOUTOFRANGE", "TRIP_DATETIMEERROR"}


class TripProblem(Exception):
    """OJP refused the search for a reason the user can act on. `code` is a
    fixed value from the relay's API (unknown_stop, same_stop,
    date_out_of_range), never text from OJP."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def build_trip_request(
    origin: str,
    destination: str,
    when: datetime,
    arrive_by: bool,
    num_results: int,
) -> str:
    """OJPTripRequest between two stop places. `when` is the wished departure
    time, or arrival time when `arrive_by`. Element order follows OJP_Trips.xsd
    (Params: policy group, then content filter group). UseRealtimeData is
    `explanatory`, so cancelled journeys stay in the result, flagged, instead
    of being silently removed as with the default `full`."""
    if when.tzinfo is None:
        raise ValueError("trip time must be timezone-aware")
    now = _utc_now_iso()
    dep_arr = when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    origin_time = "" if arrive_by else f"\n                    <DepArrTime>{dep_arr}</DepArrTime>"
    destination_time = f"\n                    <DepArrTime>{dep_arr}</DepArrTime>" if arrive_by else ""
    # PlaceRef/Name is mandatory in the schema; a placeholder is sent so that
    # no real stop name ever leaves the relay.
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<OJP xmlns="http://www.vdv.de/ojp"
     xmlns:siri="http://www.siri.org.uk/siri"
     version="2.0">
    <OJPRequest>
        <siri:ServiceRequest>
            <siri:RequestTimestamp>{now}</siri:RequestTimestamp>
            <siri:RequestorRef>swiss-bus-tracker</siri:RequestorRef>
            <OJPTripRequest>
                <siri:RequestTimestamp>{now}</siri:RequestTimestamp>
                <siri:MessageIdentifier>TR-1</siri:MessageIdentifier>
                <Origin>
                    <PlaceRef>
                        <StopPlaceRef>{escape(origin)}</StopPlaceRef>
                        <Name><Text>origin</Text></Name>
                    </PlaceRef>{origin_time}
                </Origin>
                <Destination>
                    <PlaceRef>
                        <StopPlaceRef>{escape(destination)}</StopPlaceRef>
                        <Name><Text>destination</Text></Name>
                    </PlaceRef>{destination_time}
                </Destination>
                <Params>
                    <NumberOfResults>{int(num_results)}</NumberOfResults>
                    <UseRealtimeData>explanatory</UseRealtimeData>
                    <IncludeIntermediateStops>false</IncludeIntermediateStops>
                    <IncludeOperatingDays>false</IncludeOperatingDays>
                </Params>
            </OJPTripRequest>
        </siri:ServiceRequest>
    </OJPRequest>
</OJP>"""


def _text(el, path: str) -> str:
    found = el.find(path, NSMAP) if el is not None else None
    return found.text.strip() if found is not None and found.text else ""


def _flag(el, path: str) -> bool:
    return _text(el, path).lower() == "true"


def _aware(raw: str) -> datetime:
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        # Never return a time without offset: the app would read it wrong.
        raise ValueError("OJP time without offset")
    return value


def _optional_time(el, path: str) -> datetime | None:
    raw = _text(el, path)
    return _aware(raw) if raw else None


def duration_minutes(raw: str) -> int:
    """ISO 8601 duration (PT1H5M, P1DT2H, PT30S) to whole minutes, rounded up
    so that a short walk never shows as 0 min."""
    match = _DURATION.match(raw.strip()) if raw else None
    if not match or raw.strip() in ("P", "PT"):
        raise ValueError("invalid duration")
    seconds = (
        int(match["d"] or 0) * 86400
        + int(match["h"] or 0) * 3600
        + int(match["m"] or 0) * 60
        + float(match["s"] or 0)
    )
    return int(-(-seconds // 60))


def _place_ref(el) -> str:
    for path in ("siri:StopPointRef", "ojp:StopPlaceRef"):
        value = _text(el, path)
        if value:
            return value
    return ""


def _call(el, event: str) -> LegCall:
    """LegBoard (event=ServiceDeparture) or LegAlight (ServiceArrival)."""
    return LegCall(
        stop_ref=_place_ref(el),
        name=_text(el, "ojp:StopPointName/ojp:Text"),
        scheduled_time=_aware(_text(el, f"ojp:{event}/ojp:TimetabledTime")),
        estimated_time=_optional_time(el, f"ojp:{event}/ojp:EstimatedTime"),
        quay=_text(el, "ojp:EstimatedQuay/ojp:Text") or _text(el, "ojp:PlannedQuay/ojp:Text"),
        not_serviced=_flag(el, "ojp:NotServicedStop"),
    )


def _timed_leg(el) -> TripLeg:
    service = el.find("ojp:Service", NSMAP)
    board = _call(el.find("ojp:LegBoard", NSMAP), "ServiceDeparture")
    alight = _call(el.find("ojp:LegAlight", NSMAP), "ServiceArrival")
    journey_ref = _text(service, "ojp:JourneyRef")
    operating_day = _text(service, "ojp:OperatingDayRef")
    watch_ref = None
    if journey_ref and board.stop_ref and _OPERATING_DAY.match(operating_day):
        watch_ref = WatchRef(
            journey_ref=journey_ref,
            operating_day=operating_day,
            board_stop_ref=board.stop_ref,
        )
    return TripLeg(
        kind="timed",
        mode=_text(service, "ojp:Mode/ojp:PtMode"),
        line=_text(service, "ojp:PublishedServiceName/ojp:Text") or _text(service, "ojp:PublicCode"),
        destination=_text(service, "ojp:DestinationText/ojp:Text"),
        board=board,
        alight=alight,
        cancelled=_flag(service, "ojp:Cancelled"),
        watch_ref=watch_ref,
    )


def _moving_leg(el, kind: str) -> TripLeg:
    start = el.find("ojp:LegStart", NSMAP)
    end = el.find("ojp:LegEnd", NSMAP)
    raw_duration = _text(el, "ojp:Duration")
    if kind == "transfer":
        mode = _text(el, "ojp:TransferType") or "walk"
    else:
        mode = _text(el, "ojp:Service/ojp:PersonalMode") or _text(
            el, "ojp:Service/ojp:Mode/ojp:PtMode"
        )
    return TripLeg(
        kind=kind,
        mode=mode,
        from_name=_text(start, "ojp:Name/ojp:Text"),
        from_stop_ref=_place_ref(start),
        to_name=_text(end, "ojp:Name/ojp:Text"),
        to_stop_ref=_place_ref(end),
        duration_minutes=duration_minutes(raw_duration) if raw_duration else None,
    )


def _leg(el) -> TripLeg | None:
    timed = el.find("ojp:TimedLeg", NSMAP)
    if timed is not None:
        return _timed_leg(timed)
    transfer = el.find("ojp:TransferLeg", NSMAP)
    if transfer is not None:
        return _moving_leg(transfer, "transfer")
    continuous = el.find("ojp:ContinuousLeg", NSMAP)
    if continuous is not None:
        return _moving_leg(continuous, "continuous")
    return None


def _trip(el) -> Trip:
    legs = [leg for leg in (_leg(child) for child in el.findall("ojp:Leg", NSMAP)) if leg]
    if not legs:
        raise ValueError("trip without legs")
    return Trip(
        start_time=_aware(_text(el, "ojp:StartTime")),
        end_time=_aware(_text(el, "ojp:EndTime")),
        duration_minutes=duration_minutes(_text(el, "ojp:Duration")),
        transfers=int(
            _text(el, "ojp:Transfers") or max(0, sum(leg.kind == "timed" for leg in legs) - 1)
        ),
        cancelled=_flag(el, "ojp:Cancelled"),
        infeasible=_flag(el, "ojp:Infeasible"),
        legs=legs,
    )


def _delivery_problem_codes(delivery) -> set[str]:
    """Problem codes anywhere in the delivery: OJP 2.0 allows
    ojp:ErrorCondition/TripProblemType, siri:ErrorCondition/OJPError/... and
    OJPGenericProblemType, plus the SIRI ErrorText."""
    paths = (
        ".//ojp:TripProblemType",
        ".//ojp:OJPGenericProblemType",
        ".//siri:ErrorCondition//siri:ErrorText",
    )
    codes = {(el.text or "").strip() for path in paths for el in delivery.findall(path, NSMAP)}
    return {c for c in codes if c}


def parse_trip_response(
    xml_bytes: bytes, when: datetime, arrive_by: bool, limit: int
) -> list[Trip]:
    """Trips of an OJPTripDelivery, at most `limit`. OJP's NumberOfResults is
    a minimum and may add a trip before the wished departure (or after the
    wished arrival): those are dropped.

    No TripResult: only TRIP_NOTRIPFOUND gives an empty list; an
    unknown stop or a bad date raises TripProblem; anything else is an
    upstream failure."""
    root = etree.fromstring(xml_bytes)
    delivery = root.find(".//ojp:OJPTripDelivery", NSMAP)
    if delivery is None:
        raise ValueError("no OJPTripDelivery")
    trip_elements = delivery.findall("ojp:TripResult/ojp:Trip", NSMAP)
    if not trip_elements:
        codes = _delivery_problem_codes(delivery)
        if codes & UNKNOWN_STOP_CODES:
            raise TripProblem("unknown_stop")
        if codes & SAME_STOP_CODES:
            raise TripProblem("same_stop")
        if codes & BAD_DATE_CODES:
            raise TripProblem("date_out_of_range")
        if codes & NO_TRIP_CODES:
            return []
        # No trip and no explicit "no trip found": never answer "no trip".
        raise ValueError("OJP trip delivery without trips nor TRIP_NOTRIPFOUND")
    trips = [_trip(el) for el in trip_elements]
    # OJP times are whole minutes: compare at the minute.
    when = when.replace(second=0, microsecond=0)
    if arrive_by:
        trips = [t for t in trips if t.end_time <= when]
    else:
        trips = [t for t in trips if t.start_time >= when]
    trips.sort(key=lambda t: t.end_time if arrive_by else t.start_time)
    if arrive_by:
        # Latest arrivals are the relevant ones before a deadline.
        trips = trips[-limit:]
    return trips[:limit]


async def get_trips(
    origin: str,
    destination: str,
    when: datetime,
    arrive_by: bool,
    limit: int,
) -> list[Trip]:
    endpoint, api_key, user_agent = _get_config()
    xml_body = build_trip_request(origin, destination, when, arrive_by, limit + EXTRA_RESULTS)
    content = await _post_ojp(endpoint, api_key, user_agent, xml_body)
    return _parse_or_raise(parse_trip_response, content, when, arrive_by, limit)


__all__ = [
    "OJPError",
    "TripProblem",
    "build_trip_request",
    "duration_minutes",
    "get_trips",
    "parse_trip_response",
]
