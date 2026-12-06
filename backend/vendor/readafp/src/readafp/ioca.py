"""IOCA image segment decoding.

An image object's IPD fields concatenate into one IOCA image segment: a
stream of self-defining fields (SDFs) in long format (code, u8 length,
params) or extended format (0xFE, code, u16 length, params). The fields
of interest here:

    0x94    Image Size      unit base, resolution, size in pixels
    0x95    Image Encoding  compression and recording algorithms
    0x96    IDE Size        bits per image data element
    0xFE92  Image Data      raw IDEs (may repeat; concatenated)
    0xFE9C  Band Image Data BANDNUM(1) reserved(2) then IDEs

The decoders cover what the corpus actually contains: uncompressed
bilevel and 8-bit grayscale rebuilt as PNG (stdlib zlib only),
T.6 Group 4 bilevel data decoded locally through Pillow/libtiff,
JPEG-compressed data passed through untouched, and band-interleaved
CMYK (one grayscale JPEG per ink plane) handed to the renderer as four
plane blobs for optical composition. A single full-size tile may also
carry TIFF LZW RGB planes or uncompressed CMYK planes.

Reference: IOCA Reference, AFPC-0003-09 (docs/specs/ioca-reference-09.pdf).
"""

import io
import logging
import struct
import warnings
import zlib
from dataclasses import dataclass, field, replace
from typing import Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Image Encoding (0x95) compression algorithm identifiers.
COMPRESSION_NONE = 0x03
COMPRESSION_JPEG = 0x83
COMPRESSION_GROUP4 = 0x82
COMPRESSION_IBM_MMR = 0x01
COMPRESSION_LZW = 0x0D
MAX_GROUP4_PIXELS = 64_000_000
MAX_GROUP4_BYTES = 16 * 1024 * 1024


def iter_sdfs(data: bytes, *, issues=None) -> Iterator[Tuple[int, bytes]]:
    """Yield (code, params) self-defining fields from an image segment.

    Extended-format codes are yielded as 0xFExx so callers can tell
    Image Data (0xFE92) from any long-format 0x92. A declared length
    of zero on an image-data SDF consumes the rest of the stream:
    afplib's IPDSpan fixture writes ``FE92 0000`` and then carries the
    pixel data in the following IPD field with no further framing.
    """
    pos = 0
    while pos < len(data):
        if data[pos] == 0xFE:
            if pos + 4 > len(data):
                if issues is not None:
                    issues.append("An extended IOCA parameter is truncated.")
                logger.warning("truncated extended SDF at offset %d", pos)
                break
            code = 0xFE00 | data[pos + 1]
            length = int.from_bytes(data[pos + 2 : pos + 4], "big")
            pos += 4
        else:
            if pos + 2 > len(data):
                if issues is not None:
                    issues.append("An IOCA parameter header is truncated.")
                break
            code = data[pos]
            length = data[pos + 1]
            pos += 2
        if length == 0 and code in (0xFE92, 0xFE9C):
            length = len(data) - pos
        if pos + length > len(data) and issues is not None and len(issues) < 128:
            issues.append("An IOCA parameter or image data field is truncated.")
        yield code, data[pos : pos + length]
        pos += length


@dataclass
class IocaImage:
    """One decoded IOCA image segment's parameters and pixel data."""

    width: int = 0  # pixels; 0 when the segment is tiled and omits 0x94
    height: int = 0
    hres: int = 0  # pixels per unit base (0x94 unit base 0 = 10 inches)
    vres: int = 0
    compression: int = COMPRESSION_NONE
    bits: int = 1  # IDE size: bits per image data element
    data: bytes = b""
    bands: Dict[int, bytes] = field(default_factory=dict)
    recording: int = 1  # RIDIC; only top-to-bottom is decoded for Group 4
    bit_order: int = 0
    parse_issues: List[str] = field(default_factory=list)
    tiled: bool = False


def _single_planar_tile_size(data: bytes, bits: int, compression: int) -> Optional[Tuple[int, int]]:
    """Recognize the supported zero-offset tile before decoding its planes."""
    fields = iter_sdfs(data)
    header = (
        (0x70, b""),
        (0x91, b"\xff"),
        (0xFEBB, b"\x00\x00"),  # No separate table of tile positions.
        (0x8C, b""),
        (0xB5, bytes(8)),
    )
    if any(next(fields, None) != parameter for parameter in header):
        return None
    size = next(fields, None)
    if size is None or size[0] != 0xB6 or len(size[1]) != 8:
        return None
    encoding = (0x95, bytes([compression, 1, 0]))
    if bits == 24:
        format_fields = (
            encoding,
            (0x96, b"\x18"),
            (0x98, bytes.fromhex("03080808")),
            (0x9B, bytes.fromhex("0001000000080808")),  # RGB, 8 bits/plane.
        )
    else:
        format_fields = (
            encoding,
            (0x96, b"\x20"),
            (0x98, bytes.fromhex("0408080808")),
            (0x9B, bytes.fromhex("000400000008080808")),  # CMYK, 0 = no ink.
        )
    if any(next(fields, None) != parameter for parameter in format_fields):
        return None
    for code, params in fields:
        if code == 0xFE9C and len(params) > 3 and params[1:3] == b"\0\0":
            continue
        if ((code, params) == (0x8D, b"")
                and next(fields, None) == (0x93, b"")
                and next(fields, None) == (0x71, b"")
                and next(fields, None) is None):
            return struct.unpack(">II", size[1])
        break
    return None


def parse_image_segment(data: bytes) -> Optional[IocaImage]:
    """Parse concatenated IPD bytes into an IocaImage, or None if empty."""
    img = IocaImage()
    bands: Dict[int, bytearray] = {}
    chunks = bytearray()
    seen = False
    for code, params in iter_sdfs(data, issues=img.parse_issues):
        if code in (0x8C, 0x8D, 0xB5, 0xB6, 0xFEBB):
            img.tiled = True
        if code == 0x94 and len(params) >= 9:  # Image Size
            seen = True
            img.hres = int.from_bytes(params[1:3], "big")
            img.vres = int.from_bytes(params[3:5], "big")
            img.width = int.from_bytes(params[5:7], "big")
            img.height = int.from_bytes(params[7:9], "big")
        elif code == 0x95 and len(params) >= 1:  # Image Encoding
            seen = True
            img.compression = params[0]
            if len(params) > 1:
                img.recording = params[1]
            if len(params) > 2:
                img.bit_order = params[2]
        elif code == 0x96 and params:  # IDE Size
            img.bits = params[0]
        elif code == 0xFE92:  # Image Data
            seen = True
            chunks += params
        elif code == 0xFE9C and len(params) >= 3:  # Band Image Data
            seen = True
            bands.setdefault(params[0], bytearray()).extend(params[3:])
    if not seen:
        return None
    img.data = bytes(chunks)
    img.bands = {num: bytes(buf) for num, buf in bands.items()}
    planar_rgb = img.bits == 24 and img.compression in (COMPRESSION_NONE, COMPRESSION_LZW)
    raw_cmyk = img.bits == 32 and img.compression == COMPRESSION_NONE
    if img.tiled and (planar_rgb or raw_cmyk):
        dimensions = _single_planar_tile_size(data, img.bits, img.compression)
        if dimensions is None:
            img.parse_issues.append("Unsupported or malformed planar IOCA tile layout.")
        else:
            img.width, img.height = dimensions
    if not img.data and len(img.bands) == 1:
        # Single-band data (e.g. a JPEG stream in band 1) is just image
        # data delivered through the banded SDF.
        img.data = next(iter(img.bands.values()))
    return img


def _png_chunk(tag: bytes, body: bytes) -> bytes:
    raw = tag + body
    return struct.pack(">I", len(body)) + raw + struct.pack(
        ">I", zlib.crc32(raw)
    )


def pack_png(width: int, height: int, bit_depth: int, color_type: int,
             row_bytes: int, pixels: bytes) -> bytes:
    """Pack raw scanlines into a minimal PNG (filter 0 on every row).

    ``pixels`` is the raster as PNG expects it: ``row_bytes`` bytes per
    scanline, gray 0 = black (also used by bcoca for bar code symbols).
    """
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type,
                       0, 0, 0)
    raster = bytearray()
    for row in range(height):
        raster.append(0)
        raster += pixels[row * row_bytes : (row + 1) * row_bytes]
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raster)))
        + _png_chunk(b"IEND", b"")
    )


def _group4_blob(img: IocaImage) -> Optional[Tuple[str, bytes]]:
    """Decode T.6 data through Pillow's local libtiff codec with bounded size.

    IOCA X'82' is T.6 Group 4, not IBM MMR (X'01'). A minimal, single-strip
    TIFF supplies the geometry; WhiteIsZero is the fax photometric convention.
    No filesystem access, external resources or executable is involved.
    """
    if (img.bits != 1 or img.recording != 1 or img.bit_order not in (0, 1) or img.width <= 0 or img.height <= 0
            or img.width > 65535 or img.height > 65535
            or img.width * img.height > MAX_GROUP4_PIXELS
            or not 0 < len(img.data) <= MAX_GROUP4_BYTES):
        return None
    try:
        pixels = _fax_pixels(img.width, img.height, img.data, 4, bit_order=img.bit_order)
        row_bytes = (img.width + 7) // 8
        if len(pixels) != row_bytes * img.height:
            return None
        return "image/png", pack_png(img.width, img.height, 1, 0, row_bytes, pixels)
    except (ImportError, OSError, ValueError, Warning):
        return None


def _fax_pixels(width, height, data, compression, *, bits=1, options=0, bit_order=0):
    samples = 3 if bits == 24 else 1
    depth = 8 if bits == 24 else bits
    tags = [(256, 4, 1, width), (257, 4, 1, height), (258, 3, samples, depth),
            (259, 3, 1, compression), (262, 3, 1, 0 if bits == 1 else (2 if samples == 3 else 1)),
            (266, 3, 1, 2 if bit_order else 1), (273, 4, 1, 0),
            (277, 3, 1, samples), (278, 4, 1, height), (279, 4, 1, len(data))]
    if compression in (3, 4):
        tags.append((292 if compression == 3 else 293, 4, 1, options))
    tags.sort()
    end_ifd = 8 + 2 + 12 * len(tags) + 4
    extra = struct.pack("<HHH", 8, 8, 8) if samples == 3 else b""
    offset = end_ifd + len(extra)
    header = b"II" + struct.pack("<HIH", 42, 8, len(tags))
    header += b"".join(struct.pack("<HHII", tag, kind, count,
                       offset if tag == 273 else end_ifd if tag == 258 and samples == 3 else value)
                       for tag, kind, count, value in tags) + bytes(4) + extra
    from PIL import Image
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with Image.open(io.BytesIO(header + data)) as image:
            image.load()
            return image.tobytes()


def _ibm_mmr_blob(img):
    """Convert the first 1D row to T.6; retain all remaining 2D row bits.

    IOCA Reference appendix A: IBM MMR uses an initial T.4 1D row,
    EOL/tag transitions, and no per-row EOL in the following 2D data.
    Support explicit EOL+1 / EOL+0 framing with declared dimensions only.
    """
    if (img.bits != 1 or img.recording != 1 or img.bit_order not in (0, 1) or not 0 < img.width <= 65535
            or not 0 < img.height <= 65535 or img.width * img.height > MAX_GROUP4_PIXELS
            or not 0 < len(img.data) <= MAX_GROUP4_BYTES):
        return None
    if img.bit_order:
        reversed_bytes = bytes(int(f"{value:08b}"[::-1], 2) for value in range(256))
        img = replace(img, data=img.data.translate(reversed_bytes), bit_order=0)
    eol = "000000000001"
    # Only the first row is expanded to a bit string, never the whole image.
    prefix = "".join(f"{b:08b}" for b in img.data[:img.width * 4 + 64])
    boundary = prefix.find(eol, 13)
    if not prefix.startswith(eol + "1") or boundary <= 13 or prefix[boundary + 12:boundary + 13] != "0":
        return None
    row = prefix[13:boundary]
    row_data = int(row.ljust((len(row) + 7) // 8 * 8, "0"), 2).to_bytes((len(row) + 7) // 8, "big")
    try:
        from PIL import Image
        pixels = _fax_pixels(img.width, 1, row_data, 2)
        with Image.frombytes("1", (img.width, 1), pixels) as first:
            buffer = io.BytesIO()
            first.save(buffer, format="TIFF", compression="group4", tiffinfo={262: 0})
        with Image.open(io.BytesIO(buffer.getvalue())) as encoded:
            offsets, counts = encoded.tag_v2[273], encoded.tag_v2[279]
            if len(offsets) != 1:
                return None
            raw = buffer.getvalue()[offsets[0]:offsets[0] + counts[0]]
        bits = "".join(f"{b:08b}" for b in raw)
        end = bits.rfind(eol + eol)
        if end <= 0:
            return None
        first_bits = bits[:end]
        tail_length = len(img.data) * 8 - boundary - 13
        tail = int.from_bytes(img.data, "big") & ((1 << tail_length) - 1)
        total = len(first_bits) + tail_length
        value = (int(first_bits, 2) << tail_length) | tail
        data = (value << (-total % 8)).to_bytes((total + 7) // 8, "big")
        return _group4_blob(replace(img, compression=COMPRESSION_GROUP4, data=data))
    except (ImportError, OSError, ValueError, Warning):
        return None


def image_blob(img: IocaImage) -> Optional[Tuple[str, bytes]]:
    """Turn a parsed image into (mime, bytes) a browser can display.

    Returns None for combinations the corpus has never shown us
    (unframed IBM MMR, Group 3 fax, banded uncompressed color, ...) — the
    caller should log and skip rather than render something invented.
    """
    if img.compression == COMPRESSION_GROUP4:
        return _group4_blob(img)
    if img.compression == COMPRESSION_IBM_MMR:
        return _ibm_mmr_blob(img)
    if img.compression == COMPRESSION_LZW and img.tiled or (
            img.compression == COMPRESSION_NONE and img.bits == 24 and img.tiled):
        return _planar_rgb_blob(img)
    if img.compression == COMPRESSION_NONE and img.bits == 32 and img.tiled:
        return _planar_cmyk_blob(img)
    if img.compression in (0x09, 0x0C, 0x0D, 0x80, 0x81):
        if (img.recording != 1 or img.bit_order not in (0, 1) or img.bits not in (1, 8, 24)
                or not 0 < img.width <= 65535 or not 0 < img.height <= 65535
                or img.width * img.height * max(1, img.bits // 8) > 64_000_000
                or not 0 < len(img.data) <= MAX_GROUP4_BYTES
                or img.compression in (0x09, 0x80, 0x81) and img.bits != 1):
            return None
        compression = {0x09: 2, 0x0C: 32773, 0x0D: 5, 0x80: 3, 0x81: 3}[img.compression]
        try:
            pixels = _fax_pixels(img.width, img.height, img.data, compression, bits=img.bits,
                                 options=1 if img.compression == 0x81 else 0, bit_order=img.bit_order)
            row_bytes = (img.width * img.bits + 7) // 8
            return "image/png", pack_png(img.width, img.height, 1 if img.bits == 1 else 8,
                                        2 if img.bits == 24 else 0, row_bytes, pixels)
        except (ImportError, OSError, ValueError, Warning):
            return None
    if img.compression == COMPRESSION_JPEG:
        start = img.data.find(b"\xff\xd8")
        if start >= 0:
            return "image/jpeg", img.data[start:]
        return None
    if img.compression != COMPRESSION_NONE:
        return None
    if (img.bits not in (1, 8, 24) or img.recording not in (1, 3) or img.bit_order not in (0, 1)
            or not 0 < img.width <= 65535 or not 0 < img.height <= 65535
            or img.width * img.height * max(1, img.bits // 8) > 64_000_000):
        return None
    row_bytes = (img.width * img.bits + 7) // 8
    if img.recording == 3 and img.height > 0 and len(img.data) >= row_bytes * img.height:
        img = replace(img, data=b"".join(img.data[row * row_bytes:(row + 1) * row_bytes]
                                       for row in range(img.height - 1, -1, -1)), recording=1)
    if img.bit_order:
        table = bytes(int(f"{value:08b}"[::-1], 2) for value in range(256))
        img = replace(img, data=img.data.translate(table), bit_order=0)
    if not img.data or img.width <= 0 or img.height <= 0:
        return None
    if img.bits == 1:
        row_bytes = (img.width + 7) // 8
        if len(img.data) < row_bytes * img.height:
            return None
        # IOCA bilevel: 1 = mark (black). PNG grayscale: 0 = black.
        inverted = bytes(b ^ 0xFF for b in img.data)
        return "image/png", pack_png(img.width, img.height, 1, 0, row_bytes,
                                 inverted)
    if img.bits == 8:
        if len(img.data) < img.width * img.height:
            return None
        return "image/png", pack_png(img.width, img.height, 8, 0, img.width,
                                 img.data)
    if img.bits == 24:
        row_bytes = img.width * 3
        if len(img.data) < row_bytes * img.height:
            return None
        return "image/png", pack_png(img.width, img.height, 8, 2, row_bytes,
                                 img.data)
    return None


def _planar_rgb_blob(img: IocaImage) -> Optional[Tuple[str, bytes]]:
    area = img.width * img.height
    if (img.parse_issues or img.data or img.bits != 24 or img.recording != 1
            or img.bit_order != 0 or not 0 < img.width <= 65535
            or not 0 < img.height <= 65535 or area * 3 > 64_000_000
            or set(img.bands) != {1, 2, 3}):
        return None
    if (img.compression == COMPRESSION_LZW
            and sum(len(plane) for plane in img.bands.values()) > MAX_GROUP4_BYTES):
        return None
    if img.compression == COMPRESSION_NONE and any(len(plane) != area for plane in img.bands.values()):
        return None
    pixels = bytearray(area * 3)
    try:
        for component, band in enumerate((1, 2, 3)):
            plane = img.bands[band]
            if img.compression == COMPRESSION_LZW:
                plane = _fax_pixels(img.width, img.height, plane, 5, bits=8)
            if len(plane) != area:
                return None
            pixels[component::3] = plane
        return "image/png", pack_png(img.width, img.height, 8, 2, img.width * 3, pixels)
    except (ImportError, OSError, ValueError, Warning):
        return None


def _planar_cmyk_blob(img: IocaImage) -> Optional[Tuple[str, bytes]]:
    """Composite four uncompressed subtractive ink planes into preview RGB."""
    area = img.width * img.height
    if (img.parse_issues or img.data or img.recording != 1 or img.bit_order != 0
            or not 0 < img.width <= 65535 or not 0 < img.height <= 65535
            or area * 4 > 64_000_000 or set(img.bands) != {1, 2, 3, 4}
            or any(len(plane) != area for plane in img.bands.values())):
        return None
    try:
        from PIL import Image

        size = (img.width, img.height)
        planes = [Image.frombytes("L", size, img.bands[band]) for band in (1, 2, 3, 4)]
        # Like the existing JPEG plane compositing, use (1 - ink) * (1 - black)
        # for display. This device-dependent source has no ICC profile here.
        rgb = Image.merge("CMYK", planes).convert("RGB")
        return "image/png", pack_png(*size, 8, 2, img.width * 3, rgb.tobytes())
    except (ImportError, OSError, ValueError, Warning):
        return None


def cmyk_jpeg_bands(img: IocaImage) -> Optional[List[bytes]]:
    """Return [C, M, Y, K] plane JPEGs from a 4-band JPEG image.

    FS45 band-interleaved CMYK carries one complete grayscale JPEG per
    Band Image Data band (BANDNUM 1-4 = C, M, Y, K). The renderer can
    composite the planes optically without decoding them.
    """
    if img.compression != COMPRESSION_JPEG or set(img.bands) != {1, 2, 3, 4}:
        return None
    bands = [img.bands[n] for n in (1, 2, 3, 4)]
    if not all(b.startswith(b"\xff\xd8") for b in bands):
        return None
    return bands
