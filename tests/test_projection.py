"""Unit tests for equirectangular-to-perspective projection math."""

import numpy as np
from PIL import Image

from streetview_mcp.projection import equirectangular_to_perspective


def _make_directional_equirect(w: int = 360, h: int = 180) -> Image.Image:
    """Create a synthetic equirectangular image with distinct colors in 6 directions.

    - Center (u=180, v=90, yaw=0, pitch=0): Red
    - Right  (u=270, v=90, yaw=+90, pitch=0): Green
    - Left   (u=90,  v=90, yaw=-90, pitch=0): Blue
    - Back   (u=0/359, v=90, yaw=180, pitch=0): Yellow
    - Zenith (top band, pitch=+90): Cyan
    - Nadir  (bottom band, pitch=-90): Magenta
    """
    arr = np.zeros((h, w, 3), dtype=np.uint8)
    # Four horizontal quadrants around equator
    arr[:, 135:225] = (255, 0, 0)    # front (yaw 0) -> Red
    arr[:, 225:315] = (0, 255, 0)    # right (yaw +90) -> Green
    arr[:, 45:135] = (0, 0, 255)     # left  (yaw -90) -> Blue
    arr[:, 0:45] = (255, 255, 0)     # back  (yaw 180) -> Yellow
    arr[:, 315:360] = (255, 255, 0)  # back  (yaw 180) -> Yellow
    # Zenith & nadir caps
    arr[0:30, :] = (0, 255, 255)     # top -> Cyan
    arr[150:180, :] = (255, 0, 255)  # bottom -> Magenta
    return Image.fromarray(arr, mode="RGB")


def _center_rgb(img: Image.Image) -> tuple[int, int, int]:
    return img.getpixel((img.width // 2, img.height // 2))


def test_cardinal_directions_and_wraparound():
    eq = _make_directional_equirect()

    front = equirectangular_to_perspective(eq, yaw_deg=0, pitch_deg=0, fov_deg=60, width=64, height=64)
    assert _center_rgb(front) == (255, 0, 0)

    right = equirectangular_to_perspective(eq, yaw_deg=90, pitch_deg=0, fov_deg=60, width=64, height=64)
    assert _center_rgb(right) == (0, 255, 0)

    left = equirectangular_to_perspective(eq, yaw_deg=-90, pitch_deg=0, fov_deg=60, width=64, height=64)
    assert _center_rgb(left) == (0, 0, 255)

    back = equirectangular_to_perspective(eq, yaw_deg=180, pitch_deg=0, fov_deg=60, width=64, height=64)
    assert _center_rgb(back) == (255, 255, 0)

    up = equirectangular_to_perspective(eq, yaw_deg=0, pitch_deg=80, fov_deg=45, width=64, height=64)
    assert _center_rgb(up) == (0, 255, 255)

    down = equirectangular_to_perspective(eq, yaw_deg=0, pitch_deg=-80, fov_deg=45, width=64, height=64)
    assert _center_rgb(down) == (255, 0, 255)


def test_absolute_heading_offset():
    eq = _make_directional_equirect()
    # If pano center faces East (90°), looking South (180°) is yaw = +90° -> Green
    south = equirectangular_to_perspective(
        eq,
        absolute_heading_deg=180.0,
        pano_heading_deg=90.0,
        pitch_deg=0.0,
        fov_deg=60.0,
        width=64,
        height=64,
    )
    assert _center_rgb(south) == (0, 255, 0)
