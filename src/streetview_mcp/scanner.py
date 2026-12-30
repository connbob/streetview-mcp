"""Area (bbox / GeoJSON polygon) and path (polyline) Street View discovery and batch downloading."""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path
from typing import Any

from shapely.geometry import LineString, Point, box, shape
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union
from streetlevel import streetview
from streetlevel.streetview.panorama import StreetViewPanorama

from streetview_mcp.client import (
    StreetViewClient,
    choose_optimal_zoom,
    format_output_filename,
    serialize_panorama,
)
from streetview_mcp.metadata import save_image_with_metadata
from streetview_mcp.projection import equirectangular_to_perspective

EARTH_RADIUS_M = 6_371_008.8


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two WGS84 coordinates in meters."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def initial_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial compass bearing in degrees clockwise from True North."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dlam = math.radians(lon2 - lon1)
    x = math.sin(dlam) * math.cos(phi2)
    y = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlam)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def tile_to_bbox(tile_x: int, tile_y: int, zoom: int = 17) -> tuple[float, float, float, float]:
    """Return `(min_lon, min_lat, max_lon, max_lat)` for a Slippy Map XYZ tile."""
    n = 2**zoom

    def _tile_lon(x: int) -> float:
        return x / n * 360.0 - 180.0

    def _tile_lat(y: int) -> float:
        return math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * y / n))))

    min_lon = _tile_lon(tile_x)
    max_lon = _tile_lon(tile_x + 1)
    max_lat = _tile_lat(tile_y)
    min_lat = _tile_lat(tile_y + 1)
    return (min_lon, min_lat, max_lon, max_lat)


def parse_area_geometry(
    *,
    bbox: list[float] | tuple[float, float, float, float] | None = None,
    geojson: dict[str, Any] | str | None = None,
) -> BaseGeometry:
    """Build a Shapely area geometry from a `[min_lon, min_lat, max_lon, max_lat]` bbox or GeoJSON."""
    if bbox is not None:
        if len(bbox) != 4:
            raise ValueError("bbox must have 4 elements: [min_lon, min_lat, max_lon, max_lat]")
        min_lon, min_lat, max_lon, max_lat = [float(v) for v in bbox]
        if not (-180.0 <= min_lon < max_lon <= 180.0 and -85.0 <= min_lat < max_lat <= 85.0):
            raise ValueError(
                f"Invalid bbox [min_lon, min_lat, max_lon, max_lat]: {bbox}"
            )
        return box(min_lon, min_lat, max_lon, max_lat)

    if geojson is not None:
        obj: dict[str, Any]
        if isinstance(geojson, str):
            trimmed = geojson.strip()
            if trimmed.startswith("{"):
                obj = json.loads(trimmed)
            else:
                obj = json.loads(Path(trimmed).read_text(encoding="utf-8"))
        else:
            obj = geojson

        gtype = obj.get("type")
        if gtype == "FeatureCollection":
            geoms = [shape(f["geometry"]) for f in obj.get("features", []) if f.get("geometry")]
            if not geoms:
                raise ValueError("GeoJSON FeatureCollection contains no geometries")
            return unary_union(geoms)
        if gtype == "Feature":
            if not obj.get("geometry"):
                raise ValueError("GeoJSON Feature has no geometry")
            return shape(obj["geometry"])
        return shape(obj)

    raise ValueError("Provide either `bbox` or `geojson` to define the scan area")


def enumerate_coverage_tiles(
    geom: BaseGeometry,
    *,
    zoom: int = 17,
    max_tiles: int = 150,
) -> list[tuple[int, int]]:
    """List zoom-17 Slippy Map tiles intersecting `geom`."""
    min_lon, min_lat, max_lon, max_lat = geom.bounds
    tx_min, ty_min = streetview.wgs84_to_tile_coord(max_lat, min_lon, zoom)
    tx_max, ty_max = streetview.wgs84_to_tile_coord(min_lat, max_lon, zoom)

    x0, x1 = min(tx_min, tx_max), max(tx_min, tx_max)
    y0, y1 = min(ty_min, ty_max), max(ty_min, ty_max)

    tiles: list[tuple[int, int]] = []
    for tx in range(x0, x1 + 1):
        for ty in range(y0, y1 + 1):
            tbox = box(*tile_to_bbox(tx, ty, zoom))
            if geom.intersects(tbox):
                tiles.append((tx, ty))
                if len(tiles) > max_tiles:
                    raise ValueError(
                        f"Selected area intersects more than max_tiles={max_tiles} zoom-17 tiles "
                        f"(roughly >{max_tiles * 0.025:.1f} km²). Narrow the area or raise max_tiles."
                    )
    return tiles


def sample_polyline(
    waypoints: list[tuple[float, float]],
    *,
    spacing_m: float = 25.0,
    max_samples: int = 500,
) -> list[dict[str, float]]:
    """Interpolate sample points along `(lat, lon)` waypoints at `spacing_m` intervals."""
    if len(waypoints) < 2:
        raise ValueError("Path requires at least 2 waypoints")
    if spacing_m <= 0:
        raise ValueError("spacing_m must be positive")

    samples: list[dict[str, float]] = []
    cumulative_m = 0.0
    next_sample_m = 0.0

    for i in range(len(waypoints) - 1):
        lat1, lon1 = waypoints[i]
        lat2, lon2 = waypoints[i + 1]
        seg_len = haversine_m(lat1, lon1, lat2, lon2)
        if seg_len < 1e-6:
            continue
        bearing = initial_bearing_deg(lat1, lon1, lat2, lon2)

        while next_sample_m <= cumulative_m + seg_len:
            frac = (next_sample_m - cumulative_m) / seg_len
            lat = lat1 + (lat2 - lat1) * frac
            lon = lon1 + (lon2 - lon1) * frac
            samples.append(
                {
                    "lat": lat,
                    "lon": lon,
                    "distance_m": round(next_sample_m, 2),
                    "bearing_deg": round(bearing, 2),
                }
            )
            if len(samples) >= max_samples:
                return samples
            next_sample_m += spacing_m

        cumulative_m += seg_len

    # Ensure final endpoint is included if far enough from last sample
    end_lat, end_lon = waypoints[-1]
    if not samples or haversine_m(samples[-1]["lat"], samples[-1]["lon"], end_lat, end_lon) > spacing_m * 0.25:
        if len(samples) < max_samples:
            prev_lat, prev_lon = waypoints[-2]
            samples.append(
                {
                    "lat": end_lat,
                    "lon": end_lon,
                    "distance_m": round(cumulative_m, 2),
                    "bearing_deg": round(initial_bearing_deg(prev_lat, prev_lon, end_lat, end_lon), 2),
                }
            )
    return samples


def parse_path_waypoints(
    *,
    waypoints: list[list[float]] | list[tuple[float, float]] | None = None,
    geojson: dict[str, Any] | str | None = None,
) -> list[tuple[float, float]]:
    """Extract `(lat, lon)` waypoints from a list of `[lat, lon]` pairs or a GeoJSON LineString."""
    if waypoints is not None:
        pts = [(float(p[0]), float(p[1])) for p in waypoints]
        if len(pts) < 2:
            raise ValueError("Provide at least 2 [lat, lon] waypoints")
        return pts

    if geojson is not None:
        geom = parse_area_geometry(geojson=geojson)
        if isinstance(geom, LineString):
            # GeoJSON coordinates are (lon, lat); convert to (lat, lon)
            return [(float(lat), float(lon)) for lon, lat in geom.coords]
        if geom.geom_type == "MultiLineString":
            pts: list[tuple[float, float]] = []
            for line in geom.geoms:
                pts.extend((float(lat), float(lon)) for lon, lat in line.coords)
            return pts
        raise ValueError(f"Expected LineString or MultiLineString GeoJSON, got {geom.geom_type}")

    raise ValueError("Provide either `waypoints` or `geojson` for path scanning")


def spatial_thin(
    panos: list[dict[str, Any]],
    min_spacing_m: float,
) -> list[dict[str, Any]]:
    """Keep panoramas separated by at least `min_spacing_m` meters."""
    if min_spacing_m <= 0:
        return panos
    kept: list[dict[str, Any]] = []
    for p in panos:
        lat, lon = p.get("lat"), p.get("lon")
        if lat is None or lon is None:
            continue
        if all(haversine_m(lat, lon, k["lat"], k["lon"]) >= min_spacing_m for k in kept):
            kept.append(p)
    return kept


def panoramas_to_geojson(panos: list[dict[str, Any]]) -> dict[str, Any]:
    """Convert a list of serialized panorama records into a GeoJSON FeatureCollection."""
    features = []
    for p in panos:
        if p.get("lat") is None or p.get("lon") is None:
            continue
        props = {k: v for k, v in p.items() if k not in ("lat", "lon")}
        features.append(
            {
                "type": "Feature",
                "geometry": {
                    "type": "Point",
                    "coordinates": [p["lon"], p["lat"]],
                },
                "properties": props,
            }
        )
    return {"type": "FeatureCollection", "features": features}


def _passes_year_filter(meta: dict[str, Any], min_year: int | None, max_year: int | None) -> bool:
    if min_year is None and max_year is None:
        return True
    year = meta.get("year")
    if year is None:
        return False
    if min_year is not None and year < min_year:
        return False
    if max_year is not None and year > max_year:
        return False
    return True


async def scan_area(
    client: StreetViewClient,
    *,
    bbox: list[float] | None = None,
    geojson: dict[str, Any] | str | None = None,
    min_spacing_m: float = 0.0,
    max_results: int = 100,
    max_tiles: int = 150,
    min_year: int | None = None,
    max_year: int | None = None,
    enrich_metadata: bool = False,
) -> dict[str, Any]:
    """Discover Street View panoramas inside a bounding box or GeoJSON polygon."""
    geom = parse_area_geometry(bbox=bbox, geojson=geojson)
    tiles = enumerate_coverage_tiles(geom, zoom=17, max_tiles=max_tiles)

    tile_results = await asyncio.gather(
        *(client.get_coverage_tile(tx, ty) for tx, ty in tiles),
        return_exceptions=True,
    )

    seen: dict[str, StreetViewPanorama] = {}
    tile_errors = 0
    for res in tile_results:
        if isinstance(res, Exception):
            tile_errors += 1
            continue
        for p in res:
            if p.id in seen or p.lat is None or p.lon is None:
                continue
            if geom.covers(Point(p.lon, p.lat)):
                seen[p.id] = p

    serialized = [serialize_panorama(p) for p in seen.values()]
    serialized.sort(key=lambda d: (d["lat"], d["lon"], d["pano_id"]))
    if min_spacing_m > 0:
        serialized = spatial_thin(serialized, min_spacing_m)

    need_enrich = enrich_metadata or min_year is not None or max_year is not None
    final_records: list[dict[str, Any]] = []
    if need_enrich:
        # Enrich up to a reasonable ceiling so year filters can fill max_results
        candidates = serialized[: max(max_results * 3, max_results)]
        enriched_list = await asyncio.gather(
            *(client.find_panorama(pano_id=c["pano_id"], enrich_metadata=False) for c in candidates),
            return_exceptions=True,
        )
        for item in enriched_list:
            if isinstance(item, Exception):
                continue
            pano_obj, _ = item
            if pano_obj is None:
                continue
            meta = serialize_panorama(pano_obj)
            if _passes_year_filter(meta, min_year, max_year):
                final_records.append(meta)
                if len(final_records) >= max_results:
                    break
    else:
        final_records = serialized[:max_results]

    return {
        "tiles_queried": len(tiles),
        "tile_errors": tile_errors,
        "total_discovered_in_area": len(seen),
        "count": len(final_records),
        "bounds": list(geom.bounds),
        "panoramas": final_records,
    }


async def scan_path(
    client: StreetViewClient,
    *,
    waypoints: list[list[float]] | list[tuple[float, float]] | None = None,
    geojson: dict[str, Any] | str | None = None,
    spacing_m: float = 25.0,
    search_radius_m: int = 35,
    max_results: int = 100,
    min_year: int | None = None,
    max_year: int | None = None,
    search_third_party: bool = False,
) -> dict[str, Any]:
    """Discover sequential Street View panoramas along a polyline or GeoJSON LineString."""
    pts = parse_path_waypoints(waypoints=waypoints, geojson=geojson)
    samples = sample_polyline(pts, spacing_m=spacing_m, max_samples=max(max_results * 2, 200))

    async def _lookup(sample: dict[str, float]) -> tuple[dict[str, float], StreetViewPanorama | None]:
        pano, _ = await client.find_panorama(
            lat=sample["lat"],
            lon=sample["lon"],
            radius=search_radius_m,
            search_third_party=search_third_party,
            enrich_metadata=True,
        )
        return sample, pano

    results = await asyncio.gather(*(_lookup(s) for s in samples), return_exceptions=True)

    seen_ids: set[str] = set()
    records: list[dict[str, Any]] = []
    for item in results:
        if isinstance(item, Exception):
            continue
        sample, pano = item
        if pano is None or pano.id in seen_ids:
            continue
        meta = serialize_panorama(pano)
        if not _passes_year_filter(meta, min_year, max_year):
            continue
        seen_ids.add(pano.id)
        meta["path_distance_m"] = sample["distance_m"]
        meta["path_bearing_deg"] = sample["bearing_deg"]
        records.append(meta)
        if len(records) >= max_results:
            break

    return {
        "samples_queried": len(samples),
        "spacing_m": spacing_m,
        "count": len(records),
        "panoramas": records,
    }


async def batch_download_panoramas(
    client: StreetViewClient,
    panoramas: list[dict[str, Any]],
    output_dir: str | Path,
    *,
    mode: str = "equirectangular",
    zoom: int | None = None,
    quality: int = 90,
    filename_template: str = "{index}_{pano_id}_{date}",
    embed_metadata: bool = True,
    write_json_sidecars: bool = True,
    resume: bool = True,
    # Perspective options when mode == "perspective"
    headings: list[float] | None = None,
    use_path_bearing: bool = False,
    pitch_deg: float = 0.0,
    fov_deg: float = 90.0,
    width: int = 1024,
    height: int = 768,
) -> dict[str, Any]:
    """Batch-download 360° equirectangular panos or perspective crops and emit a GeoJSON manifest."""
    out_root = Path(output_dir)
    out_root.mkdir(parents=True, exist_ok=True)

    downloaded: list[dict[str, Any]] = []
    skipped: list[str] = []
    errors: list[dict[str, str]] = []

    async def _process_one(idx: int, rec: dict[str, Any]) -> None:
        pid = rec["pano_id"]
        try:
            pano, _ = await client.find_panorama(pano_id=pid)
            if pano is None:
                errors.append({"pano_id": pid, "error": "Panorama not found"})
                return
            meta = serialize_panorama(pano)
            base_name = format_output_filename(filename_template, meta, index=idx, suffix=".jpg")

            if mode == "equirectangular":
                target_path = out_root / base_name
                if resume and target_path.exists():
                    skipped.append(pid)
                    downloaded.append({**rec, **meta, "image_path": str(target_path.resolve()), "skipped": True})
                    return
                res = await client.download_equirectangular(
                    pano,
                    target_path,
                    zoom=zoom if zoom is not None else 3,
                    quality=quality,
                    embed_metadata=embed_metadata,
                    write_json_sidecar=write_json_sidecars,
                )
                downloaded.append(
                    {
                        **rec,
                        **res["metadata"],
                        "image_path": res["path"],
                        "json_path": res["json_path"],
                        "width": res["width"],
                        "height": res["height"],
                        "zoom_used": res["zoom_used"],
                    }
                )
            elif mode == "perspective":
                if use_path_bearing and rec.get("path_bearing_deg") is not None:
                    heading_list = [float(rec["path_bearing_deg"])]
                elif headings:
                    heading_list = [float(h) for h in headings]
                else:
                    heading_list = [float(meta["heading_deg"] or 0.0)]

                stem = Path(base_name).stem
                ext = Path(base_name).suffix or ".jpg"
                view_paths: list[str] = []
                pending_views: list[tuple[float, Path]] = []
                for h in heading_list:
                    suffix_h = f"_h{int(round(h % 360.0)):03d}" if len(heading_list) > 1 else ""
                    target_path = out_root / f"{stem}{suffix_h}{ext}"
                    if resume and target_path.exists():
                        view_paths.append(str(target_path.resolve()))
                    else:
                        pending_views.append((h, target_path))

                if pending_views:
                    eff_zoom = choose_optimal_zoom(
                        pano, output_width=width, fov_deg=fov_deg, requested_zoom=zoom
                    )
                    equirect, _ = await client.fetch_equirectangular(pano, zoom=eff_zoom)
                    for h, target_path in pending_views:
                        view_img = equirectangular_to_perspective(
                            equirect,
                            absolute_heading_deg=h,
                            pano_heading_deg=meta["heading_deg"],
                            pitch_deg=pitch_deg,
                            fov_deg=fov_deg,
                            width=width,
                            height=height,
                        )
                        saved = save_image_with_metadata(
                            view_img,
                            target_path,
                            is_equirectangular=False,
                            quality=quality,
                            lat=meta["lat"],
                            lon=meta["lon"],
                            elevation=meta["elevation_m"],
                            heading_deg=h % 360.0,
                            capture_date=meta["date"],
                            pano_id=meta["pano_id"],
                            copyright_text=meta["copyright"],
                            embed_metadata=embed_metadata,
                        )
                        view_paths.append(str(saved.resolve()))
                downloaded.append({**rec, **meta, "image_paths": view_paths})
            else:
                raise ValueError(f"Unsupported download mode '{mode}'; use 'equirectangular' or 'perspective'")
        except Exception as exc:
            errors.append({"pano_id": pid, "error": str(exc)})

    await asyncio.gather(*(_process_one(i, rec) for i, rec in enumerate(panoramas)))

    manifest_geojson_path = out_root / "manifest.geojson"
    manifest_geojson_path.write_text(
        json.dumps(panoramas_to_geojson(downloaded), indent=2), encoding="utf-8"
    )

    return {
        "output_dir": str(out_root.resolve()),
        "mode": mode,
        "requested": len(panoramas),
        "downloaded": len(downloaded) - len(skipped),
        "skipped": len(skipped),
        "errors_count": len(errors),
        "errors": errors[:20],
        "manifest_geojson": str(manifest_geojson_path.resolve()),
        "items": downloaded,
    }
