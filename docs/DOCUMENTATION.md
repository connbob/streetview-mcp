# StreetView-MCP — Complete Documentation, Rate Limits & Limitations

This document is written for both **human developers** and **external AI agents / downstream mapping projects** integrating with `streetview-mcp`. It covers all MCP tools, CLI commands, rate limits, tile amplification budgets, retry/resume behavior, known upstream limitations, and best practices for 3D / AI city modeling.

---

## 1. Architecture Overview

`streetview-mcp` wraps [`sk-zk/streetlevel`](https://github.com/sk-zk/streetlevel) inside an MCP server (`mcp` 2.x `MCPServer`) and a standalone CLI (`streetview-cli`). It reproduces core [SVD360](https://svd360.com/) functionality without requiring a Google Maps API key by talking directly to Google's internal Street View endpoints:

| Operation | Upstream Google Endpoint | Request Pattern |
|---|---|---|
| Panorama lookup (`lat,lon` / `pano_id`) | `maps.googleapis.com/$rpc/.../SingleImageSearch` | 1 POST per lookup (2 if enriching radius search with full `image_sizes`) |
| Area coverage discovery | `www.google.com/maps/photometa/ac/v1` (zoom-17 Slippy Map tiles) | 1 GET per zoom-17 tile (~150–300 m square depending on latitude) |
| 360° tile download | `streetviewpixels-pa.googleapis.com` (512×512 JPEG tiles) | **1 to 512 GETs per panorama**, depending on `zoom` |
| Short URL expansion (`maps.app.goo.gl`) | HTTP redirect lookup | 1 GET per short URL |

All image stitching, equirectangular-to-perspective (gnomonic) projection, GPS EXIF tagging (`piexif`), and Photo Sphere `GPano` XMP injection happen **locally in Python** (`Pillow` + `NumPy`) with zero external binaries (`exiftool` / `ffmpeg` not required).

---

## 2. Rate Limits, Guardrails & Tile Amplification

Because Google does not publish official quotas for its undocumented Street View endpoints, rate limiting is split into **(A) built-in server safeguards** you control and **(B) upstream Google throttling** you must respect.

### A. Built-in Server Guardrails (Configurable via Environment Variables)

| Environment Variable | Default | Scope | Purpose |
|---|---|---|---|
| `STREETVIEW_MAX_CONCURRENCY` | `4` | Metadata & coverage tile calls | Max concurrent metadata/coverage requests (`asyncio.Semaphore`) |
| `STREETVIEW_MAX_PANO_DOWNLOAD_CONCURRENCY` | `2` | Multi-tile panorama downloads | Separate stricter semaphore for `get_panorama_async` because each call fans out into up to 512 tile GETs |
| `STREETVIEW_MAX_RPS` | `10.0` | All top-level operations | Token-spacing floor (`1 / max_rps` seconds between starting consecutive operations) |
| `STREETVIEW_REQUEST_DELAY_S` | `0.05` | Post-request cooldown | Small cooldown held inside the semaphore after each operation completes |
| `STREETVIEW_TIMEOUT_S` | `30.0` | HTTP session timeout | Total timeout per HTTP request (`aiohttp.ClientTimeout`) |
| `STREETVIEW_MAX_RETRIES` | `3` | Transient errors / 429s | Automatic retry count on `aiohttp.ClientError`, `TimeoutError`, and non-JSON (`JSONDecodeError`) throttle responses |
| `STREETVIEW_RETRY_BASE_S` | `1.0` | Exponential backoff | Retry wait: `retry_base_s * 2^attempt + jitter(0..0.35s)` → ~1s, ~2s, ~4s |
| `STREETVIEW_OUTPUT_DIR` | `./streetview_output` | File storage | Default directory when `output_path`/`output_dir` is omitted |
| `STREETVIEW_MCP_TRANSPORT` | `stdio` | MCP transport | `stdio`, `sse`, or `streamable-http` |

### B. Hard Per-Call Safety Limits

| Tool / Function | Parameter | Default / Hard Limit | Behavior When Exceeded |
|---|---|---|---|
| `scan_area` | `max_tiles` | `150` zoom-17 tiles (~3–4 km² at UK/US latitudes) | Raises `ValueError` before sending any requests; narrow area or explicitly increase `max_tiles` |
| `scan_area` / `scan_path` | `max_results` | `100` panoramas | Truncates returned list to `max_results` |
| `scan_path` | `max_samples` (internal) | `max(max_results * 2, 200)` sample points | Stops sampling along polyline |
| `render_perspective` | `width`, `height` | `16..8192` px | Raises `ValueError` |
| `render_perspective` | `fov_deg` | `10..150` degrees | Clamped/validated |
| `render_perspective` | `pitch_deg` | `-89.5..89.5` degrees | Raises `ValueError` |
| Inline MCP images | Auto-resize cap | Max `1280px` wide (`render_perspective`), `1024px` (`download_panorama` preview), `800px` (`render_cardinal_views`) | Full resolution is always saved to disk; only the base64 inline preview returned over MCP is capped |

### C. Tile Amplification Math (CRITICAL for Batch / Mapping Projects)

Each `download_panorama`, `render_perspective`, or `render_cardinal_views` call fetches a grid of `512×512` tiles from `streetviewpixels-pa.googleapis.com`. **Tile count scales quadratically with zoom:**

| Zoom | Equirectangular Size | Tile Grid (W×H) | HTTP Tile Requests / Pano | Typical JPEG Size | Recommended Use |
|---:|---|---:|---:|---:|---|
| `0` | `512 × 256` | 1 × 1 | **1** | ~15 KB | Tiny thumbnails only |
| `1` | `1024 × 512` | 2 × 1 | **2** | ~45 KB | Fast coarse checks |
| `2` | `2048 × 1024` | 4 × 2 | **8** | ~180 KB | Quick AI previews, large-area fast sweeps |
| `3` | `4096 × 2048` | 8 × 4 | **32** | ~650 KB | **Best default for batch/mapping & 1024px perspective crops** |
| `4` | `8192 × 4096` | 16 × 8 | **128** | ~2.5–5 MB | **Best for single-building / hero 3D modeling reference** |
| `5` | `16384 × 8192` | 32 × 16 | **512** | ~10–20 MB | Ultra-high-detail hero shots only (avoid in large batches) |

> **Rule of thumb:**
> - **100 panoramas at zoom 3** = ~3,200 tile GETs (~1–2 minutes, low risk).
> - **100 panoramas at zoom 5** = ~51,200 tile GETs (high risk of temporary IP throttling / HTTP 429).
> - **`render_perspective`** and **`render_cardinal_views`** automatically select the **minimum zoom** whose angular pixel density matches the requested `width` and `fov_deg` when `zoom=None` (e.g., `1024px` at `90° FOV` → needs `4096px` equirectangular → automatically selects **zoom 3** instead of wasting 512 tiles on zoom 5).
> - **`render_cardinal_views`** and multi-heading **`batch_download(mode="perspective", headings=[...])`** fetch the equirectangular panorama **once per location** and project all headings in memory.

### D. Upstream Google Throttling Behavior & Safe Batch Guidelines

Google does not publish fixed limits, and thresholds vary by IP reputation (residential vs datacenter/cloud IPs):
- **Datacenter / VPS IPs** are throttled much faster than residential IPs (often after a few hundred rapid requests).
- **Signs of throttling:** HTTP `429 Too Many Requests`, sudden `JSONDecodeError` (HTML "sorry/unusual traffic" page returned instead of JSON), blank/failed tile fetches, or `errors_count > 0` in batch responses.
- **What to do if throttled:**
  1. Do **not** retry in a tight loop or try to bypass CAPTCHAs.
  2. Stop or pause for 15–60 minutes.
  3. Lower `STREETVIEW_MAX_CONCURRENCY=2`, `STREETVIEW_MAX_PANO_DOWNLOAD_CONCURRENCY=1`, `STREETVIEW_MAX_RPS=3.0`, and `STREETVIEW_REQUEST_DELAY_S=0.25`.
  4. Re-run with `resume=True` (default) — existing files on disk are skipped automatically.
- **Recommended 2-phase workflow for mapping projects:**
  1. **Phase 1 — Discovery only (cheap):** Call `scan_area` or `scan_path` *without* `download_dir`, with `save_geojson_path="coverage.geojson"` and `min_spacing_m=25` (or `50`). Inspect count and geometry first.
  2. **Phase 2 — Targeted download:** Only download panos you actually need, starting with `zoom=3` (or `mode="perspective"` with `zoom=None`), in chunks of 25–100 panos with `resume=True`.

---

## 3. Known Limitations & Caveats

1. **Terms of Service / Undocumented Endpoints:** Like SVD360, `streetview-mcp` queries Google's undocumented internal endpoints (`streetlevel`). It is not affiliated with or licensed by Google; downstream projects must evaluate compliance with Google Maps/Street View Terms of Service for their intended use (especially commercial redistribution or training datasets).
2. **Endpoint Stability:** Because endpoints are undocumented, upstream changes by Google can occasionally break parsing until `streetlevel` is updated (`uv lock --upgrade-package streetlevel && uv sync`).
3. **Non-Static Panorama IDs:** Google periodically rotates or retires `pano_id` values. Always persist `(lat, lon, date)` alongside `pano_id` (included automatically in our JSON sidecars and `manifest.geojson`) so locations can be re-resolved by coordinates later.
4. **Coverage Tile Metadata Gap:** `scan_area` uses zoom-17 coverage tiles, which return `pano_id`, `lat`, `lon`, and `heading_deg`, **not** capture dates, addresses, or `image_sizes`. Setting `enrich_metadata=True`, `min_year`, or `max_year` triggers 1 extra metadata call per candidate panorama (up to `max_results * 3`).
5. **Variable Resolution by Camera Generation:** Older captures (Gen 1–3, ~2007–2016) max out at zoom 3 or 4 (`3328×1664` or `6656×3328`), while modern Gen 4 cars reach zoom 5 (`16384×8192`). Requested `zoom` is automatically clamped to `max_zoom` (never crashes).
6. **Camera Pitch/Roll & Verticals:** Panoramas are captured from a moving car on sloped streets; slight pitch/roll (`±1–3°`) is recorded in metadata (`pitch_deg`, `roll_deg`). Currently `projection.py` applies requested camera pitch/yaw directly without automatic roll de-tilting.
7. **Privacy Blurs & Occlusions:** Faces, license plates, and occasionally entire houses are blurred by Google. Parked cars, trees, sun glare, and seasonal foliage vary across captures — check `historical` in `find_panorama` to grab an earlier/winter capture with clearer building facades!
8. **Third-Party / Indoor Photospheres:** Excluded by default (`search_third_party=False`) because user-uploaded photospheres have inconsistent calibration, headings, and resolution. Enable `search_third_party=True` only when needed.
9. **Depth Maps Not Exposed as a Tool in v1:** While `streetlevel` supports `download_depth=True`, v1 focuses on metadata, 360° equirectangular images, perspective crops, and area/path coverage. Depth map export can be added later if needed.
10. **No Built-in Geocoder:** Tools accept `lat`/`lon`, Google Maps URLs, or `pano_id`, not raw street addresses. Geocode street addresses first (e.g., via OpenStreetMap Nominatim / Overpass) and verify house numbers using the `address` field returned by `find_panorama`.

---

## 4. Complete MCP Tool Reference

### `find_panorama`
Look up a panorama and return full metadata without downloading image tiles.
- **Inputs:**
  - `target: str | None` — Google Maps URL (full or `maps.app.goo.gl`), `"lat,lon"`, or `pano_id`
  - `lat: float | None`, `lon: float | None`, `pano_id: str | None` — Explicit alternatives to `target`
  - `radius: int = 50` — Search radius in meters (for coordinate lookups)
  - `search_third_party: bool = False` — Include user-uploaded photospheres
  - `locale: str = "en"` — Language for street names/addresses
- **Returns:** JSON object with `found`, `pano_id`, `lat`, `lon`, `elevation_m`, `heading_deg`, `pitch_deg`, `roll_deg`, `date`, `year`, `month`, `day`, `country_code`, `street_names`, `address`, `copyright`, `source`, `is_third_party`, `max_zoom`, `image_sizes`, `links` (`[{pano_id, lat, lon, direction_deg}]`), `historical` (`[{pano_id, date, year, month, day}]`), `permalink`, and optional `url_viewport`.

### `download_panorama`
Download and stitch a full 2:1 360° equirectangular panorama.
- **Inputs:**
  - `target` / `lat` / `lon` / `pano_id`, `radius = 50`, `search_third_party = False`
  - `zoom: int = 4` — Tile zoom `0..5` (auto-clamped to `max_zoom`)
  - `output_path: str | None` — Exact destination `.jpg` or `.png`
  - `output_dir: str | None` — Directory used with `filename_template` if `output_path` omitted
  - `filename_template: str = "{pano_id}_{date}"` — Supported tokens: `{index}`, `{pano_id}`, `{lat}`, `{lon}`, `{year}`, `{month}`, `{date}`, `{heading}`
  - `quality: int = 92` — JPEG quality
  - `embed_metadata: bool = True` — Embeds GPS EXIF (`GPSLatitude`, `GPSLongitude`, `GPSAltitude`, `GPSImgDirection`, `DateTimeOriginal`) + Google Photo Sphere `GPano` XMP tags (JPEG only)
  - `write_json_sidecar: bool = True` — Saves `<stem>.json` alongside image
  - `return_preview: bool = False` — If `True`, also returns a `<=1024px` inline MCP JPEG preview
- **Returns:** JSON metadata + file paths (`path`, `json_path`, `width`, `height`, `zoom_used`, `metadata`) plus optional inline preview image.

### `render_perspective`
Extract a flat pinhole perspective crop from a 360° panorama.
- **Inputs:**
  - `target` / `lat` / `lon` / `pano_id`, `radius = 50`, `search_third_party = False`
  - `heading_deg: float | None` — Absolute compass bearing clockwise from True North (`0=N, 90=E, 180=S, 270=W`). Inherits URL heading if `target` is a Google Maps URL.
  - `yaw_deg: float | None` — Relative angle clockwise from panorama center (used if `heading_deg` is omitted)
  - `pitch_deg: float | None` — Vertical tilt (`-89.5..89.5`; positive = look up; default `0.0` or inherited from URL)
  - `fov_deg: float | None` — Horizontal field of view (`10..150`; default `90.0` or inherited from URL)
  - `width: int = 1024`, `height: int = 768`
  - `zoom: int | None = None` — Auto-selects minimum equirectangular zoom matching `width * (360 / fov_deg)` when `None`
  - `output_path: str | None`, `save: bool = False`, `output_dir: str | None`, `quality: int = 90`
  - `return_image: bool = True` — Returns inline MCP JPEG (`<=1280px` wide) for vision agents
- **Returns:** JSON view metadata + optional inline MCP `ImageContent`.

### `render_cardinal_views`
Fetch a panorama **once** and render multiple compass headings (defaults to `[0, 90, 180, 270]`).
- **Inputs:** `target` / `lat` / `lon` / `pano_id`, `headings: list[float] | None`, `pitch_deg = 0.0`, `fov_deg = 90.0`, `width = 800`, `height = 600`, `zoom = None`, `output_dir = None`, `save = True`, `return_images = True`.
- **Returns:** JSON summary + inline MCP images (capped at `800px` wide each).

### `scan_area`
Discover (and optionally download) all Street View panoramas in an area via zoom-17 coverage tiles.
- **Inputs:**
  - `bbox: list[float] | None` — **`[min_lon, min_lat, max_lon, max_lat]`** (GeoJSON lon/lat order!)
  - `geojson: dict | str | None` — Polygon, MultiPolygon, Feature, or FeatureCollection (dict, JSON string, or `.geojson` file path)
  - `min_spacing_m: float = 0.0` — Greedy haversine thinning distance in meters
  - `max_results: int = 100`, `max_tiles: int = 150`
  - `min_year: int | None`, `max_year: int | None`, `enrich_metadata: bool = False`
  - `save_geojson_path: str | None` — Writes a GeoJSON `FeatureCollection` of discovered panos
  - `download_dir: str | None` — Triggers batch download (`download_mode`: `"equirectangular"` or `"perspective"`, `zoom`, `headings`, `pitch_deg`, `fov_deg`, `width`, `height`)
- **Returns:** `{tiles_queried, tile_errors, total_discovered_in_area, count, bounds, panoramas, [geojson_path], [download]}`.

### `scan_path`
Discover (and optionally download) sequential panoramas along a route.
- **Inputs:**
  - `waypoints: list[list[float]] | None` — **`[[lat, lon], ...]`** (note: `lat, lon` order!)
  - `geojson: dict | str | None` — `LineString` or `MultiLineString` (standard GeoJSON `[lon, lat]` order)
  - `spacing_m: float = 25.0`, `search_radius_m: int = 35`, `max_results: int = 100`
  - `min_year`, `max_year`, `search_third_party = False`
  - `save_geojson_path`, `download_dir`, `download_mode = "equirectangular"`, `zoom`, `use_path_bearing = True` (aims perspective crops forward along the road), `headings`, `pitch_deg`, `fov_deg`, `width`, `height`
- **Returns:** `{samples_queried, spacing_m, count, panoramas}` (each record includes `path_distance_m` and `path_bearing_deg`).

### `batch_download`
Batch-download an explicit list of targets (`pano_id`s, `lat,lon` pairs, or Google Maps URLs).
- **Inputs:** `targets: list[str]`, `output_dir: str`, `mode = "equirectangular" | "perspective"`, `zoom = None`, `quality = 90`, `filename_template = "{index}_{pano_id}_{date}"`, `embed_metadata = True`, `write_json_sidecars = True`, `resume = True`, `headings`, `pitch_deg`, `fov_deg`, `width`, `height`.
- **Outputs:** Images + sidecars + **`manifest.geojson`** in `output_dir`.

---

## 5. Connecting From Another Project / AI Agent

### MCP Client Configuration (stdio)

```json
{
  "mcpServers": {
    "streetview": {
      "command": "/path/to/streetview-mcp/.venv/bin/streetview-mcp",
      "args": [],
      "env": {
        "STREETVIEW_OUTPUT_DIR": "/path/to/your/project/streetview_data",
        "STREETVIEW_MAX_CONCURRENCY": "4",
        "STREETVIEW_MAX_PANO_DOWNLOAD_CONCURRENCY": "2",
        "STREETVIEW_MAX_RPS": "8.0",
        "STREETVIEW_REQUEST_DELAY_S": "0.1"
      }
    }
  }
}
```

### AI / 3D City Modeling Best Practices

- **Don't rely solely on equirectangular images for architectural modeling:** Vision models and 3D reconstruction tools struggle with equirectangular vertical curvature. Pair an equirectangular `zoom=4` panorama (for lighting/context) with **street-perpendicular perspective crops** (`heading = road_bearing ± 90°`, `pitch = +4° to +8°`, `fov = 85°–95°`) for flat, true-proportion facades.
- **Avoid car/foliage occlusion with `historical`:** Inspect `find_panorama(...).historical` to find winter/leaf-off or clearer-traffic captures of the same building, then fetch that `pano_id` directly.
- **Coordinate conventions:**
  - `bbox` and GeoJSON use **`[lon, lat]`** (`[min_lon, min_lat, max_lon, max_lat]`).
  - `lat`/`lon` parameters, `"lat,lon"` target strings, and `scan_path(waypoints=[[lat, lon], ...])` use **`(lat, lon)`**.
  - All angles returned by this server (`heading_deg`, `pitch_deg`, `roll_deg`, `direction_deg`, `path_bearing_deg`) are in **degrees** (converted from `streetlevel`'s internal radians).
