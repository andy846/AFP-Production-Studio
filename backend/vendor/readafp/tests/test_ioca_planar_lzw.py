import io
import struct

import pytest
from PIL import Image

from readafp.ioca import image_blob, parse_image_segment


def _lzw_strip(plane):
    encoded = io.BytesIO()
    plane.save(encoded, format="TIFF", compression="tiff_lzw")
    with Image.open(encoded) as tiff:
        start, = tiff.tag_v2[273]
        length, = tiff.tag_v2[279]
    return encoded.getvalue()[start:start + length]


def _band_record(number, payload):
    body = bytes([number, 0, 0]) + payload
    return struct.pack(">HH", 0xFE9C, len(body)) + body


def _tile(planes, offset, width, height):
    band_records = []
    for number, channel in zip((1, 2, 3), planes, strict=True):
        payload = _lzw_strip(channel)
        band_records.extend((_band_record(number, payload[:8]),
                             _band_record(number, payload[8:])))
    return (
        b"\x8c\x00\xb5\x08" + struct.pack(">II", *offset)
        + b"\xb6\x08" + struct.pack(">II", width, height)
        + bytes.fromhex("95030d0100 960118 980403080808 9b080001000000080808")
        + b"".join(band_records)
        + b"\x8d\x00"
    )


@pytest.fixture
def planar_lzw_segment():
    expected = Image.new("RGB", (9, 5))
    expected.putdata([(x * 19, y * 31, (x + y) * 7 + 50)
                      for y in range(5) for x in range(9)])
    tile = _tile(expected.split(), (0, 0), *expected.size)
    return expected, bytes.fromhex("7000 9101ff febb00020000") + tile + bytes.fromhex("9300 7100")


def test_single_rgb_lzw_tile_preserves_channel_order_and_pixels(planar_lzw_segment):
    expected, segment = planar_lzw_segment
    image = parse_image_segment(segment)
    result = image_blob(image)
    assert result is not None
    assert (image.width, image.height) == expected.size
    assert image.parse_issues == []
    mime, png = result
    assert mime == "image/png"
    with Image.open(io.BytesIO(png)) as actual:
        assert actual.mode == "RGB"
        assert actual.tobytes() == expected.tobytes()


@pytest.mark.parametrize("old,new", [
    ("b508" + "00" * 8, "b508" + "00" * 7 + "01"),
    ("b6080000000900000005", "b6080001000000010000"),
    ("980403080808", "980403060808"),
    ("9b080001000000080808", "9b080004000000080808"),
    ("8d009300", "9300"),
    ("8d009300", "8d008c008d009300"),
])
def test_unsupported_or_malformed_rgb_lzw_tiles_are_rejected(planar_lzw_segment, old, new):
    _, segment = planar_lzw_segment
    old, new = bytes.fromhex(old), bytes.fromhex(new)
    assert old in segment
    image = parse_image_segment(segment.replace(old, new))
    assert image_blob(image) is None


def _raw_cmyk_tile():
    planes = (
        b"\x00\xff\x00\x00\x00\x7f",
        b"\x00\x00\xff\x00\x00\x00",
        b"\x00\x00\x00\xff\x00\x00",
        b"\x00\x00\x00\x00\xff\x7f",
    )
    header = bytes.fromhex(
        "7000 9101ff febb00020000 8c00 b5080000000000000000 b6080000000300000002 "
        "9503030100 960120 98050408080808 9b09000400000008080808"
    )
    rows = b"".join(
        _band_record(number, plane[:3]) + _band_record(number, plane[3:])
        for number, plane in enumerate(planes, 1)
    )
    return header + rows + bytes.fromhex("8d00 9300 7100")


def test_raw_planar_cmyk_tile_preserves_ink_polarity_and_color_order():
    image = parse_image_segment(_raw_cmyk_tile())
    result = image_blob(image)
    assert result is not None
    assert (image.width, image.height) == (3, 2)
    assert image.parse_issues == []
    mime, png = result
    assert mime == "image/png"
    with Image.open(io.BytesIO(png)) as actual:
        assert actual.mode == "RGB"
        assert actual.tobytes() == bytes([
            255, 255, 255, 0, 255, 255, 255, 0, 255,
            255, 255, 0, 0, 0, 0, 64, 128, 128,
        ])


def test_raw_planar_cmyk_requires_exact_band_lengths():
    segment = _raw_cmyk_tile()
    full = _band_record(4, b"\x00\xff\x7f")
    assert full in segment
    short = _band_record(4, b"\x00\xff")
    assert image_blob(parse_image_segment(segment.replace(full, short))) is None


def test_raw_planar_rgb_tile_keeps_all_channels_and_rejects_short_planes():
    segment = bytes.fromhex(
        '7000 9101ff febb00020000 8c00 b5080000000000000000 b6080000000200000001 '
        '9503030100 960118 980403080808 9b080001000000080808'
    )
    blue = _band_record(3, b'\x05\x06')
    segment += _band_record(1, b'\x01\x02') + _band_record(2, b'\x03\x04') + blue
    segment += bytes.fromhex('8d00 9300 7100')
    result = image_blob(parse_image_segment(segment))
    assert result is not None
    with Image.open(io.BytesIO(result[1])) as image:
        assert image.tobytes() == bytes([1, 3, 5, 2, 4, 6])
    assert image_blob(parse_image_segment(segment.replace(blue, _band_record(3, b'\x05')))) is None
