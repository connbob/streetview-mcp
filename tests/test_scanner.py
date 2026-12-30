"""Unit tests for area/path geometry, tile enumeration, thinning, and MCP server tools."""

import pytest

from streetview_mcp.scanner import (
    enumerate_coverage_tiles,
    haversine_m,
    initial_bearing_deg,
    panoramas_to_geojson,
    parse_area_geometry,
    sample_polyline,
    spatial_thin,
)
from streetview_mcp.server import mcp


def test_bbox_and_tile_enumeration():
    geom = parse_area_geometry(bbox=[-73.9865, 40.7575, -73.9845, 40.7588])
    tiles = enumerate_coverage_tiles(geom, zoom=17, max_tiles=50)
    assert 1 <= len(tiles) <= 12


def test_geojson_polygon_and_max_tiles_guard():
    # Huge polygon should trip max_tiles guard
    huge_poly = {
        "type": "Polygon",
        "coordinates": [[[-74.2, 40.6], [-73.7, 40.6], [-73.7, 40.9], [-74.2, 40.9], [-74.2, 40.6]]],
    }
    geom = parse_area_geometry(geojson=huge_poly)
    with pytest.raises(ValueError, match="max_tiles"):
        enumerate_coverage_tiles(geom, zoom=17, max_tiles=10)


def test_sample_polyline_and_bearing():
    # Roughly due North ~111 m
    samples = sample_polyline([(40.0, -74.0), (40.001, -74.0)], spacing_m=25.0)
    assert len(samples) >= 5
    assert samples[0]["distance_m"] == 0.0
    assert samples[0]["bearing_deg"] == pytest.approx(0.0, abs=0.5)
    assert haversine_m(40.0, -74.0, 40.001, -74.0) == pytest.approx(111.2, abs=1.0)
    assert initial_bearing_deg(40.0, -74.0, 40.0, -73.999) == pytest.approx(90.0, abs=0.5)


def test_spatial_thin_and_geojson():
    panos = [
        {"pano_id": "a", "lat": 40.75800, "lon": -73.98550},
        {"pano_id": "b", "lat": 40.75805, "lon": -73.98550},  # ~5.5 m away
        {"pano_id": "c", "lat": 40.75850, "lon": -73.98550},  # ~55 m away
    ]
    thinned = spatial_thin(panos, min_spacing_m=20.0)
    assert [p["pano_id"] for p in thinned] == ["a", "c"]

    fc = panoramas_to_geojson(thinned)
    assert fc["type"] == "FeatureCollection"
    assert len(fc["features"]) == 2
    assert fc["features"][0]["geometry"]["coordinates"] == [-73.98550, 40.75800]


@pytest.mark.asyncio
async def test_mcp_server_registers_all_tools():
    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    expected = {
        "find_panorama",
        "download_panorama",
        "render_perspective",
        "render_cardinal_views",
        "scan_area",
        "scan_path",
        "batch_download",
    }
    assert expected.issubset(names)
