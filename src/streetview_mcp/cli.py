"""Command-line interface for StreetView MCP utilities."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from streetview_mcp.client import StreetViewClient, format_output_filename, serialize_panorama
from streetview_mcp.scanner import (
    batch_download_panoramas,
    panoramas_to_geojson,
    scan_area,
    scan_path,
)


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2))


async def _run_find(args: argparse.Namespace) -> int:
    async with StreetViewClient() as client:
        pano, _ = await client.find_panorama(
            target=args.target,
            radius=args.radius,
            search_third_party=args.third_party,
        )
        if pano is None:
            print("Panorama not found.", file=sys.stderr)
            return 1
        _print_json(serialize_panorama(pano))
        return 0


async def _run_download(args: argparse.Namespace) -> int:
    async with StreetViewClient() as client:
        pano, _ = await client.find_panorama(
            target=args.target,
            radius=args.radius,
            search_third_party=args.third_party,
        )
        if pano is None:
            print("Panorama not found.", file=sys.stderr)
            return 1
        meta = serialize_panorama(pano)
        out = Path(args.output) if args.output else Path(format_output_filename("{pano_id}_{date}", meta))
        res = await client.download_equirectangular(
            pano,
            out,
            zoom=args.zoom,
            quality=args.quality,
            embed_metadata=not args.no_metadata,
            write_json_sidecar=not args.no_json,
        )
        _print_json(res)
        return 0


async def _run_perspective(args: argparse.Namespace) -> int:
    async with StreetViewClient() as client:
        pano, parsed = await client.find_panorama(
            target=args.target,
            radius=args.radius,
            search_third_party=args.third_party,
        )
        if pano is None:
            print("Panorama not found.", file=sys.stderr)
            return 1
        heading = args.heading if args.heading is not None else (parsed.heading if parsed else None)
        pitch = args.pitch if args.pitch is not None else (parsed.pitch if parsed and parsed.pitch is not None else 0.0)
        fov = args.fov if args.fov is not None else (parsed.fov if parsed and parsed.fov is not None else 90.0)
        out = Path(args.output) if args.output else Path(f"{pano.id}_perspective.jpg")
        _, info = await client.render_perspective(
            pano,
            heading_deg=heading,
            pitch_deg=pitch,
            fov_deg=fov,
            width=args.width,
            height=args.height,
            zoom=args.zoom,
            output_path=out,
            quality=args.quality,
        )
        _print_json(info)
        return 0


async def _run_scan_area(args: argparse.Namespace) -> int:
    bbox = [float(x) for x in args.bbox.split(",")] if args.bbox else None
    async with StreetViewClient(max_concurrency=args.concurrency) as client:
        res = await scan_area(
            client,
            bbox=bbox,
            geojson=args.geojson,
            min_spacing_m=args.spacing,
            max_results=args.max_results,
            max_tiles=args.max_tiles,
            min_year=args.min_year,
            max_year=args.max_year,
            enrich_metadata=args.enrich,
        )
        if args.save_geojson:
            Path(args.save_geojson).write_text(
                json.dumps(panoramas_to_geojson(res["panoramas"]), indent=2), encoding="utf-8"
            )
            res["geojson_path"] = str(Path(args.save_geojson).resolve())
        if args.download_dir:
            headings = [float(h) for h in args.headings.split(",")] if args.headings else None
            dl = await batch_download_panoramas(
                client,
                res["panoramas"],
                args.download_dir,
                mode=args.mode,
                zoom=args.zoom,
                headings=headings,
            )
            res["download"] = {k: v for k, v in dl.items() if k != "items"}
        _print_json(res)
        return 0


async def _run_scan_path(args: argparse.Namespace) -> int:
    waypoints = None
    if args.waypoints:
        waypoints = [
            [float(c) for c in pair.split(",")]
            for pair in args.waypoints.split(";")
            if pair.strip()
        ]
    async with StreetViewClient(max_concurrency=args.concurrency) as client:
        res = await scan_path(
            client,
            waypoints=waypoints,
            geojson=args.geojson,
            spacing_m=args.spacing,
            search_radius_m=args.radius,
            max_results=args.max_results,
            min_year=args.min_year,
            max_year=args.max_year,
        )
        if args.save_geojson:
            Path(args.save_geojson).write_text(
                json.dumps(panoramas_to_geojson(res["panoramas"]), indent=2), encoding="utf-8"
            )
            res["geojson_path"] = str(Path(args.save_geojson).resolve())
        if args.download_dir:
            headings = [float(h) for h in args.headings.split(",")] if args.headings else None
            dl = await batch_download_panoramas(
                client,
                res["panoramas"],
                args.download_dir,
                mode=args.mode,
                zoom=args.zoom,
                headings=headings,
                use_path_bearing=headings is None,
            )
            res["download"] = {k: v for k, v in dl.items() if k != "items"}
        _print_json(res)
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="streetview-cli",
        description="Google Street View 360° panorama, perspective crop, and coverage CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_find = sub.add_parser("find", help="Look up panorama metadata from URL, lat,lon, or pano_id")
    p_find.add_argument("target", help="Google Maps URL, 'lat,lon', or pano_id")
    p_find.add_argument("--radius", type=int, default=50)
    p_find.add_argument("--third-party", action="store_true")
    p_find.set_defaults(func=_run_find)

    p_dl = sub.add_parser("download", help="Download a 360° equirectangular panorama")
    p_dl.add_argument("target", help="Google Maps URL, 'lat,lon', or pano_id")
    p_dl.add_argument("-o", "--output", help="Output image path (.jpg or .png)")
    p_dl.add_argument("-z", "--zoom", type=int, default=4, help="Zoom level 0..5 (default 4)")
    p_dl.add_argument("--quality", type=int, default=92)
    p_dl.add_argument("--radius", type=int, default=50)
    p_dl.add_argument("--third-party", action="store_true")
    p_dl.add_argument("--no-metadata", action="store_true", help="Skip EXIF/GPano embedding")
    p_dl.add_argument("--no-json", action="store_true", help="Skip JSON sidecar")
    p_dl.set_defaults(func=_run_download)

    p_persp = sub.add_parser("perspective", help="Render a flat perspective crop from a panorama")
    p_persp.add_argument("target", help="Google Maps URL, 'lat,lon', or pano_id")
    p_persp.add_argument("-o", "--output", help="Output image path")
    p_persp.add_argument("--heading", type=float, help="Compass heading (degrees clockwise from N)")
    p_persp.add_argument("--pitch", type=float, help="Pitch in degrees (-89..89)")
    p_persp.add_argument("--fov", type=float, help="Horizontal FOV in degrees (10..150)")
    p_persp.add_argument("--width", type=int, default=1024)
    p_persp.add_argument("--height", type=int, default=768)
    p_persp.add_argument("-z", "--zoom", type=int, help="Override source tile zoom")
    p_persp.add_argument("--quality", type=int, default=90)
    p_persp.add_argument("--radius", type=int, default=50)
    p_persp.add_argument("--third-party", action="store_true")
    p_persp.set_defaults(func=_run_perspective)

    p_area = sub.add_parser("scan-area", help="Discover/download panoramas in a bbox or GeoJSON polygon")
    p_area.add_argument("--bbox", help="min_lon,min_lat,max_lon,max_lat")
    p_area.add_argument("--geojson", help="Path to GeoJSON file or inline GeoJSON string")
    p_area.add_argument("--spacing", type=float, default=0.0, help="Min spacing in meters")
    p_area.add_argument("--max-results", type=int, default=100)
    p_area.add_argument("--max-tiles", type=int, default=150)
    p_area.add_argument("--min-year", type=int)
    p_area.add_argument("--max-year", type=int)
    p_area.add_argument("--enrich", action="store_true")
    p_area.add_argument("--save-geojson", help="Write discovered panoramas to GeoJSON file")
    p_area.add_argument("--download-dir", help="Batch-download discovered panoramas to directory")
    p_area.add_argument("--mode", choices=["equirectangular", "perspective"], default="equirectangular")
    p_area.add_argument("-z", "--zoom", type=int)
    p_area.add_argument("--headings", help="Comma-separated headings for perspective mode (e.g. 0,90,180,270)")
    p_area.add_argument("--concurrency", type=int, default=4)
    p_area.set_defaults(func=_run_scan_area)

    p_path = sub.add_parser("scan-path", help="Discover/download panoramas along waypoints or GeoJSON LineString")
    p_path.add_argument("--waypoints", help="Semicolon-separated lat,lon pairs (e.g. '40.75,-73.98;40.76,-73.98')")
    p_path.add_argument("--geojson", help="Path to GeoJSON LineString file or inline JSON")
    p_path.add_argument("--spacing", type=float, default=25.0, help="Sample spacing in meters")
    p_path.add_argument("--radius", type=int, default=35)
    p_path.add_argument("--max-results", type=int, default=100)
    p_path.add_argument("--min-year", type=int)
    p_path.add_argument("--max-year", type=int)
    p_path.add_argument("--save-geojson", help="Write discovered panoramas to GeoJSON file")
    p_path.add_argument("--download-dir", help="Batch-download discovered panoramas to directory")
    p_path.add_argument("--mode", choices=["equirectangular", "perspective"], default="equirectangular")
    p_path.add_argument("-z", "--zoom", type=int)
    p_path.add_argument("--headings", help="Comma-separated headings (defaults to forward path bearing)")
    p_path.add_argument("--concurrency", type=int, default=4)
    p_path.set_defaults(func=_run_scan_path)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    code = asyncio.run(args.func(args))
    raise SystemExit(code)


if __name__ == "__main__":
    main()
