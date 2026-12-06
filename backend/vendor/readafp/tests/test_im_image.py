import io
import struct

import pytest
from PIL import Image

from readafp.im_image import decode_im_image


def _ioc(x=10, y=20):
    return (x.to_bytes(3, "big") + y.to_bytes(3, "big")
            + bytes.fromhex("00002d00 0000000000000000 03e803e8 ffff"))


def _iid(width, height, *, color=0xFF07, default_cell_width=0, default_cell_height=0):
    return (bytes.fromhex("0000096009600000000000000000")
            + struct.pack(">HHHH", 3000, 3000, width, height)
            + bytes.fromhex("000000002d00")
            + struct.pack(">HHHH", default_cell_width, default_cell_height, 1, color))


def _png(png):
    with Image.open(io.BytesIO(png)) as image:
        return image.copy()


def test_upright_simple_raster_uses_packed_rows_and_declared_source_resolution():
    # Ten meaningful bits, followed by six ignored padding bits.
    im = decode_im_image(_ioc(), _iid(5, 2), b"\xae\xbf", page_units_per_inch=1440)
    assert (im.x, im.y, im.width, im.height) == pytest.approx((48, 96, 24, 9.6))
    picture = _png(im.png)
    assert picture.size == (5, 2)
    assert picture.getpixel((0, 0)) == (0, 0, 0, 255)
    assert picture.getpixel((1, 0))[3] == 0
    assert picture.getchannel("A").tobytes() == bytes(
        (255, 0, 255, 0, 255, 255, 255, 0, 255, 0)
    )


def test_single_cell_repeats_and_trims_with_white_foreground():
    iid = _iid(5, 3, color=7, default_cell_width=2, default_cell_height=2)
    position = struct.pack(">HHHHHH", 2, 4, 0xFFFF, 0xFFFF, 5, 3)
    im = decode_im_image(_ioc(), iid, b"\x90", cell=position, page_units_per_inch=300)
    assert (im.x, im.y, im.width, im.height) == (12, 24, 5, 3)
    picture = _png(im.png)
    assert picture.getpixel((0, 0)) == (255, 255, 255, 255)
    assert picture.getchannel("A").tobytes() == bytes(
        (255, 0, 255, 0, 255, 0, 255, 0, 255, 0, 255, 0, 255, 0, 255)
    )


@pytest.mark.parametrize("ioc,iid,payload,cell", [
    (_ioc(), _iid(8, 2), b"\xff", None),
    (_ioc(), _iid(8, 1), b"\xff\x00", None),
    (_ioc(), _iid(8, 1, color=0xFF08), b"\xff", None),
    (_ioc()[:-1], _iid(8, 1), b"\xff", None),
    (_ioc(), _iid(32767, 32767), b"\xff", None),
    (_ioc()[:18] + bytes.fromhex("07d007d0ffff"), _iid(8, 1), b"\xff", None),
    (_ioc(), _iid(8, 1), b"\xff", b"\x00" * 12),
    (_ioc(), _iid(8, 1, default_cell_width=4), b"\xff", None),
])
def test_unsupported_or_malformed_im_remains_incomplete(ioc, iid, payload, cell):
    assert decode_im_image(ioc, iid, payload, cell=cell, page_units_per_inch=1440) is None
