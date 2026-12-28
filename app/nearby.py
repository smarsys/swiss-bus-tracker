"""OJP 2.0 LocationInformationRequest around a point: stops nearby.

Privacy (decisions of 2026-12-27): the position is rounded to about 100 m,
never logged and never kept. The rounding happens in this module too, so an
exact point cannot reach OJP even if the app forgot to round. Nothing here
logs a coordinate, a stop or the OJP XML.
"""

import logging
import math
import re

from lxml import etree

from app.models import NearbyMode, NearbyStop
from app.ojp_client import (
    NSMAP,
    _get_config,
    _parse_or_raise,
    _post_ojp,
    _utc_now_iso,
)

logger = logging.getLogger(__name__)

# 3 decimals: about 111 m in latitude and 76 m in longitude in Switzerland.
DECIMALS = 3
# Switzerland and its close surroundings.
LAT_RANGE = (45.7, 47.9)
LON_RANGE = (5.8, 10.6)
MAX_STOPS = 20
# OJP orders places by how well they match, not by distance, and
# NumberOfResults cuts that order: ask for far more than MAX_STOPS, then sort
# by distance here.
OJP_RESULTS = 200
EARTH_RADIUS_M = 6_371_000

# siri:VehicleModesOfTransportEnumeration, lower-cased (the schema itself has
# both trolleybusService and trolleyBusService), without its "service" suffix.
_MODES: dict[str, NearbyMode] = {
    "bus": "bus",
    "trolleybus": "bus",
    "coach": "bus",
    "tram": "tram",
    "lightrail": "tram",
    "lightrailway": "tram",
    "metro": "metro",
    "underground": "metro",
    "rail": "train",
    "railway": "train",
    "rackrail": "train",
    "urbanrail": "train",
    "urbanrailway": "train",
    "suburbanrail": "train",
    "suburbanrailway": "train",
    "regionalrail": "train",
    "interregionalrail": "train",
    "intercityrail": "train",
    "highspeedrail": "train",
    "longdistancerail": "train",
    "internationalrail": "train",
}
_MODE_ORDER: tuple[NearbyMode, ...] = ("train", "metro", "tram", "bus", "other")

NO_RESULT_CODES = {"LOCATION_NORESULTS"}
_PROBLEM_CODE = re.compile(r"^[A-Z]+_[A-Z]+$")

Point = tuple[float, float]


def round_point(lat: float, lon: float) -> Point:
    """The only form of a position this module works with."""
    return round(lat, DECIMALS), round(lon, DECIMALS)


def in_area(point: Point) -> bool:
    lat, lon = point
    return LAT_RANGE[0] <= lat <= LAT_RANGE[1] and LON_RANGE[0] <= lon <= LON_RANGE[1]


def distance_m(a: Point, b: Point) -> int:
    """Great-circle distance in metres (haversine)."""
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return round(2 * EARTH_RADIUS_M * math.asin(math.sqrt(h)))


def build_nearby_request(lat: float, lon: float, radius_m: int) -> str:
    """Element order follows OJP_Locations.xsd and siri_location.xsd
    (longitude before latitude, radius a whole number of metres)."""
    lat, lon = round_point(lat, lon)
    now = _utc_now_iso()
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<OJP xmlns="http://www.vdv.de/ojp"
     xmlns:siri="http://www.siri.org.uk/siri"
     version="2.0">
    <OJPRequest>
        <siri:ServiceRequest>
            <siri:RequestTimestamp>{now}</siri:RequestTimestamp>
            <siri:RequestorRef>swiss-bus-tracker</siri:RequestorRef>
            <OJPLocationInformationRequest>
                <siri:RequestTimestamp>{now}</siri:RequestTimestamp>
                <siri:MessageIdentifier>LIR-2</siri:MessageIdentifier>
                <InitialInput>
                    <GeoRestriction>
                        <Circle>
                            <Center>
                                <siri:Longitude>{lon:.{DECIMALS}f}</siri:Longitude>
                                <siri:Latitude>{lat:.{DECIMALS}f}</siri:Latitude>
                            </Center>
                            <Radius>{int(radius_m)}</Radius>
                        </Circle>
                    </GeoRestriction>
                </InitialInput>
                <Restrictions>
                    <Type>stop</Type>
                    <NumberOfResults>{OJP_RESULTS}</NumberOfResults>
                    <IncludePtModes>true</IncludePtModes>
                </Restrictions>
            </OJPLocationInformationRequest>
        </siri:ServiceRequest>
    </OJPRequest>
</OJP>"""


def _text(el, path: str) -> str:
    found = el.find(path, NSMAP)
    return found.text.strip() if found is not None and found.text else ""


def _modes(place) -> list[NearbyMode]:
    found = set()
    for el in place.findall("ojp:Mode/ojp:PtMode", NSMAP):
        raw = (el.text or "").strip().lower().removesuffix("service")
        if raw:
            found.add(_MODES.get(raw, "other"))
    return [mode for mode in _MODE_ORDER if mode in found]


def _stop(result, center: Point) -> NearbyStop | None:
    """None when the place is not a stop the app can use: no reference, no
    name or no position."""
    place = result.find("ojp:Place", NSMAP)
    if place is None:
        return None
    ref = _text(place, "ojp:StopPlace/ojp:StopPlaceRef")
    name = _text(place, "ojp:StopPlace/ojp:StopPlaceName/ojp:Text")
    lat = _text(place, "ojp:GeoPosition/siri:Latitude")
    lon = _text(place, "ojp:GeoPosition/siri:Longitude")
    if not (ref and name and lat and lon):
        return None
    return NearbyStop(
        stop_ref=ref,
        name=name,
        distance_m=distance_m(center, (float(lat), float(lon))),
        modes=_modes(place),
    )


def _problem_codes(root) -> set[str]:
    """Error codes anywhere in the answer, whichever namespace carries them.
    An error without a known code counts as "?"."""
    codes = set()
    for condition in root.iterfind(".//{*}ErrorCondition"):
        texts = {(t or "").strip() for t in condition.itertext()}
        codes |= {t for t in texts if _PROBLEM_CODE.match(t)} or {"?"}
    return codes


def parse_nearby_response(xml_bytes: bytes, center: Point, radius_m: int) -> list[NearbyStop]:
    """Stops within `radius_m` of `center`, nearest first, at most MAX_STOPS.

    An empty list means that OJP found no stop. An error, or places that all
    are unusable or far outside the circle, is an upstream failure: never
    "no stop here" by default."""
    root = etree.fromstring(xml_bytes)
    delivery = root.find(".//ojp:OJPLocationInformationDelivery", NSMAP)
    if delivery is None:
        raise ValueError("no OJPLocationInformationDelivery")
    results = delivery.findall("ojp:PlaceResult", NSMAP)
    if not results:
        codes = _problem_codes(root)
        if codes and codes <= NO_RESULT_CODES:
            return []
        failed = any(
            (el.text or "").strip().lower() == "false" for el in root.iterfind(".//siri:Status", NSMAP)
        )
        if codes or failed:
            # Codes are words of the OJP vocabulary: nothing about the position.
            logger.warning("OJP nearby search failed: %s", ",".join(sorted(codes)) or "status false")
            raise ValueError("OJP location delivery with an error")
        return []
    if len(results) >= OJP_RESULTS:
        logger.warning("OJP nearby search: answer full, the nearest stops may be missing")
    usable = [stop for stop in (_stop(result, center) for result in results) if stop]
    kept: dict[str, NearbyStop] = {}
    for stop in sorted(usable, key=lambda s: (s.distance_m, s.name)):
        if stop.distance_m <= radius_m:
            # The same stop can come back more than once: the nearest one stays.
            kept.setdefault(stop.stop_ref, stop)
    if not kept:
        # OJP did find places. Unless all are just past the edge (it may
        # measure a little differently), this is not "no stop here".
        edge = radius_m * 1.1 + 20
        if len(usable) < len(results) or any(stop.distance_m > edge for stop in usable):
            raise ValueError("no usable stop within the circle in the OJP places")
    return list(kept.values())[:MAX_STOPS]


async def get_nearby_stops(lat: float, lon: float, radius_m: int) -> list[NearbyStop]:
    endpoint, api_key, user_agent = _get_config()
    xml_body = build_nearby_request(lat, lon, radius_m)
    content = await _post_ojp(endpoint, api_key, user_agent, xml_body)
    return _parse_or_raise(parse_nearby_response, content, round_point(lat, lon), radius_m)
