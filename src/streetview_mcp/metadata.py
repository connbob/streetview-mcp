"""EXIF GPS and Google Photo Sphere GPano XMP metadata embedding for panoramas."""

from __future__ import annotations

import io
import math
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import piexif
from PIL import Image


def _deg_to_dms_rational(deg: float) -> tuple[tuple[int, int], tuple[int, int], tuple[int, int]]:
    abs_deg = abs(deg)
    d = int(abs_deg)
    rem_min = (abs_deg - d) * 60.0
    m = int(rem_min)
    s = (rem_min - m) * 60.0
    return ((d, 1), (m, 1), (int(round(s * 10000)), 10000))


def build_exif_bytes(
    *,
    lat: float | None = None,
    lon: float | None = None,
    elevation: float | None = None,
    heading_deg: float | None = None,
    capture_date: str | None = None,
    pano_id: str | None = None,
    copyright_text: str | None = None,
) -> bytes:
    """Construct an EXIF payload with GPS coordinates, heading, capture date, and ID."""
    zeroth: dict[int, Any] = {
        piexif.ImageIFD.Software: b"streetview-mcp",
    }
    if pano_id:
        zeroth[piexif.ImageIFD.ImageDescription] = f"Google Street View pano_id={pano_id}".encode(
            "utf-8"
        )
    if copyright_text:
        zeroth[piexif.ImageIFD.Copyright] = copyright_text.encode("utf-8", errors="ignore")

    exif_ifd: dict[int, Any] = {}
    if capture_date:
        # Normalize YYYY-MM or YYYY-MM-DD into EXIF YYYY:MM:DD HH:MM:SS
        parts = capture_date.split("-")
        year = parts[0] if len(parts) >= 1 and parts[0].isdigit() else "1970"
        month = parts[1].zfill(2) if len(parts) >= 2 and parts[1].isdigit() else "01"
        day = parts[2].zfill(2) if len(parts) >= 3 and parts[2].isdigit() else "01"
        dt_bytes = f"{year}:{month}:{day} 12:00:00".encode("ascii")
        exif_ifd[piexif.ExifIFD.DateTimeOriginal] = dt_bytes
        exif_ifd[piexif.ExifIFD.DateTimeDigitized] = dt_bytes

    gps_ifd: dict[int, Any] = {
        piexif.GPSIFD.GPSVersionID: (2, 3, 0, 0),
    }
    if lat is not None and lon is not None and math.isfinite(lat) and math.isfinite(lon):
        gps_ifd[piexif.GPSIFD.GPSLatitudeRef] = b"N" if lat >= 0 else b"S"
        gps_ifd[piexif.GPSIFD.GPSLatitude] = _deg_to_dms_rational(lat)
        gps_ifd[piexif.GPSIFD.GPSLongitudeRef] = b"E" if lon >= 0 else b"W"
        gps_ifd[piexif.GPSIFD.GPSLongitude] = _deg_to_dms_rational(lon)

    if elevation is not None and math.isfinite(elevation):
        gps_ifd[piexif.GPSIFD.GPSAltitudeRef] = 0 if elevation >= 0 else 1
        gps_ifd[piexif.GPSIFD.GPSAltitude] = (int(round(abs(elevation) * 100)), 100)

    if heading_deg is not None and math.isfinite(heading_deg):
        norm_heading = heading_deg % 360.0
        gps_ifd[piexif.GPSIFD.GPSImgDirectionRef] = b"T"
        gps_ifd[piexif.GPSIFD.GPSImgDirection] = (int(round(norm_heading * 100)), 100)

    return piexif.dump({"0th": zeroth, "Exif": exif_ifd, "GPS": gps_ifd})


def build_gpano_xmp(
    *,
    width: int,
    height: int,
    heading_deg: float | None = None,
    pitch_deg: float | None = None,
    roll_deg: float | None = None,
    pano_id: str | None = None,
) -> bytes:
    """Build a standards-compliant Google Photo Sphere XMP packet."""
    pose_tags = []
    if heading_deg is not None and math.isfinite(heading_deg):
        pose_tags.append(f"      <GPano:PoseHeadingDegrees>{heading_deg % 360.0:.4f}</GPano:PoseHeadingDegrees>")
    if pitch_deg is not None and math.isfinite(pitch_deg):
        pose_tags.append(f"      <GPano:PosePitchDegrees>{pitch_deg:.4f}</GPano:PosePitchDegrees>")
    if roll_deg is not None and math.isfinite(roll_deg):
        pose_tags.append(f"      <GPano:PoseRollDegrees>{roll_deg:.4f}</GPano:PoseRollDegrees>")
    if pano_id:
        pose_tags.append(f"      <GPano:SourcePhotosCount>1</GPano:SourcePhotosCount>")
        pose_tags.append(f"      <dc:identifier>{escape(pano_id)}</dc:identifier>")

    extra_xml = "\n".join(pose_tags)
    xmp = f"""<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
  <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
    <rdf:Description rdf:about=""
      xmlns:GPano="http://ns.google.com/photos/1.0/panorama/"
      xmlns:dc="http://purl.org/dc/elements/1.1/">
      <GPano:UsePanoramaViewer>True</GPano:UsePanoramaViewer>
      <GPano:ProjectionType>equirectangular</GPano:ProjectionType>
      <GPano:FullPanoWidthPixels>{width}</GPano:FullPanoWidthPixels>
      <GPano:FullPanoHeightPixels>{height}</GPano:FullPanoHeightPixels>
      <GPano:CroppedAreaImageWidthPixels>{width}</GPano:CroppedAreaImageWidthPixels>
      <GPano:CroppedAreaImageHeightPixels>{height}</GPano:CroppedAreaImageHeightPixels>
      <GPano:CroppedAreaLeftPixels>0</GPano:CroppedAreaLeftPixels>
      <GPano:CroppedAreaTopPixels>0</GPano:CroppedAreaTopPixels>
{extra_xml}
    </rdf:Description>
  </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>"""
    return xmp.encode("utf-8")


def inject_xmp_into_jpeg(jpeg_bytes: bytes, xmp_bytes: bytes) -> bytes:
    """Insert an APP1 XMP segment immediately after the JPEG SOI marker."""
    if not jpeg_bytes.startswith(b"\xff\xd8"):
        raise ValueError("Input is not a valid JPEG byte stream")
    header = b"http://ns.adobe.com/xap/1.0/\x00"
    payload = header + xmp_bytes
    if len(payload) + 2 > 65535:
        raise ValueError("XMP payload exceeds single JPEG APP1 segment limit")
    segment = b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload
    return jpeg_bytes[:2] + segment + jpeg_bytes[2:]


def save_image_with_metadata(
    image: Image.Image,
    output_path: str | Path,
    *,
    is_equirectangular: bool = True,
    quality: int = 92,
    lat: float | None = None,
    lon: float | None = None,
    elevation: float | None = None,
    heading_deg: float | None = None,
    pitch_deg: float | None = None,
    roll_deg: float | None = None,
    capture_date: str | None = None,
    pano_id: str | None = None,
    copyright_text: str | None = None,
    embed_metadata: bool = True,
) -> Path:
    """Save a PIL image as JPEG or PNG, embedding EXIF GPS and GPano XMP when JPEG."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    ext = out.suffix.lower()

    rgb_img = image.convert("RGB") if ext in (".jpg", ".jpeg", "") else image

    if ext in (".jpg", ".jpeg", ""):
        if ext == "":
            out = out.with_suffix(".jpg")
        buf = io.BytesIO()
        save_kwargs: dict[str, Any] = {"format": "JPEG", "quality": quality}
        if embed_metadata:
            save_kwargs["exif"] = build_exif_bytes(
                lat=lat,
                lon=lon,
                elevation=elevation,
                heading_deg=heading_deg,
                capture_date=capture_date,
                pano_id=pano_id,
                copyright_text=copyright_text,
            )
        rgb_img.save(buf, **save_kwargs)
        data = buf.getvalue()
        if embed_metadata and is_equirectangular:
            xmp = build_gpano_xmp(
                width=rgb_img.width,
                height=rgb_img.height,
                heading_deg=heading_deg,
                pitch_deg=pitch_deg,
                roll_deg=roll_deg,
                pano_id=pano_id,
            )
            data = inject_xmp_into_jpeg(data, xmp)
        out.write_bytes(data)
        return out

    rgb_img.save(out)
    return out
