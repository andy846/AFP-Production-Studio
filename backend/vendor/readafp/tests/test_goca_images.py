"""GOCA image orders must preserve raster geometry and reject incomplete data."""

import base64
import io
import struct
from xml.etree import ElementTree

import pytest
from PIL import Image

from readafp.goca import draw_goca


def _order(code, params=b""):
    return bytes((code, len(params))) + params


def _segment(orders, flag=0):
    return b"\x70\x0cGOCA" + bytes((0, flag)) + struct.pack(">H", len(orders)) + b"\0" * 4 + orders


def _window(image_units=2000):
    flags = 0x10 if image_units else 0
    body = struct.pack(">BBBB3H4h", flags, 0, 0, 0, 1000, 1000, image_units, -10, 990, 0, 800)
    return _order(0xF6, body)


_BEGIN = _order(0x91, struct.pack(">BBHH", 0, 0, 3, 2))
_ROW_1 = _order(0x92, b"\xbf")
_ROW_2 = _order(0x92, b"\x5f")
_END = _order(0x93)


def _image(graphic):
    node = ElementTree.fromstring(graphic.svg)
    assert node.tag == "image"
    png = base64.b64decode(node.attrib["href"].split(",", 1)[1])
    return node.attrib, Image.open(io.BytesIO(png)).convert("RGBA")


def test_current_position_image_uses_source_resolution_and_transparent_background():
    issues = []
    pos = _order(0x21, struct.pack(">hh", 100, 700))
    mix = bytes((0x0C, 0x02, 0x0D, 0x05))
    color = _order(0xB2, bytes.fromhex("00010000000008080800cc2055"))
    graph = draw_goca(_window(), _segment(pos + mix + color + _BEGIN + _ROW_1 + _ROW_2 + _END), issues=issues)
    assert issues == []
    attrs, raster = _image(graph)
    assert tuple(float(attrs[name]) for name in ("x", "y", "width", "height")) == (110, 100, 1.5, 1)
    assert raster.size == (3, 2)
    fg = (0xCC, 0x20, 0x55, 255)
    bg = (0, 0, 0, 0)
    assert [[raster.getpixel((x, y)) for x in range(3)] for y in range(2)] == [[fg, bg, fg], [bg, fg, bg]]


def test_positioned_image_keeps_physical_size_when_the_graphic_is_scaled():
    issues = []
    begin = _order(0xD1, struct.pack(">hhBBHH", -2, 760, 0, 0, 3, 2))
    graph = draw_goca(_window(), _segment(begin + _ROW_1 + _ROW_2 + _END), issues=issues, graphic_scale=(2, 4))
    assert issues == []
    attrs, _ = _image(graph)
    assert tuple(float(attrs[name]) for name in ("x", "y", "width", "height")) == (8, 40, 0.75, 0.25)


def test_unspecified_resolution_needs_reference_device_dpi():
    issues = []
    gad = _segment(_BEGIN + _ROW_1 + _ROW_2 + _END)
    assert draw_goca(_window(0), gad, issues=issues) is None
    assert any("resolution" in issue for issue in issues)

    issues.clear()
    graph = draw_goca(_window(0), gad, issues=issues, image_device_dpi=100)
    assert issues == []
    attrs, _ = _image(graph)
    assert tuple(float(attrs[name]) for name in ("width", "height")) == (3, 2)


def test_image_can_span_appended_segments():
    issues = []
    graph = draw_goca(_window(), _segment(_BEGIN + _ROW_1) + _segment(_ROW_2 + _END, 0x06), issues=issues)
    assert issues == []
    assert _image(graph)[1].size == (3, 2)


def test_new_segment_restores_the_drawing_defaults():
    issues = []
    pos = _order(0x21, struct.pack(">hh", 100, 700))
    red = _order(0xB2, bytes.fromhex("00010000000008080800ff0000"))
    graph = draw_goca(_window(), _segment(pos + red) + _segment(_BEGIN + _ROW_1 + _ROW_2 + _END), issues=issues)
    assert issues == []
    attrs, raster = _image(graph)
    assert (float(attrs["x"]), float(attrs["y"])) == (10, 800)
    assert raster.getpixel((0, 0)) == (0, 0, 0, 255)


@pytest.mark.parametrize("data", (
    _segment(_BEGIN + _ROW_1 + _END),
    _segment(_BEGIN + _ROW_1 + _ROW_2 + _ROW_2 + _END),
    _segment(_BEGIN + _ROW_1 + _order(0x92, b"\x00\x00") + _END),
    _segment(_BEGIN + _ROW_1 + _ROW_2),
    _segment(_BEGIN + _ROW_1) + _segment(_ROW_2 + _END),
    _segment(_BEGIN + _ROW_1 + _order(0x0A) + _ROW_2 + _END),
    _segment(_BEGIN + _ROW_1 + _ROW_2 + _order(0x93, b"\x00")),
    _segment(_order(0x91, b"\x01\x00\x00\x03\x00\x02") + _ROW_1 + _ROW_2 + _END),
))
def test_malformed_image_never_renders(data):
    issues = []
    assert draw_goca(_window(), data, issues=issues) is None
    assert any("GOCA image" in issue for issue in issues)
