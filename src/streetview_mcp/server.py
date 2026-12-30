"""MCP server for scraping Google Street View panoramas, perspective crops, and coverage."""

from __future__ import annotations

import io
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Image as MCPImage
from mcp.server.mcpserver import MCPServer
from mcp.types import ImageContent, TextContent
from PIL import Image as PILImage

from streetview_mcp.client import (
    StreetViewClient,
    choose_optimal_zoom,
    format_output_filename,
    serialize_panorama,
)
from streetview_mcp.metadata import save_image_with_metadata
from streetview_mcp.projection import equirectangular_to_perspective
from streetview_mcp.scanner import (
    batch_download_panoramas,
    panoramas_to_geojson,
    scan_area as run_scan_area,
    scan_path as run_scan_path,
)

DEFAULT_OUTPUT_DIR = Path(
    os.environ.get("STREETVIEW_OUTPUT_DIR", str(Path.cwd() / "streetview_output"))
)

_shared_client: StreetViewClient | None = None


def _get_client() -> StreetViewClient:
    global _shared_client
    if _shared_client is None:
        max_concurrency = int(os.environ.get("STREETVIEW_MAX_CONCURRENCY", "4"))
        max_pano_concurrency = int(
            os.environ.get("STREETVIEW_MAX_PANO_DOWNLOAD_CONCURRENCY", "2")
        )
        delay_s = float(os.environ.get("STREETVIEW_REQUEST_DELAY_S", "0.05"))
        max_rps = float(os.environ.get("STREETVIEW_MAX_RPS", "10.0"))
        timeout_s = float(os.environ.get("STREETVIEW_TIMEOUT_S", "30.0"))
        max_retries = int(os.environ.get("STREETVIEW_MAX_RETRIES", "3"))
        retry_base_s = float(os.environ.get("STREETVIEW_RETRY_BASE_S", "1.0"))
        _shared_client = StreetViewClient(
            max_concurrency=max_concurrency,
            max_pano_download_concurrency=max_pano_concurrency,
            request_delay_s=delay_s,
            max_rps=max_rps,
            timeout_s=timeout_s,
            max_retries=max_retries,
            retry_base_s=retry_base_s,
        )
    return _shared_client


@asynccontextmanager
async def _lifespan(_server: MCPServer) -> AsyncIterator[None]:
    _get_client()
    try:
        yield
    finally:
        global _shared_client
        if _shared_client is not None:
            await _shared_client.close()
            _shared_client = None


mcp = MCPServer(
    name="streetview-mcp",
    title="Google Street View MCP Server",
    description=(
        "Discover and extract Google Street View 360° equirectangular panoramas, "
        "pinhole perspective crops, metadata/EXIF/GPano tags, and area or route coverage."
    ),
    instructions=(
        "Use `find_panorama` to inspect Street View availability, dates, links, and historical captures "
        "from a Google Maps URL, lat/lon, or pano_id. Use `render_perspective` or `render_cardinal_views` "
        "to inspect street-level imagery visually, `download_panorama` for full 360° equirectangular "
        "files with GPano/EXIF metadata, and `scan_area` / `scan_path` / `batch_download` for mapping datasets.\n\n"
        "RATE LIMITS & TILE BUDGETS: This server queries Google's undocumented Street View endpoints "
        "(no API key). Built-in defaults cap metadata concurrency at 4, panorama downloads at 2, pacing at "
        "10 ops/sec, scan_area at 150 zoom-17 tiles, and retries at 3 with exponential backoff. "
        "Each panorama download fetches a tile grid: zoom 2=8 tiles (2048x1024), zoom 3=32 tiles (4096x2048), "
        "zoom 4=128 tiles (8192x4096), zoom 5=512 tiles (16384x8192). For batch/area scrapes: discover first "
        "with `scan_area`/`scan_path` (no download), thin with `min_spacing_m` (e.g. 20–50m), prefer zoom 2–3 "
        "(or let `render_perspective` auto-select optimal zoom), and keep `resume=True` so interrupted batches "
        "skip already-downloaded files. Avoid zoom 5 in large batches to prevent temporary IP throttling (HTTP 429)."
    ),
    lifespan=_lifespan,
)


def _pil_to_mcp_image(
    img: PILImage.Image,
    *,
    max_width: int | None = None,
    jpeg_quality: int = 85,
) -> ImageContent:
    view = img.convert("RGB")
    if max_width is not None and view.width > max_width:
        scale = max_width / view.width
        view = view.resize(
            (max_width, max(1, int(round(view.height * scale)))),
            PILImage.Resampling.LANCZOS,
        )
    buf = io.BytesIO()
    view.save(buf, format="JPEG", quality=jpeg_quality)
    return MCPImage(data=buf.getvalue(), format="jpeg").to_image_content()


@mcp.tool()
async def find_panorama(
    target: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    pano_id: str | None = None,
    radius: int = 50,
    search_third_party: bool = False,
    locale: str = "en",
) -> dict[str, Any]:
    """Find a Google Street View panorama and return its full metadata.

    Accepts a Google Maps Street View URL (including maps.app.goo.gl short links),
    a `"lat,lon"` string, a raw `pano_id`, or explicit `lat`/`lon`/`pano_id` parameters.
    Returns coordinates, camera orientation (degrees), capture date, street names,
    available zoom resolutions, adjacent neighbor links, historical dates, and permalink.
    """
    client = _get_client()
    pano, parsed = await client.find_panorama(
        target=target,
        pano_id=pano_id,
        lat=lat,
        lon=lon,
        radius=radius,
        search_third_party=search_third_party,
        locale=locale,
        enrich_metadata=True,
    )
    if pano is None:
        return {
            "found": False,
            "error": "No Google Street View panorama found for the given target/coordinates.",
        }

    meta = serialize_panorama(pano)
    result: dict[str, Any] = {"found": True, **meta}
    if parsed is not None and (
        parsed.heading is not None or parsed.pitch is not None or parsed.fov is not None
    ):
        result["url_viewport"] = {
            "heading_deg": parsed.heading,
            "pitch_deg": parsed.pitch,
            "fov_deg": parsed.fov,
        }
    return result


@mcp.tool()
async def download_panorama(
    target: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    pano_id: str | None = None,
    zoom: int = 4,
    output_path: str | None = None,
    output_dir: str | None = None,
    filename_template: str = "{pano_id}_{date}",
    quality: int = 92,
    embed_metadata: bool = True,
    write_json_sidecar: bool = True,
    return_preview: bool = False,
    radius: int = 50,
    search_third_party: bool = False,
) -> list[TextContent | ImageContent]:
    """Download and stitch a full 360° equirectangular Google Street View panorama.

    Saves a 2:1 equirectangular JPEG/PNG (zoom 0–5, automatically clamped to the panorama's
    max resolution, up to 16384x8192) with embedded GPS EXIF and Google Photo Sphere GPano XMP
    metadata, plus an optional JSON sidecar.
    """
    client = _get_client()
    pano, _ = await client.find_panorama(
        target=target,
        pano_id=pano_id,
        lat=lat,
        lon=lon,
        radius=radius,
        search_third_party=search_third_party,
        enrich_metadata=True,
    )
    if pano is None:
        return [
            TextContent(
                type="text",
                text=json.dumps({"ok": False, "error": "Panorama not found."}, indent=2),
            )
        ]

    meta = serialize_panorama(pano)
    if output_path:
        dest = Path(output_path)
    else:
        base_dir = Path(output_dir) if output_dir else DEFAULT_OUTPUT_DIR
        dest = base_dir / format_output_filename(filename_template, meta, suffix=".jpg")

    res = await client.download_equirectangular(
        pano,
        dest,
        zoom=zoom,
        quality=quality,
        embed_metadata=embed_metadata,
        write_json_sidecar=write_json_sidecar,
    )

    content: list[TextContent | ImageContent] = [
        TextContent(type="text", text=json.dumps({"ok": True, **res}, indent=2))
    ]
    if return_preview:
        with PILImage.open(res["path"]) as saved_img:
            content.append(_pil_to_mcp_image(saved_img, max_width=1024, jpeg_quality=80))
    return content


@mcp.tool()
async def render_perspective(
    target: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    pano_id: str | None = None,
    heading_deg: float | None = None,
    yaw_deg: float | None = None,
    pitch_deg: float | None = None,
    fov_deg: float | None = None,
    width: int = 1024,
    height: int = 768,
    zoom: int | None = None,
    output_path: str | None = None,
    save: bool = False,
    output_dir: str | None = None,
    quality: int = 90,
    return_image: bool = True,
    radius: int = 50,
    search_third_party: bool = False,
) -> list[TextContent | ImageContent]:
    """Render a flat perspective (pinhole) crop from a 360° Street View panorama.

    Ideal for visually inspecting signage, intersections, facades, or road conditions.
    Specify `heading_deg` (compass degrees clockwise from North, 0=N, 90=E, 180=S, 270=W)
    or `yaw_deg` (relative to the panorama's forward direction). If `target` is a Google Maps
    URL containing heading/pitch/FOV, those viewport angles are inherited automatically unless
    explicitly overridden.
    """
    client = _get_client()
    pano, parsed = await client.find_panorama(
        target=target,
        pano_id=pano_id,
        lat=lat,
        lon=lon,
        radius=radius,
        search_third_party=search_third_party,
        enrich_metadata=True,
    )
    if pano is None:
        return [
            TextContent(
                type="text",
                text=json.dumps({"ok": False, "error": "Panorama not found."}, indent=2),
            )
        ]

    # Inherit viewport angles from Google Maps URL if caller didn't override them
    eff_heading = heading_deg
    if eff_heading is None and yaw_deg is None and parsed is not None and parsed.heading is not None:
        eff_heading = parsed.heading
    eff_pitch = pitch_deg if pitch_deg is not None else (parsed.pitch if parsed and parsed.pitch is not None else 0.0)
    eff_fov = fov_deg if fov_deg is not None else (parsed.fov if parsed and parsed.fov is not None else 90.0)
    eff_fov = max(10.0, min(150.0, eff_fov))

    dest: Path | None = None
    if output_path:
        dest = Path(output_path)
    elif save:
        base_dir = Path(output_dir) if output_dir else DEFAULT_OUTPUT_DIR
        h_label = int(round((eff_heading if eff_heading is not None else (yaw_deg or 0.0)) % 360.0))
        dest = base_dir / f"{pano.id}_h{h_label:03d}_p{int(round(eff_pitch))}.jpg"

    img, info = await client.render_perspective(
        pano,
        heading_deg=eff_heading,
        yaw_deg=yaw_deg,
        pitch_deg=eff_pitch,
        fov_deg=eff_fov,
        width=width,
        height=height,
        zoom=zoom,
        output_path=dest,
        quality=quality,
        embed_metadata=True,
    )

    content: list[TextContent | ImageContent] = [
        TextContent(type="text", text=json.dumps({"ok": True, **info}, indent=2))
    ]
    if return_image:
        content.append(_pil_to_mcp_image(img, max_width=1280, jpeg_quality=85))
    return content


@mcp.tool()
async def render_cardinal_views(
    target: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    pano_id: str | None = None,
    headings: list[float] | None = None,
    pitch_deg: float = 0.0,
    fov_deg: float = 90.0,
    width: int = 800,
    height: int = 600,
    zoom: int | None = None,
    output_dir: str | None = None,
    save: bool = True,
    return_images: bool = True,
    radius: int = 50,
    search_third_party: bool = False,
) -> list[TextContent | ImageContent]:
    """Fetch a panorama once and render multiple compass-heading perspective views (default N/E/S/W).

    Defaults to `headings=[0, 90, 180, 270]` (North, East, South, West) so you can inspect
    the full 360° surroundings at a location without equirectangular distortion.
    """
    client = _get_client()
    pano, _ = await client.find_panorama(
        target=target,
        pano_id=pano_id,
        lat=lat,
        lon=lon,
        radius=radius,
        search_third_party=search_third_party,
        enrich_metadata=True,
    )
    if pano is None:
        return [
            TextContent(
                type="text",
                text=json.dumps({"ok": False, "error": "Panorama not found."}, indent=2),
            )
        ]

    heading_list = headings if headings else [0.0, 90.0, 180.0, 270.0]
    meta = serialize_panorama(pano)
    eff_zoom = choose_optimal_zoom(pano, output_width=width, fov_deg=fov_deg, requested_zoom=zoom)
    equirect, used_zoom = await client.fetch_equirectangular(pano, zoom=eff_zoom)

    base_dir = Path(output_dir) if output_dir else DEFAULT_OUTPUT_DIR / pano.id
    views_info: list[dict[str, Any]] = []
    images_out: list[ImageContent] = []

    for h in heading_list:
        h_norm = float(h) % 360.0
        view_img = equirectangular_to_perspective(
            equirect,
            absolute_heading_deg=h_norm,
            pano_heading_deg=meta["heading_deg"],
            pitch_deg=pitch_deg,
            fov_deg=fov_deg,
            width=width,
            height=height,
        )
        saved_path: str | None = None
        if save:
            target_path = base_dir / f"{pano.id}_h{int(round(h_norm)):03d}.jpg"
            out = save_image_with_metadata(
                view_img,
                target_path,
                is_equirectangular=False,
                quality=90,
                lat=meta["lat"],
                lon=meta["lon"],
                elevation=meta["elevation_m"],
                heading_deg=h_norm,
                capture_date=meta["date"],
                pano_id=meta["pano_id"],
                copyright_text=meta["copyright"],
                embed_metadata=True,
            )
            saved_path = str(out.resolve())

        views_info.append({"heading_deg": round(h_norm, 2), "path": saved_path})
        if return_images:
            images_out.append(_pil_to_mcp_image(view_img, max_width=800, jpeg_quality=82))

    summary = {
        "ok": True,
        "pano_id": meta["pano_id"],
        "lat": meta["lat"],
        "lon": meta["lon"],
        "date": meta["date"],
        "source_zoom": used_zoom,
        "views": views_info,
    }
    return [TextContent(type="text", text=json.dumps(summary, indent=2)), *images_out]


@mcp.tool()
async def scan_area(
    bbox: list[float] | None = None,
    geojson: dict[str, Any] | str | None = None,
    min_spacing_m: float = 0.0,
    max_results: int = 100,
    max_tiles: int = 150,
    min_year: int | None = None,
    max_year: int | None = None,
    enrich_metadata: bool = False,
    save_geojson_path: str | None = None,
    download_dir: str | None = None,
    download_mode: str = "equirectangular",
    zoom: int | None = None,
    headings: list[float] | None = None,
    pitch_deg: float = 0.0,
    fov_deg: float = 90.0,
    width: int = 1024,
    height: int = 768,
) -> dict[str, Any]:
    """Discover (and optionally batch-download) Street View panoramas within an area.

    Provide either `bbox` as `[min_lon, min_lat, max_lon, max_lat]` or `geojson`
    (a Polygon/MultiPolygon/Feature/FeatureCollection dict, JSON string, or file path).
    Uses Google's zoom-17 coverage tiles for complete street discovery.
    Set `save_geojson_path` to export discovered points as GeoJSON, or `download_dir`
    to immediately batch-download equirectangular 360° or perspective images.
    """
    client = _get_client()
    result = await run_scan_area(
        client,
        bbox=bbox,
        geojson=geojson,
        min_spacing_m=min_spacing_m,
        max_results=max_results,
        max_tiles=max_tiles,
        min_year=min_year,
        max_year=max_year,
        enrich_metadata=enrich_metadata,
    )

    if save_geojson_path:
        gp = Path(save_geojson_path)
        gp.parent.mkdir(parents=True, exist_ok=True)
        gp.write_text(
            json.dumps(panoramas_to_geojson(result["panoramas"]), indent=2),
            encoding="utf-8",
        )
        result["geojson_path"] = str(gp.resolve())

    if download_dir:
        dl = await batch_download_panoramas(
            client,
            result["panoramas"],
            download_dir,
            mode=download_mode,
            zoom=zoom,
            headings=headings,
            pitch_deg=pitch_deg,
            fov_deg=fov_deg,
            width=width,
            height=height,
        )
        result["download"] = {k: v for k, v in dl.items() if k != "items"}

    return result


@mcp.tool()
async def scan_path(
    waypoints: list[list[float]] | None = None,
    geojson: dict[str, Any] | str | None = None,
    spacing_m: float = 25.0,
    search_radius_m: int = 35,
    max_results: int = 100,
    min_year: int | None = None,
    max_year: int | None = None,
    search_third_party: bool = False,
    save_geojson_path: str | None = None,
    download_dir: str | None = None,
    download_mode: str = "equirectangular",
    zoom: int | None = None,
    use_path_bearing: bool = True,
    headings: list[float] | None = None,
    pitch_deg: float = 0.0,
    fov_deg: float = 90.0,
    width: int = 1024,
    height: int = 768,
) -> dict[str, Any]:
    """Discover (and optionally download) sequential Street View panoramas along a path/route.

    Provide either `waypoints` as `[[lat, lon], ...]` (note lat, lon order) or a GeoJSON
    `LineString` / `MultiLineString` (dict, JSON string, or file path).
    When `download_mode="perspective"` and `use_path_bearing=True`, each image automatically
    faces forward along the route direction.
    """
    client = _get_client()
    result = await run_scan_path(
        client,
        waypoints=waypoints,
        geojson=geojson,
        spacing_m=spacing_m,
        search_radius_m=search_radius_m,
        max_results=max_results,
        min_year=min_year,
        max_year=max_year,
        search_third_party=search_third_party,
    )

    if save_geojson_path:
        gp = Path(save_geojson_path)
        gp.parent.mkdir(parents=True, exist_ok=True)
        gp.write_text(
            json.dumps(panoramas_to_geojson(result["panoramas"]), indent=2),
            encoding="utf-8",
        )
        result["geojson_path"] = str(gp.resolve())

    if download_dir:
        dl = await batch_download_panoramas(
            client,
            result["panoramas"],
            download_dir,
            mode=download_mode,
            zoom=zoom,
            headings=headings,
            use_path_bearing=use_path_bearing and headings is None,
            pitch_deg=pitch_deg,
            fov_deg=fov_deg,
            width=width,
            height=height,
        )
        result["download"] = {k: v for k, v in dl.items() if k != "items"}

    return result


@mcp.tool()
async def batch_download(
    targets: list[str],
    output_dir: str,
    mode: str = "equirectangular",
    zoom: int | None = None,
    quality: int = 90,
    filename_template: str = "{index}_{pano_id}_{date}",
    embed_metadata: bool = True,
    write_json_sidecars: bool = True,
    resume: bool = True,
    headings: list[float] | None = None,
    pitch_deg: float = 0.0,
    fov_deg: float = 90.0,
    width: int = 1024,
    height: int = 768,
) -> dict[str, Any]:
    """Batch-download a list of Google Maps URLs, `lat,lon` pairs, or `pano_id`s.

    Saves either full 360° equirectangular panoramas (`mode="equirectangular"`) or perspective
    crops (`mode="perspective"`, optionally multiple `headings` per location) and emits a
    `manifest.geojson` index in `output_dir`.
    """
    client = _get_client()
    resolved: list[dict[str, Any]] = []
    resolve_errors: list[dict[str, str]] = []

    for raw in targets:
        try:
            pano, parsed = await client.find_panorama(target=raw, enrich_metadata=False)
            if pano is None:
                resolve_errors.append({"target": raw, "error": "Panorama not found"})
                continue
            rec = {"pano_id": pano.id}
            if parsed and parsed.heading is not None:
                rec["url_heading_deg"] = parsed.heading
            resolved.append(rec)
        except Exception as exc:
            resolve_errors.append({"target": raw, "error": str(exc)})

    dl = await batch_download_panoramas(
        client,
        resolved,
        output_dir,
        mode=mode,
        zoom=zoom,
        quality=quality,
        filename_template=filename_template,
        embed_metadata=embed_metadata,
        write_json_sidecars=write_json_sidecars,
        resume=resume,
        headings=headings,
        pitch_deg=pitch_deg,
        fov_deg=fov_deg,
        width=width,
        height=height,
    )
    if resolve_errors:
        dl["resolve_errors"] = resolve_errors
    return dl


def main() -> None:
    """Run the StreetView MCP server over stdio (or configured transport)."""
    transport = os.environ.get("STREETVIEW_MCP_TRANSPORT", "stdio")
    mcp.run(transport=transport)  # type: ignore[arg-type]


if __name__ == "__main__":
    main()
