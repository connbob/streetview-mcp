"""Async Google Street View client built on top of `streetlevel`."""

from __future__ import annotations

import asyncio
import json
import math
import random
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar

import aiohttp
from PIL import Image
from streetlevel import streetview
from streetlevel.streetview.panorama import CaptureDate, StreetViewPanorama

from streetview_mcp.metadata import save_image_with_metadata
from streetview_mcp.projection import equirectangular_to_perspective
from streetview_mcp.urls import StreetViewTarget, parse_target_async

_T = TypeVar("_T")

_RETRYABLE_EXCEPTIONS = (
    aiohttp.ClientError,
    asyncio.TimeoutError,
    json.JSONDecodeError,
)


def _rad_to_deg(val: float | None, *, wrap_360: bool = False) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    deg = math.degrees(val)
    return deg % 360.0 if wrap_360 else deg


def _format_date(date_obj: CaptureDate | datetime | None) -> tuple[str | None, int | None, int | None, int | None]:
    if date_obj is None:
        return None, None, None, None
    if isinstance(date_obj, datetime):
        return date_obj.strftime("%Y-%m-%d"), date_obj.year, date_obj.month, date_obj.day
    year = getattr(date_obj, "year", None)
    month = getattr(date_obj, "month", None)
    day = getattr(date_obj, "day", None)
    if year is None:
        return None, None, None, None
    if month is not None and day is not None:
        return f"{year:04d}-{month:02d}-{day:02d}", year, month, day
    if month is not None:
        return f"{year:04d}-{month:02d}", year, month, None
    return f"{year:04d}", year, None, None


def serialize_panorama(pano: StreetViewPanorama) -> dict[str, Any]:
    """Convert a `StreetViewPanorama` object into a clean JSON-serializable dict."""
    date_str, year, month, day = _format_date(pano.date)
    heading_deg = _rad_to_deg(pano.heading, wrap_360=True)
    pitch_deg = _rad_to_deg(pano.pitch)
    roll_deg = _rad_to_deg(pano.roll)

    image_sizes: list[dict[str, int]] = []
    if pano.image_sizes:
        for idx, sz in enumerate(pano.image_sizes):
            image_sizes.append({"zoom": idx, "width": int(sz.x), "height": int(sz.y)})

    links: list[dict[str, Any]] = []
    for link in pano.links or []:
        linked_pano = getattr(link, "pano", None)
        if linked_pano is None:
            continue
        links.append(
            {
                "pano_id": linked_pano.id,
                "lat": linked_pano.lat,
                "lon": linked_pano.lon,
                "direction_deg": _rad_to_deg(link.direction, wrap_360=True),
            }
        )

    historical: list[dict[str, Any]] = []
    for hp in pano.historical or []:
        h_date, h_year, h_month, h_day = _format_date(hp.date)
        historical.append(
            {
                "pano_id": hp.id,
                "date": h_date,
                "year": h_year,
                "month": h_month,
                "day": h_day,
            }
        )

    street_names: list[str] = []
    for sn in pano.street_names or []:
        name_obj = getattr(sn, "name", None)
        val = getattr(name_obj, "value", None) if name_obj is not None else str(sn)
        if val:
            street_names.append(val)

    address: list[str] = []
    for addr in pano.address or []:
        val = getattr(addr, "value", None)
        if val:
            address.append(val)

    permalink: str | None = None
    if pano.lat is not None and pano.lon is not None:
        try:
            permalink = pano.permalink(heading=heading_deg or 0.0)
        except Exception:
            permalink = None

    return {
        "pano_id": pano.id,
        "lat": pano.lat,
        "lon": pano.lon,
        "elevation_m": pano.elevation,
        "heading_deg": round(heading_deg, 4) if heading_deg is not None else None,
        "pitch_deg": round(pitch_deg, 4) if pitch_deg is not None else None,
        "roll_deg": round(roll_deg, 4) if roll_deg is not None else None,
        "date": date_str,
        "year": year,
        "month": month,
        "day": day,
        "country_code": pano.country_code,
        "street_names": street_names,
        "address": address,
        "copyright": pano.copyright_message,
        "source": pano.source,
        "is_third_party": bool(getattr(pano, "is_third_party", False)),
        "max_zoom": len(image_sizes) - 1 if image_sizes else None,
        "image_sizes": image_sizes,
        "links": links,
        "historical": historical,
        "permalink": permalink,
    }


def choose_optimal_zoom(
    pano: StreetViewPanorama,
    *,
    output_width: int,
    fov_deg: float,
    requested_zoom: int | None = None,
) -> int:
    """Pick the best available zoom level for either an explicit request or perspective crop."""
    max_zoom = (len(pano.image_sizes) - 1) if pano.image_sizes else 5
    if requested_zoom is not None:
        return max(0, min(requested_zoom, max_zoom))

    if not pano.image_sizes:
        return min(3, max_zoom)

    # Required equirectangular width so angular pixel density >= output perspective width
    needed_w = output_width * (360.0 / max(fov_deg, 10.0))
    for z, sz in enumerate(pano.image_sizes):
        if sz.x >= needed_w:
            return z
    return max_zoom


def format_output_filename(
    template: str,
    meta: dict[str, Any],
    *,
    index: int = 0,
    suffix: str = ".jpg",
) -> str:
    """Expand SVD360-style filename tokens like `{pano_id}`, `{lat}`, `{lon}`, `{date}`, `{index}`."""
    safe_date = (meta.get("date") or "unknown").replace("/", "-")
    tokens = {
        "index": f"{index:04d}",
        "pano_id": meta.get("pano_id") or "unknown",
        "lat": f"{meta['lat']:.6f}" if meta.get("lat") is not None else "0.000000",
        "lon": f"{meta['lon']:.6f}" if meta.get("lon") is not None else "0.000000",
        "year": str(meta.get("year") or "0000"),
        "month": f"{meta['month']:02d}" if meta.get("month") is not None else "00",
        "date": safe_date,
        "heading": f"{meta['heading_deg']:.1f}" if meta.get("heading_deg") is not None else "0.0",
    }
    name = template.format(**tokens)
    if not Path(name).suffix:
        name += suffix
    return name


class StreetViewClient:
    """Reusable async client for Google Street View discovery and image extraction.

    Applies built-in concurrency limits, per-request pacing, separate concurrency capping
    for multi-tile panorama downloads, and exponential backoff on transient HTTP errors.
    """

    def __init__(
        self,
        *,
        max_concurrency: int = 4,
        max_pano_download_concurrency: int = 2,
        request_delay_s: float = 0.05,
        max_rps: float = 10.0,
        timeout_s: float = 30.0,
        max_retries: int = 3,
        retry_base_s: float = 1.0,
    ) -> None:
        self._max_concurrency = max(1, max_concurrency)
        self._max_pano_download_concurrency = max(1, max_pano_download_concurrency)
        self._request_delay_s = max(0.0, request_delay_s)
        self._min_interval_s = (1.0 / max_rps) if max_rps > 0 else 0.0
        self._timeout = aiohttp.ClientTimeout(total=timeout_s)
        self._max_retries = max(0, max_retries)
        self._retry_base_s = max(0.1, retry_base_s)
        self._session: aiohttp.ClientSession | None = None
        self._semaphore = asyncio.Semaphore(self._max_concurrency)
        self._pano_semaphore = asyncio.Semaphore(self._max_pano_download_concurrency)
        self._rate_lock = asyncio.Lock()
        self._last_request_ts = 0.0

    async def __aenter__(self) -> StreetViewClient:
        await self._ensure_session()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(limit=self._max_concurrency * 4)
            self._session = aiohttp.ClientSession(connector=connector, timeout=self._timeout)
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _pace(self) -> None:
        if self._min_interval_s <= 0:
            return
        async with self._rate_lock:
            now = time.monotonic()
            wait = self._min_interval_s - (now - self._last_request_ts)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request_ts = time.monotonic()

    async def _run_with_retry(
        self,
        fn: Callable[[], Awaitable[_T]],
        *,
        semaphore: asyncio.Semaphore | None = None,
    ) -> _T:
        sem = semaphore or self._semaphore
        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                async with sem:
                    await self._pace()
                    result = await fn()
                    if self._request_delay_s > 0:
                        await asyncio.sleep(self._request_delay_s)
                    return result
            except _RETRYABLE_EXCEPTIONS as exc:
                last_exc = exc
                if attempt >= self._max_retries:
                    raise
                backoff = self._retry_base_s * (2**attempt) + random.uniform(0.0, 0.35)
                await asyncio.sleep(backoff)
        assert last_exc is not None
        raise last_exc

    async def find_panorama(
        self,
        *,
        target: str | None = None,
        pano_id: str | None = None,
        lat: float | None = None,
        lon: float | None = None,
        radius: int = 50,
        search_third_party: bool = False,
        locale: str = "en",
        enrich_metadata: bool = True,
    ) -> tuple[StreetViewPanorama | None, StreetViewTarget | None]:
        """Resolve a panorama from a URL, `lat,lon`, or `pano_id`."""
        parsed: StreetViewTarget | None = None
        if target:
            parsed = await parse_target_async(target)
            if pano_id is None:
                pano_id = parsed.pano_id
            if lat is None:
                lat = parsed.lat
            if lon is None:
                lon = parsed.lon

        session = await self._ensure_session()
        pano: StreetViewPanorama | None = None

        if pano_id:
            pano = await self._run_with_retry(
                lambda: streetview.find_panorama_by_id_async(pano_id, session, locale=locale)
            )
        if pano is None and lat is not None and lon is not None:
            pano = await self._run_with_retry(
                lambda: streetview.find_panorama_async(
                    lat,
                    lon,
                    session,
                    radius=radius,
                    locale=locale,
                    search_third_party=search_third_party,
                )
            )
            if pano is not None and enrich_metadata and not pano.image_sizes:
                found_id = pano.id
                enriched = await self._run_with_retry(
                    lambda: streetview.find_panorama_by_id_async(found_id, session, locale=locale)
                )
                if enriched is not None:
                    pano = enriched

        return pano, parsed

    async def get_coverage_tile(
        self, tile_x: int, tile_y: int
    ) -> list[StreetViewPanorama]:
        """Fetch all Street View panoramas listed on a zoom-17 Slippy Map tile."""
        session = await self._ensure_session()
        panos = await self._run_with_retry(
            lambda: streetview.get_coverage_tile_async(tile_x, tile_y, session)
        )
        return panos or []

    async def fetch_equirectangular(
        self,
        pano: StreetViewPanorama,
        *,
        zoom: int = 3,
    ) -> tuple[Image.Image, int]:
        """Download and stitch the 360° equirectangular panorama image."""
        session = await self._ensure_session()
        if not pano.image_sizes:
            enriched = await self._run_with_retry(
                lambda: streetview.find_panorama_by_id_async(pano.id, session)
            )
            if enriched is not None:
                pano = enriched

        effective_zoom = choose_optimal_zoom(pano, output_width=0, fov_deg=90.0, requested_zoom=zoom)
        img = await self._run_with_retry(
            lambda: streetview.get_panorama_async(pano, session, zoom=effective_zoom),
            semaphore=self._pano_semaphore,
        )
        return img, effective_zoom

    async def download_equirectangular(
        self,
        pano: StreetViewPanorama,
        output_path: str | Path,
        *,
        zoom: int = 4,
        quality: int = 92,
        embed_metadata: bool = True,
        write_json_sidecar: bool = True,
    ) -> dict[str, Any]:
        """Download, stitch, and save a 360° equirectangular panorama with EXIF/GPano tags."""
        if not pano.image_sizes:
            enriched, _ = await self.find_panorama(pano_id=pano.id)
            if enriched is not None:
                pano = enriched

        img, effective_zoom = await self.fetch_equirectangular(pano, zoom=zoom)
        meta = serialize_panorama(pano)

        saved_path = save_image_with_metadata(
            img,
            output_path,
            is_equirectangular=True,
            quality=quality,
            lat=meta["lat"],
            lon=meta["lon"],
            elevation=meta["elevation_m"],
            heading_deg=meta["heading_deg"],
            pitch_deg=meta["pitch_deg"],
            roll_deg=meta["roll_deg"],
            capture_date=meta["date"],
            pano_id=meta["pano_id"],
            copyright_text=meta["copyright"],
            embed_metadata=embed_metadata,
        )

        json_path: str | None = None
        if write_json_sidecar:
            sidecar = saved_path.with_suffix(".json")
            sidecar_payload = {
                **meta,
                "image_path": str(saved_path.resolve()),
                "image_width": img.width,
                "image_height": img.height,
                "zoom_used": effective_zoom,
            }
            sidecar.write_text(json.dumps(sidecar_payload, indent=2), encoding="utf-8")
            json_path = str(sidecar.resolve())

        return {
            "path": str(saved_path.resolve()),
            "json_path": json_path,
            "width": img.width,
            "height": img.height,
            "zoom_used": effective_zoom,
            "metadata": meta,
        }

    async def render_perspective(
        self,
        pano: StreetViewPanorama,
        *,
        heading_deg: float | None = None,
        yaw_deg: float | None = None,
        pitch_deg: float = 0.0,
        fov_deg: float = 90.0,
        width: int = 1024,
        height: int = 768,
        zoom: int | None = None,
        output_path: str | Path | None = None,
        quality: int = 90,
        embed_metadata: bool = True,
    ) -> tuple[Image.Image, dict[str, Any]]:
        """Fetch a panorama at optimal zoom and render a flat perspective view."""
        if not pano.image_sizes:
            enriched, _ = await self.find_panorama(pano_id=pano.id)
            if enriched is not None:
                pano = enriched

        meta = serialize_panorama(pano)
        effective_zoom = choose_optimal_zoom(
            pano,
            output_width=width,
            fov_deg=fov_deg,
            requested_zoom=zoom,
        )
        equirect, used_zoom = await self.fetch_equirectangular(pano, zoom=effective_zoom)

        pano_heading = meta["heading_deg"]
        if heading_deg is not None:
            view_img = equirectangular_to_perspective(
                equirect,
                absolute_heading_deg=heading_deg,
                pano_heading_deg=pano_heading,
                pitch_deg=pitch_deg,
                fov_deg=fov_deg,
                width=width,
                height=height,
            )
            effective_heading = heading_deg % 360.0
        else:
            rel_yaw = yaw_deg or 0.0
            view_img = equirectangular_to_perspective(
                equirect,
                yaw_deg=rel_yaw,
                pitch_deg=pitch_deg,
                fov_deg=fov_deg,
                width=width,
                height=height,
            )
            effective_heading = (
                (pano_heading + rel_yaw) % 360.0 if pano_heading is not None else rel_yaw % 360.0
            )

        saved_path: str | None = None
        if output_path is not None:
            out = save_image_with_metadata(
                view_img,
                output_path,
                is_equirectangular=False,
                quality=quality,
                lat=meta["lat"],
                lon=meta["lon"],
                elevation=meta["elevation_m"],
                heading_deg=effective_heading,
                capture_date=meta["date"],
                pano_id=meta["pano_id"],
                copyright_text=meta["copyright"],
                embed_metadata=embed_metadata,
            )
            saved_path = str(out.resolve())

        info = {
            "path": saved_path,
            "width": view_img.width,
            "height": view_img.height,
            "source_zoom": used_zoom,
            "heading_deg": round(effective_heading, 4),
            "pitch_deg": pitch_deg,
            "fov_deg": fov_deg,
            "pano_id": meta["pano_id"],
            "lat": meta["lat"],
            "lon": meta["lon"],
            "date": meta["date"],
            "permalink": pano.permalink(
                heading=effective_heading, pitch=pitch_deg + 90.0, fov=fov_deg
            )
            if pano.lat is not None and pano.lon is not None
            else None,
        }
        return view_img, info
