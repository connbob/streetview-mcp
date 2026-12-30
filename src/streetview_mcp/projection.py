"""Fast vectorized equirectangular-to-perspective (gnomonic) projection."""

from __future__ import annotations

import math

import numpy as np
from PIL import Image


def equirectangular_to_perspective(
    equirect: Image.Image,
    *,
    yaw_deg: float = 0.0,
    pitch_deg: float = 0.0,
    fov_deg: float = 90.0,
    width: int = 1024,
    height: int = 768,
    pano_heading_deg: float | None = None,
    absolute_heading_deg: float | None = None,
) -> Image.Image:
    """Render a flat pinhole perspective crop from a 360° equirectangular panorama.

    Args:
        equirect: Source equirectangular PIL Image (2:1 aspect ratio).
        yaw_deg: Horizontal viewing angle relative to panorama center (degrees clockwise).
            Ignored if `absolute_heading_deg` and `pano_heading_deg` are provided.
        pitch_deg: Vertical viewing angle in degrees (-89 to +89; positive = look up).
        fov_deg: Horizontal field of view in degrees (10 to 150).
        width: Output image width in pixels.
        height: Output image height in pixels.
        pano_heading_deg: Compass heading (degrees clockwise from North) at equirectangular center.
        absolute_heading_deg: Desired compass heading (degrees clockwise from North). When set
            alongside `pano_heading_deg`, overrides `yaw_deg = absolute_heading_deg - pano_heading_deg`.

    Returns:
        Rendered perspective PIL Image (RGB).
    """
    if not (10.0 <= fov_deg <= 150.0):
        raise ValueError(f"fov_deg must be between 10 and 150, got {fov_deg}")
    if not (-89.5 <= pitch_deg <= 89.5):
        raise ValueError(f"pitch_deg must be between -89.5 and 89.5, got {pitch_deg}")
    if width < 16 or height < 16 or width > 8192 or height > 8192:
        raise ValueError(f"width and height must be in [16, 8192], got {width}x{height}")

    effective_yaw = yaw_deg
    if absolute_heading_deg is not None:
        if pano_heading_deg is not None:
            effective_yaw = absolute_heading_deg - pano_heading_deg
        else:
            effective_yaw = absolute_heading_deg

    src = np.asarray(equirect.convert("RGB"), dtype=np.float32)
    src_h, src_w, _ = src.shape

    # Pinhole camera focal length in pixels for the requested horizontal FOV
    f = (width / 2.0) / math.tan(math.radians(fov_deg) / 2.0)

    # Pixel coordinates centered at (0, 0): +x right, +y up, +z forward
    px = np.arange(width, dtype=np.float32) - (width - 1) / 2.0
    py = (height - 1) / 2.0 - np.arange(height, dtype=np.float32)
    gx, gy = np.meshgrid(px, py)
    gz = np.full_like(gx, f)

    # Normalize local camera rays
    norm = np.sqrt(gx * gx + gy * gy + gz * gz)
    vx = gx / norm
    vy = gy / norm
    vz = gz / norm

    # Pitch rotation around +X (positive pitch tilts view upward)
    pitch = math.radians(pitch_deg)
    cp, sp = math.cos(pitch), math.sin(pitch)
    x1 = vx
    y1 = vy * cp + vz * sp
    z1 = -vy * sp + vz * cp

    # Yaw rotation around +Y (positive yaw turns clockwise / right)
    yaw = math.radians(effective_yaw)
    cy, sy = math.cos(yaw), math.sin(yaw)
    x2 = x1 * cy + z1 * sy
    y2 = y1
    z2 = -x1 * sy + z1 * cy

    # Spherical angles -> equirectangular pixel coordinates
    lon = np.arctan2(x2, z2)  # [-pi, pi], 0 at center
    lat = np.arcsin(np.clip(y2, -1.0, 1.0))  # [-pi/2, pi/2], +pi/2 at top

    u = ((lon / (2.0 * math.pi)) + 0.5) * src_w
    v = (0.5 - (lat / math.pi)) * (src_h - 1)

    # Vectorized bilinear interpolation with horizontal wraparound and vertical clamping
    x0 = np.floor(u).astype(np.int32)
    y0 = np.floor(v).astype(np.int32)
    dx = (u - x0)[..., None]
    dy = (v - y0)[..., None]

    x0_w = x0 % src_w
    x1_w = (x0 + 1) % src_w
    y0_c = np.clip(y0, 0, src_h - 1)
    y1_c = np.clip(y0 + 1, 0, src_h - 1)

    c00 = src[y0_c, x0_w]
    c10 = src[y0_c, x1_w]
    c01 = src[y1_c, x0_w]
    c11 = src[y1_c, x1_w]

    out = (
        c00 * (1.0 - dx) * (1.0 - dy)
        + c10 * dx * (1.0 - dy)
        + c01 * (1.0 - dx) * dy
        + c11 * dx * dy
    )
    return Image.fromarray(np.clip(np.rint(out), 0, 255).astype(np.uint8), mode="RGB")
