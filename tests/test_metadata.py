"""Unit tests for EXIF GPS and GPano XMP metadata embedding."""

import piexif
from PIL import Image

from streetview_mcp.metadata import save_image_with_metadata


def test_save_equirectangular_embeds_exif_and_gpano_xmp(tmp_path):
    img = Image.new("RGB", (64, 32), color=(40, 120, 200))
    out = save_image_with_metadata(
        img,
        tmp_path / "pano.jpg",
        is_equirectangular=True,
        lat=40.758,
        lon=-73.9855,
        elevation=18.5,
        heading_deg=142.25,
        pitch_deg=1.5,
        roll_deg=-0.5,
        capture_date="2024-06",
        pano_id="TestPano12345678901234",
        copyright_text="© Google",
    )

    raw = out.read_bytes()
    assert b"http://ns.adobe.com/xap/1.0/\x00" in raw
    assert b"<GPano:ProjectionType>equirectangular</GPano:ProjectionType>" in raw
    assert b"<GPano:FullPanoWidthPixels>64</GPano:FullPanoWidthPixels>" in raw
    assert b"<GPano:FullPanoHeightPixels>32</GPano:FullPanoHeightPixels>" in raw
    assert b"<GPano:PoseHeadingDegrees>142.2500</GPano:PoseHeadingDegrees>" in raw

    exif = piexif.load(str(out))
    assert exif["GPS"][piexif.GPSIFD.GPSLatitudeRef] == b"N"
    assert exif["GPS"][piexif.GPSIFD.GPSLongitudeRef] == b"W"
    assert exif["GPS"][piexif.GPSIFD.GPSImgDirectionRef] == b"T"
    assert exif["GPS"][piexif.GPSIFD.GPSImgDirection] == (14225, 100)
    assert exif["Exif"][piexif.ExifIFD.DateTimeOriginal] == b"2024:06:01 12:00:00"
    assert b"TestPano12345678901234" in exif["0th"][piexif.ImageIFD.ImageDescription]


def test_save_perspective_skips_gpano_but_keeps_exif(tmp_path):
    img = Image.new("RGB", (64, 48), color=(200, 100, 50))
    out = save_image_with_metadata(
        img,
        tmp_path / "view.jpg",
        is_equirectangular=False,
        lat=-33.8568,
        lon=151.2153,
        heading_deg=90.0,
    )
    raw = out.read_bytes()
    assert b"GPano:ProjectionType" not in raw
    exif = piexif.load(str(out))
    assert exif["GPS"][piexif.GPSIFD.GPSLatitudeRef] == b"S"
    assert exif["GPS"][piexif.GPSIFD.GPSLongitudeRef] == b"E"
