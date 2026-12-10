"""
Route miles and map line for a load's stops.

Two providers, picked with MAPS_PROVIDER in .env:
  google - Google Routes API (needs GOOGLE_MAPS_API_KEY). Car routing; accurate addresses.
  ors    - OpenRouteService (needs ORS_API_KEY). OpenStreetMap data, truck (HGV) routing.
Anything else / no key: routing is off and loads simply show no miles.
"""
import time

import httpx

from . import config


class RoutingError(Exception):
    pass


class QuotaError(RoutingError):
    """The provider's request limit was hit - try again later, not an address problem."""


_paused_until = 0.0
PAUSE_SECONDS = 3600          # after hitting the limit, don't call the provider for an hour


def paused() -> bool:
    return time.time() < _paused_until


_client = httpx.Client(timeout=httpx.Timeout(45.0, connect=10.0))
METERS_PER_MILE = 1609.344


def provider() -> str | None:
    p = (config.MAPS_PROVIDER or "").lower()
    if p == "google" and config.GOOGLE_MAPS_API_KEY:
        return "google"
    if p == "ors" and config.ORS_API_KEY:
        return "ors"
    return None


def compute(addresses: list[str]) -> dict:
    """
    addresses: 2+ stop addresses in driving order.
    Returns {"miles": float, "legs": [miles from previous stop, one per stop; first is 0],
             "points": [(lat, lng) per stop], "geometry": [[lat, lng], ...]}
    """
    if len(addresses) < 2:
        raise RoutingError("Need at least two stops with an address")
    if paused():
        raise QuotaError("Daily route limit reached - it continues automatically later")
    p = provider()
    if p == "google":
        return _google(addresses)
    if p == "ors":
        return _ors(addresses)
    raise RoutingError("Routing is not configured (MAPS_PROVIDER + API key)")


# --------------------------------------------------------------------------- Google Routes API

def _google(addresses: list[str]) -> dict:
    if len(addresses) > 27:
        raise RoutingError("Google allows at most 25 intermediate stops")
    body = {
        "origin": {"address": addresses[0]},
        "destination": {"address": addresses[-1]},
        "intermediates": [{"address": a} for a in addresses[1:-1]],
        "travelMode": "DRIVE",
        "routingPreference": "TRAFFIC_UNAWARE",
        "units": "IMPERIAL",
    }
    r = _client.post(
        "https://routes.googleapis.com/directions/v2:computeRoutes",
        json=body,
        headers={
            "X-Goog-Api-Key": config.GOOGLE_MAPS_API_KEY,
            "X-Goog-FieldMask": "routes.distanceMeters,routes.polyline.encodedPolyline,"
                                "routes.legs.distanceMeters,routes.legs.startLocation,routes.legs.endLocation",
        },
    )
    data = _json(r)
    routes = data.get("routes") or []
    if not routes:
        raise RoutingError("Google found no route (check the addresses)")
    route = routes[0]
    legs = route.get("legs") or []
    points = [_latlng(legs[0]["startLocation"])] + [_latlng(l["endLocation"]) for l in legs]
    return {
        "miles": round(route.get("distanceMeters", 0) / METERS_PER_MILE, 1),
        "legs": [0.0] + [round(l.get("distanceMeters", 0) / METERS_PER_MILE, 1) for l in legs],
        "points": points,
        "geometry": _thin(decode_polyline(route.get("polyline", {}).get("encodedPolyline", ""))),
    }


def _latlng(loc: dict) -> tuple[float, float]:
    ll = loc.get("latLng", {})
    return (ll.get("latitude"), ll.get("longitude"))


# --------------------------------------------------------------------------- OpenRouteService

def _ors(addresses: list[str]) -> dict:
    coords = []
    for a in addresses:
        r = _client.get("https://api.openrouteservice.org/geocode/search",
                        params={"api_key": config.ORS_API_KEY, "text": a, "boundary.country": "US", "size": 1})
        feats = _json(r).get("features") or []
        if not feats:
            raise RoutingError(f"Address not found: {a}")
        lng, lat = feats[0]["geometry"]["coordinates"][:2]
        coords.append([lng, lat])

    r = _client.post(
        "https://api.openrouteservice.org/v2/directions/driving-hgv/geojson",
        json={"coordinates": coords, "units": "mi"},
        headers={"Authorization": config.ORS_API_KEY},
    )
    feats = _json(r).get("features") or []
    if not feats:
        raise RoutingError("OpenRouteService found no route")
    props = feats[0].get("properties", {})
    segs = props.get("segments") or []
    return {
        "miles": round(props.get("summary", {}).get("distance", 0), 1),
        "legs": [0.0] + [round(s.get("distance", 0), 1) for s in segs],
        "points": [(c[1], c[0]) for c in coords],
        "geometry": _thin([[c[1], c[0]] for c in feats[0].get("geometry", {}).get("coordinates", [])]),
    }


# --------------------------------------------------------------------------- helpers

def _json(r: httpx.Response) -> dict:
    try:
        data = r.json()
    except ValueError:
        raise RoutingError(f"HTTP {r.status_code}: {r.text[:200]}")
    if r.status_code != 200:
        err = data.get("error")
        msg = err.get("message") if isinstance(err, dict) else (err or r.text[:200])
        if r.status_code == 429:
            global _paused_until
            _paused_until = time.time() + PAUSE_SECONDS
            raise QuotaError(f"Route limit reached (HTTP 429) - it continues automatically later: {msg}")
        raise RoutingError(f"HTTP {r.status_code}: {msg}")
    return data


def decode_polyline(s: str) -> list[list[float]]:
    """Google encoded polyline -> [[lat, lng], ...]"""
    pts, i, lat, lng = [], 0, 0, 0
    while i < len(s):
        for which in (0, 1):
            shift = result = 0
            while True:
                b = ord(s[i]) - 63
                i += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            delta = ~(result >> 1) if result & 1 else result >> 1
            if which == 0:
                lat += delta
            else:
                lng += delta
        pts.append([lat / 1e5, lng / 1e5])
    return pts


def _thin(pts: list, max_points: int = 1500) -> list:
    """Keep the map line light: at most max_points points (always keeps the last one)."""
    if len(pts) <= max_points:
        return pts
    step = len(pts) / max_points
    out = [pts[int(i * step)] for i in range(max_points)]
    out[-1] = pts[-1]
    return out
