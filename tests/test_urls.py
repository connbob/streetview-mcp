"""Unit tests for URL, coordinate, and pano_id parsing."""

import pytest

from streetview_mcp.urls import parse_target


def test_parse_latlon():
    t = parse_target("40.7580, -73.9855")
    assert t.lat == pytest.approx(40.7580)
    assert t.lon == pytest.approx(-73.9855)
    assert t.pano_id is None


def test_parse_google_maps_full_url():
    url = (
        "https://www.google.com/maps/@40.7580123,-73.9855456,3a,75y,123.4h,95.5t/"
        "data=!3m6!1e1!3m4!1sCAoSLEFGMVFpcE9fTestPanoId123!2e0!7i16384!8i8192"
    )
    t = parse_target(url)
    assert t.pano_id == "CAoSLEFGMVFpcE9fTestPanoId123"
    assert t.lat == pytest.approx(40.7580123)
    assert t.lon == pytest.approx(-73.9855456)
    assert t.fov == pytest.approx(75.0)
    assert t.heading == pytest.approx(123.4)
    assert t.pitch == pytest.approx(5.5)


def test_parse_api_pano_url():
    url = (
        "https://www.google.com/maps/@?api=1&map_action=pano"
        "&pano=AbCdEfGhIjKlMnOpQrStUv&viewpoint=51.5007,-0.1246&heading=270&pitch=-10&fov=80"
    )
    t = parse_target(url)
    assert t.pano_id == "AbCdEfGhIjKlMnOpQrStUv"
    assert t.lat == pytest.approx(51.5007)
    assert t.lon == pytest.approx(-0.1246)
    assert t.heading == pytest.approx(270.0)
    assert t.pitch == pytest.approx(-10.0)
    assert t.fov == pytest.approx(80.0)


def test_parse_raw_pano_id():
    t = parse_target("AbCdEfGhIjKlMnOpQrStUv")
    assert t.pano_id == "AbCdEfGhIjKlMnOpQrStUv"
    assert t.lat is None


def test_parse_invalid():
    with pytest.raises(ValueError):
        parse_target("not a valid target at all!!!")
