<img src="assets/icon.svg" width="64" height="64" alt="">

# StreetView-mcp

MCP server and CLI for discovering and extracting Google Street View 360° equirectangular panoramas, flat perspective views, metadata/EXIF/GPano tags, and area or route coverage — recreating core [SVD360](https://svd360.com/) capabilities for mapping and AI workflows.

> **Full Reference, Rate Limits & Limitations:** See [docs/DOCUMENTATION.md](docs/DOCUMENTATION.md) before pointing another project or AI agent at this server.

## Features

- **Panorama Lookup (`find_panorama`)**: Accepts Google Maps Street View URLs (including `maps.app.goo.gl` short links), `lat,lon`, or raw `pano_id`. Returns coordinates, heading/pitch/roll (degrees), capture date, street names, address, available zoom resolutions, neighbor links, and historical captures.
- **360° Equirectangular Download (`download_panorama`)**: Stitches raw Street View tiles (zoom `0–5`, up to `16384×8192`) into 2:1 equirectangular JPEG/PNG files with embedded GPS EXIF, Google Photo Sphere `GPano` XMP tags, and JSON sidecars.
- **Perspective Crops (`render_perspective`, `render_cardinal_views`)**: Fast vectorized gnomonic projection from equirectangular 360° panoramas to flat pinhole views (`heading_deg`, `pitch_deg`, `fov_deg`) — returned directly as MCP images for vision models and/or saved to disk.
- **Area & Path Scanning (`scan_area`, `scan_path`, `batch_download`)**:
  - **Area**: Queries Google's zoom-17 coverage tiles across a `[min_lon, min_lat, max_lon, max_lat]` bounding box or GeoJSON Polygon/FeatureCollection, with spacing thinning, year filtering, GeoJSON export, and optional batch download.
  - **Path**: Samples waypoints or a GeoJSON `LineString` at a configurable spacing in meters, computes forward path bearings, and can batch-download either 360° panos or forward-facing road perspective frames with `manifest.geojson`.

## Setup

```bash
uv sync --python 3.12
```

> **Note:** `streetlevel` transitively depends on `pyequilib`/`torch`, so the initial `uv sync` may download PyTorch (~2 GB with CUDA wheels on Linux). On CPU-only hosts, you can install CPU wheels via `uv sync --python 3.12 --extra-index-url https://download.pytorch.org/whl/cpu`.

## Running the MCP Server

```bash
uv run streetview-mcp
```

## Rate Limits & Configuration Summary

Built-in client safeguards protect against accidental bursts (see [docs/DOCUMENTATION.md](docs/DOCUMENTATION.md#2-rate-limits-guardrails--tile-amplification) for full details and tile amplification math):

| Env Var | Default | Description |
|---|---:|---|
| `STREETVIEW_MAX_CONCURRENCY` | `4` | Max concurrent metadata / coverage tile requests |
| `STREETVIEW_MAX_PANO_DOWNLOAD_CONCURRENCY` | `2` | Max concurrent multi-tile panorama downloads |
| `STREETVIEW_MAX_RPS` | `10.0` | Max top-level operations per second |
| `STREETVIEW_REQUEST_DELAY_S` | `0.05` | Post-request cooldown inside semaphore (seconds) |
| `STREETVIEW_TIMEOUT_S` | `30.0` | HTTP request timeout (seconds) |
| `STREETVIEW_MAX_RETRIES` | `3` | Retries with exponential backoff + jitter on transient/429 errors |
| `STREETVIEW_RETRY_BASE_S` | `1.0` | Backoff base in seconds (`1s -> 2s -> 4s + jitter`) |
| `STREETVIEW_OUTPUT_DIR` | `./streetview_output` | Default output directory |
| `STREETVIEW_MCP_TRANSPORT` | `stdio` | `stdio`, `sse`, or `streamable-http` |

**Tile amplification reminder:** Zoom 2 = 8 tiles, Zoom 3 = 32 tiles, Zoom 4 = 128 tiles, Zoom 5 = 512 tiles per panorama. Prefer **zoom 3** (or auto-zoom via `render_perspective`) for batch mapping runs, discover first before downloading, and keep `resume=True`.

## CLI Usage

```bash
# Inspect metadata from a coordinate or Google Maps URL (e.g. Lincoln Cathedral)
uv run streetview-cli find "53.2344,-0.5362"

# Download a 360° equirectangular panorama with GPano XMP + GPS EXIF
uv run streetview-cli download "53.2344,-0.5362" --zoom 4 -o cathedral_360.jpg

# Render a flat perspective crop looking East (90°)
uv run streetview-cli perspective "53.2344,-0.5362" --heading 90 --pitch 10 --fov 90 -o facade.jpg

# Discover panoramas in a bounding box and export GeoJSON
uv run streetview-cli scan-area --bbox="-0.5380,53.2335,-0.5345,53.2355" --spacing 20 --save-geojson panos.geojson

# Discover and download forward-facing views along a path
uv run streetview-cli scan-path --waypoints="53.2338,-0.5372;53.2350,-0.5355" --spacing 30 --download-dir ./route --mode perspective
```

## Disclaimer

This project wraps [`streetlevel`](https://github.com/sk-zk/streetlevel) to query undocumented Google Street View endpoints and is not affiliated with or endorsed by Google. Users are responsible for complying with applicable Terms of Service and rate limits.
