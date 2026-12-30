"""Parsers for Google Maps / Street View URLs, coordinates, and panorama IDs."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

import aiohttp


@dataclass(slots=True)
class StreetViewTarget:
    """Parsed location or panorama reference extracted from user input."""

    pano_id: str | None = None
    lat: float | None = None
    lon: float | None = None
    heading: float | None = None
    pitch: float | None = None
    fov: float | None = None
    raw_input: str = ""


_SHORT_URL_HOSTS = {
    "maps.app.goo.gl",
    "goo.gl",
    "g.co",
}

# Standard Google Maps Street View URL:
# /maps/@40.7580,-73.9855,3a,75y,90h,90t/data=!3m6!1e1!3m4!1s<PANO_ID>!2e0!...
_AT_PATTERN = re.compile(
    r"@(?P<lat>-?\d+(?:\.\d+)?),(?P<lon>-?\d+(?:\.\d+)?)(?:,(?P<params>[^/]+))?"
)
_DATA_PANO_PATTERN = re.compile(r"!1s([A-Za-z0-9_\-]{15,})")
_LATLON_PATTERN = re.compile(
    r"^\s*(?P<lat>-?\d+(?:\.\d+)?)\s*[,;\s]\s*(?P<lon>-?\d+(?:\.\d+)?)\s*$"
)
_PANO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_\-]{15,80}$")


def _parse_float(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        v = float(value)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


async def resolve_short_url(url: str, timeout: float = 10.0) -> str:
    """Follow redirects for short Google Maps URLs (e.g. maps.app.goo.gl)."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or parsed.netloc.lower() not in _SHORT_URL_HOSTS:
        return url
    async with aiohttp.ClientSession() as session:
        async with session.get(
            url,
            allow_redirects=True,
            timeout=aiohttp.ClientTimeout(total=timeout),
            headers={"User-Agent": "Mozilla/5.0"},
        ) as resp:
            return str(resp.url)


def parse_target(text: str) -> StreetViewTarget:
    """Parse a Google Street View URL, `lat,lon` pair, or raw `pano_id`.

    Supports:
    - Full Google Maps Street View URLs (`@lat,lon,3a,fov y,heading h,tilt t/data=...!1s<pano_id>...`)
    - Google Maps API pano URLs (`?api=1&map_action=pano&pano=...&viewpoint=lat,lon&heading=...`)
    - Legacy `cbll=lat,lon` / `panoid=...` URLs
    - Raw `lat, lon` strings
    - Raw Google panorama IDs
    """
    raw = text.strip()
    if not raw:
        raise ValueError("Empty Street View target")

    # 1. Plain lat, lon pair
    m_ll = _LATLON_PATTERN.match(raw)
    if m_ll:
        lat = float(m_ll.group("lat"))
        lon = float(m_ll.group("lon"))
        if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            return StreetViewTarget(lat=lat, lon=lon, raw_input=raw)

    # 2. URL
    if raw.startswith(("http://", "https://")) or "google.com/maps" in raw:
        url = raw if raw.startswith(("http://", "https://")) else f"https://{raw}"
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)

        target = StreetViewTarget(raw_input=raw)

        # Query params (?api=1&map_action=pano&pano=...&viewpoint=lat,lon&heading=...&pitch=...&fov=...)
        for key in ("pano", "panoid", "pano_id"):
            if key in qs and qs[key]:
                target.pano_id = qs[key][0]
                break

        for key in ("viewpoint", "cbll", "ll", "q"):
            if key in qs and qs[key]:
                m = _LATLON_PATTERN.match(qs[key][0])
                if m:
                    target.lat = float(m.group("lat"))
                    target.lon = float(m.group("lon"))
                    break

        if "heading" in qs:
            target.heading = _parse_float(qs["heading"][0])
        if "pitch" in qs:
            target.pitch = _parse_float(qs["pitch"][0])
        if "fov" in qs:
            target.fov = _parse_float(qs["fov"][0])

        # Legacy cbp=12,<heading>,,<zoom>,<pitch>
        if "cbp" in qs and qs["cbp"]:
            parts = qs["cbp"][0].split(",")
            if len(parts) >= 2 and target.heading is None:
                target.heading = _parse_float(parts[1])
            if len(parts) >= 5 and target.pitch is None:
                p = _parse_float(parts[4])
                if p is not None:
                    target.pitch = -p

        # @lat,lon,3a,75y,90h,90t
        m_at = _AT_PATTERN.search(url)
        if m_at:
            if target.lat is None:
                target.lat = float(m_at.group("lat"))
            if target.lon is None:
                target.lon = float(m_at.group("lon"))
            params = m_at.group("params") or ""
            for token in params.split(","):
                if token.endswith("y") and target.fov is None:
                    target.fov = _parse_float(token[:-1])
                elif token.endswith("h") and target.heading is None:
                    target.heading = _parse_float(token[:-1])
                elif token.endswith("t") and target.pitch is None:
                    tilt = _parse_float(token[:-1])
                    if tilt is not None:
                        target.pitch = tilt - 90.0

        # !1s<pano_id> inside /data=...
        if target.pano_id is None:
            m_pano = _DATA_PANO_PATTERN.search(url)
            if m_pano:
                candidate = m_pano.group(1)
                # Filter out place/feature IDs like 0x...:0x...
                if ":" not in candidate:
                    target.pano_id = candidate

        if target.pano_id is not None or (target.lat is not None and target.lon is not None):
            return target
        raise ValueError(f"Could not extract panorama ID or coordinates from URL: {raw}")

    # 3. Raw panorama ID
    if _PANO_ID_PATTERN.match(raw):
        return StreetViewTarget(pano_id=raw, raw_input=raw)

    raise ValueError(
        f"Unrecognized Street View target '{raw}'. Provide a Google Maps URL, 'lat,lon', or pano_id."
    )


async def parse_target_async(text: str) -> StreetViewTarget:
    """Resolve short Google Maps URLs if needed, then parse into a StreetViewTarget."""
    resolved = await resolve_short_url(text)
    return parse_target(resolved)
