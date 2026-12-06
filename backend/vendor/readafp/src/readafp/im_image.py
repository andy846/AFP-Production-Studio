"""Upright bilevel IM image decoding (MO:DCA Reference, Appendix C).

The legacy IOC/IID/IRD fields define an uncompressed bitstream, separate
from IOCA. Support a simple image or one unrotated, replicated cell with
point-to-pel mapping. Other variants stay unrendered.
"""

import io
import struct
from dataclasses import dataclass

MAX_IM_PIXELS = 8_000_000
_IOC_UPRIGHT = bytes.fromhex("00002d00 0000000000000000 03e803e8 ffff")
_IID_HEADER = bytes.fromhex("0000096009600000000000000000")
_IID_FIXED = bytes.fromhex("000000002d00")
_IM_COLORS = {
    0x0007: (255, 255, 255),
    0x0008: (0, 0, 0),
    0xFF07: (0, 0, 0),  # Presentation-device default for this raster preview.
}


@dataclass(frozen=True)
class ImImage:
    png: bytes
    x: float
    y: float
    width: float
    height: float


def _padded_rows(raster: bytes, width: int, height: int) -> bytes:
    """Pad each packed row for the PNG decoder; IRD pads only its final byte."""
    if width % 8 == 0:
        return raster
    stride = (width + 7) // 8
    rows = bytearray(stride * height)
    mask = (1 << width) - 1
    for y in range(height):
        start_bit = y * width
        start_byte, bit_offset = divmod(start_bit, 8)
        bits = raster[start_byte:(start_bit + width + 7) // 8]
        value = (int.from_bytes(bits, "big") >> (8 * len(bits) - bit_offset - width)) & mask
        rows[y * stride:(y + 1) * stride] = (value << (-width % 8)).to_bytes(stride, "big")
    return bytes(rows)


def _mask_png(raster, width, height, fill_width, fill_height, color):
    from PIL import Image

    padded = _padded_rows(raster, width, height)
    mask = Image.frombytes("1", (width, height), padded).convert("L")
    if (fill_width, fill_height) != (width, height):
        pixels = mask.tobytes()
        repeated = bytearray(fill_width * fill_height)
        repeat_x = (fill_width + width - 1) // width
        row_count = min(height, fill_height)
        rows = [(pixels[y * width:(y + 1) * width] * repeat_x)[:fill_width]
                for y in range(row_count)]
        for y in range(fill_height):
            row_start = y * fill_width
            repeated[row_start:row_start + fill_width] = rows[y % row_count]
        mask = Image.frombytes("L", (fill_width, fill_height), bytes(repeated))
    image = Image.new("RGBA", mask.size, (*color, 0))
    image.putalpha(mask)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def decode_im_image(
    ioc: bytes, iid: bytes, raster: bytes, *, page_units_per_inch: int, cell: bytes | None = None,
) -> ImImage | None:
    """Return an IM ink mask and its placement in the containing page's units."""
    if (len(ioc) != 24 or ioc[6:] != _IOC_UPRIGHT or len(iid) != 36
            or iid[:14] != _IID_HEADER or iid[22:28] != _IID_FIXED
            or iid[32:34] != b"\x00\x01" or page_units_per_inch <= 0):
        return None
    x = int.from_bytes(ioc[:3], "big")
    y = int.from_bytes(ioc[3:6], "big")
    xres, yres, width, height = struct.unpack_from(">4H", iid, 14)
    default_w, default_h, color_code = struct.unpack_from(">HH2xH", iid, 28)
    color = _IM_COLORS.get(color_code)
    if color is None or not 0 < xres == yres <= 32767 or max(x, y) > 32767:
        return None
    if cell is None:
        if default_w or default_h:
            return None
        fill_width, fill_height = width, height
    else:
        if len(cell) != 12:
            return None
        dx, dy, width, height, fill_width, fill_height = struct.unpack(">6H", cell)
        if max(dx, dy, default_w, default_h) > 32767:
            return None
        x, y = x + dx, y + dy
        width = default_w if width == 0xFFFF else width
        height = default_h if height == 0xFFFF else height
        fill_width = width if fill_width == 0xFFFF else fill_width
        fill_height = height if fill_height == 0xFFFF else fill_height
    if (not all(0 < extent <= 32767 for extent in (width, height, fill_width, fill_height))
            or max(width * height, fill_width * fill_height) > MAX_IM_PIXELS
            or len(raster) != (width * height + 7) // 8):
        return None
    try:
        png = _mask_png(raster, width, height, fill_width, fill_height, color)
    except (ImportError, OSError, ValueError):
        return None
    scale = page_units_per_inch * 10 / xres
    return ImImage(png, x * scale, y * scale, fill_width * scale, fill_height * scale)
