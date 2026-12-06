"""PTOCA presentation-text decoding and page extraction.

PTX structured fields carry chains of PTOCA control sequences:

    0x2B 0xD3            escape introducing a chain
    u8 length            counts the length byte, type byte and parameters
    u8 type              function type; low bit set = chained (the next
                         sequence follows immediately, without an escape)
    params               (length - 2 bytes)

Coordinates are in L-units along the inline (I, across the line) and
baseline (B, down the page) axes, scaled by the PGD/PTD units-per-base
(typically 14400 per 10 inches, i.e. 1440/inch).

Reference: PTOCA Reference, AFPC-0009-04 (docs/specs/ptoca-reference-04.pdf).
"""

import logging
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Dict, Iterator, List, Optional, Tuple

from readafp.bcoca import barcode_png, parse_barcode
from readafp.cidfont import CidFont
from readafp.foca import Font, Glyph, parse_code_page, parse_fonts, scan_coded_fonts
from readafp.gcgid import bridge_code_page
from readafp.goca import GocaGraphic, draw_goca, parse_gdd
from readafp.im_image import MAX_IM_PIXELS, decode_im_image
from readafp.ioca import cmyk_jpeg_bands, image_blob, parse_image_segment
from readafp.parser import SF_NAMES, StructuredField
from readafp.triplets import (
    codec_for_codepage_name,
    codec_for_cpgid,
    iter_triplets,
    mcf1_coded_font_names,
    mcf_font_resources,
    parse_mcf_codepages,
)
from readafp.type1 import glyph_to_path_d

logger = logging.getLogger(__name__)

ESCAPE = b"\x2b\xd3"

# Control sequence function types, keyed by the unchained (even) value.
CS_NAMES = {
    0x74: "STC (Set Text Color)",
    0x80: "SEC (Set Extended Text Color)",
    0xC0: "SIM (Set Inline Margin)",
    0xC2: "SIA (Set Intercharacter Adjustment)",
    0xC4: "SVI (Set Variable Space Increment)",
    0xC6: "AMI (Absolute Move Inline)",
    0xC8: "RMI (Relative Move Inline)",
    0xD0: "SBI (Set Baseline Increment)",
    0xD2: "AMB (Absolute Move Baseline)",
    0xD4: "RMB (Relative Move Baseline)",
    0xD8: "BLN (Begin Line)",
    0xDA: "TRN (Transparent Data)",
    0xE4: "DIR (Draw I-axis Rule)",
    0xE6: "DBR (Draw B-axis Rule)",
    0xF0: "SCFL (Set Coded Font Local)",
    0xF2: "BSU (Begin Suppression)",
    0xF4: "ESU (End Suppression)",
    0xF6: "STO (Set Text Orientation)",
    0xF8: "NOP (No Operation)",
}

# STC two-byte standard color values -> CSS color.
_STC_COLORS = {
    0x0001: "#0000ff",  # blue
    0x0002: "#ff0000",  # red
    0x0003: "#ff00ff",  # pink/magenta
    0x0004: "#00ff00",  # green
    0x0005: "#00ffff",  # turquoise/cyan
    0x0006: "#ffff00",  # yellow
    0x0008: "#000000",  # black
    0x0010: "#a52a2a",  # brown
    0xFF07: "#000000",  # "color of medium" default
}

DEFAULT_COLOR = "#000000"

# Rough glyph metrics used only to advance the inline coordinate after a
# text run when the producer does not issue an explicit move. 240 L-units
# is 12pt at 1440 units/inch.
DEFAULT_FONT_SIZE = 240
_CHAR_ADVANCE_RATIO = 0.55

# Cap content per page so pathological files (perf_ptx.afp carries 65k
# PTX fields in one unbracketed document) produce a bounded SVG.
MAX_RUNS_PER_PAGE = 5000


@dataclass
class ControlSequence:
    """One decoded PTOCA control sequence."""

    cs_type: int  # unchained (even) function type
    params: bytes

    @property
    def name(self) -> str:
        return CS_NAMES.get(self.cs_type, f"Unknown (0x{self.cs_type:02X})")


@dataclass
class FidelityNote:
    """A reason the render of an element may differ from the original.

    ``cat`` groups notes so the viewer can filter them: ``font`` (substitute
    font, external/non-embedded reference, estimated size, stretched run),
    ``glyph`` (a code point we couldn't map and omitted), ``codepage``
    (decoded with a fallback/bridged code page), ``image`` (composite or
    scaling approximation). ``msg`` is a short human explanation.
    """

    cat: str
    msg: str


@dataclass
class FontInfo:
    """A font mapped to a local id by MDR/MCF, as far as we can decode it."""

    family: str = "Arial"
    weight: str = "normal"
    size: Optional[int] = None  # L-units (at 1440/inch, 1pt = 20 units)
    # Point size decoded from an external coded-font name when no MDR/raster
    # font declares one; resolved to L-units at render time (needs page upi).
    size_pt: Optional[float] = None
    notes: List[FidelityNote] = field(default_factory=list)
    data_object_font: bool = False
    utf16_text: bool = False
    inline_name: Optional[str] = None
    horizontal_size: int = 0
    character_rotation: int = 0
    mcf_size_declared: bool = False
    mcf_horizontal_ratio: float = 1.0
    cid_face: Optional[CidFont] = None


@dataclass
class TextRun:
    """A run of text positioned on a page, in page L-units."""

    x: int
    y: int
    text: str
    color: str = DEFAULT_COLOR
    font_id: Optional[int] = None
    font_size: int = DEFAULT_FONT_SIZE
    font_family: str = "Arial"
    font_weight: str = "normal"
    orientation: int = 0  # clockwise degrees (0/90/180/270) from STO
    src: Optional[int] = None  # offset of the PTX field that produced it
    fit: bool = True  # allow width-fitting; False for fixed synthetic layout
    # Width of the space character in L-units, from a preceding SVI (Set
    # Variable Space Increment). Producers vary it per line to justify text
    # (wide spaces fill the column; the last line drops to the natural
    # minimum). None when no SVI applies — spaces use the font default.
    space_width: Optional[int] = None
    notes: List[FidelityNote] = field(default_factory=list)
    preview_only: bool = False  # visible placeholder, not extracted text
    outlines: Optional[tuple] = None  # scale x, scale y, (inline offset, path) pairs
    horizontal_ratio: float = 1.0
    declared_size: bool = False


@dataclass
class ImageRef:
    """A raster image placed on a page, in page L-units."""

    x: int
    y: int
    width: int
    height: int
    mime: str
    data: bytes
    # CMYK plane JPEGs for band-interleaved images; data is empty then.
    bands: Optional[List[bytes]] = None
    # Scale without smoothing (bar code symbols: one pixel per module).
    crisp: bool = False
    # Recolor a 1-bit black-on-white glyph bitmap to this hex color (ink
    # becomes the color, the white background becomes transparent). Set for
    # embedded raster glyphs carrying an STC/SEC text color; None leaves the
    # bitmap untouched (IOCA photos, bar codes).
    recolor: Optional[str] = None
    notes: List[FidelityNote] = field(default_factory=list)
    # Page-space rotation (angle_deg, cx, cy) for rotated text orientations
    # (STO 90/180/270). None = upright; the renderer adds a rotate transform.
    rotate: Optional[tuple] = None


@dataclass
class Rule:
    """A solid rule (line) on a page, in page L-units."""

    x: int
    y: int
    length: int
    thickness: int
    axis: str  # "I" (horizontal) or "B" (vertical)
    color: str = DEFAULT_COLOR
    src: Optional[int] = None  # offset of the PTX field that produced it


@dataclass
class VectorGraphic:
    """A GOCA vector graphic placed on a page, in page L-units."""

    x: int
    y: int
    width: int   # bounding box in L-units (from OBD Object Area Size)
    height: int
    graphic: GocaGraphic  # SVG fragment in GPS-unit coordinate space
    # Page-space rotation (angle_deg, cx, cy) for rotated text orientations.
    rotate: Optional[tuple] = None
    view_box: Optional[Tuple[float, float, float, float]] = None


@dataclass
class Page:
    """One page's geometry and rough presentation-text content."""

    width: int = 12240  # letter at 1440/inch
    height: int = 15840
    units_per_inch: int = 1440
    texts: List[TextRun] = field(default_factory=list)
    rules: List[Rule] = field(default_factory=list)
    images: List[ImageRef] = field(default_factory=list)
    graphics: List[VectorGraphic] = field(default_factory=list)
    # Decoded text for runs drawn as embedded glyph shapes/bitmaps rather
    # than <text>; not rendered, but kept so Copy-text / .txt export still
    # yields the page's words.
    text_layer: List[TextRun] = field(default_factory=list)
    truncated: bool = False  # content dropped after MAX_RUNS_PER_PAGE
    coded_text_incomplete: bool = False
    render_issues: List[dict] = field(default_factory=list)
    deferred_segments: List[Tuple[str, int, int, int, Tuple[int, ...]]] = field(default_factory=list)
    overlay_boundaries: List[Tuple[int, int, int, int]] = field(default_factory=list)

    def paint_position(self) -> Tuple[int, int, int, int]:
        return len(self.rules), len(self.images), len(self.graphics), len(self.texts)

    @property
    def plain_text(self) -> str:
        """Text runs joined in reading order (top-down, then left-right).

        Includes substitute-font runs and decoded embedded glyph runs.
        Visible placeholders and glyphs without Unicode text are omitted.
        """
        ordered = sorted(self.texts + self.text_layer, key=lambda r: (r.y, r.x))
        lines: List[str] = []
        last_y: Optional[int] = None
        for run in ordered:
            if run.preview_only:
                continue
            if last_y is not None and abs(run.y - last_y) > 40:
                lines.append("\n")
            elif lines:
                lines.append(" ")
            lines.append(run.text)
            last_y = run.y
        return "".join(lines)


def iter_control_sequences(data: bytes, *, issues=None) -> Iterator[ControlSequence]:
    """Yield PTOCA control sequences from PTX field data.

    Malformed tails are logged and skipped rather than raised: a partial
    decode of real-world PTX is more useful than none.
    """
    pos = 0
    chained = False
    while pos < len(data):
        if not chained:
            esc = data.find(ESCAPE, pos)
            if esc < 0:
                if issues is not None and data[pos:].strip(b"\x00\x40"):
                    issues.append("Unrecognized bytes were skipped in presentation text.")
                break
            if issues is not None and data[pos:esc].strip(b"\x00\x40"):
                issues.append("Unrecognized bytes were skipped before a text control sequence.")
            pos = esc + 2
        if pos + 2 > len(data):
            if issues is not None:
                issues.append("A presentation-text control sequence is truncated.")
            logger.warning("truncated control sequence at offset %d", pos)
            break
        length, cs_type = data[pos], data[pos + 1]
        if length < 2 or pos + length > len(data):
            if issues is not None:
                issues.append("A presentation-text control sequence has an invalid length.")
            logger.warning(
                "bad control sequence length %d at offset %d", length, pos
            )
            break
        yield ControlSequence(
            cs_type=cs_type & 0xFE, params=bytes(data[pos + 2 : pos + length])
        )
        chained = bool(cs_type & 0x01)
        pos += length


def _decode_trn_counted(
    params: bytes, codepage: str = "cp500"
) -> Tuple[str, int, str, int]:
    """Decode TRN text, plus glyphs-stripped count and the codec used.

    Same decoding as :func:`_decode_trn`. The extra returns let callers
    raise fidelity notes: the count of code points dropped by
    :func:`_strip_controls` (producer symbol bytes the generic codec can't
    map) and the codec actually applied (``"utf-16-be"`` for TrueType flows,
    else the EBCDIC code page) so a "fallback code page" note never fires on
    a Unicode run.
    """
    if len(params) >= 2 and len(params) % 2 == 0:
        high_zeros = sum(1 for b in params[0::2] if b == 0)
        if high_zeros >= len(params) // 2 * 0.8:
            try:
                return params.decode("utf-16-be"), 0, "utf-16-be", 0
            except UnicodeDecodeError:
                pass
    used = codepage
    try:
        text = params.decode(codepage)
    except (UnicodeDecodeError, LookupError):
        text = params.decode("cp500", errors="replace")
        used = "cp500"
    # X'3F' is the EBCDIC SUBSTITUTE character (U+001A): the byte a producer
    # writes when it cannot encode a glyph in the AFP code page. Apache FOP
    # uses it two ways — a lone X'3F' amid real text is its list bullet
    # (confirmed against FOP's own AFP+PDF list output, so we render "•"), but
    # a run that is *mostly* X'3F' means the producer had no AFP font for those
    # glyphs and dropped them wholesale (e.g. a ZapfDingbats/Symbol specimen
    # FOP couldn't map becomes all X'3F'). Count them so the caller can flag a
    # dropped-glyph run rather than pretend it was a row of bullets.
    n_substitute = text.count("\x1a")
    text = text.replace("\x1a", "•")
    stripped = _strip_controls(text)
    return stripped, len(text) - len(stripped), used, n_substitute


def _decode_trn(params: bytes, codepage: str = "cp500") -> str:
    """Decode TRN text bytes: UTF-16BE for TrueType flows, else EBCDIC.

    ``codepage`` selects the EBCDIC decoder ring: the current font's
    MCF-labeled code page when the file declares one, else the user's
    choice. The UTF-16BE heuristic stays: text over Latin scripts has a
    zero high byte for nearly every character.
    """
    return _decode_trn_counted(params, codepage)[0]  # text only


def _strip_controls(text: str) -> str:
    """Drop C0/C1 control characters (keep tab/newline/CR and space).

    A byte that the active code page can't map to a real glyph often decodes
    to a control character (e.g. a producer's symbol code point our generic
    EBCDIC codec doesn't know — FOP encodes its list bullet at X'3F', which
    cp500 yields as U+001A). Rendering that as a tofu box □ misrepresents the
    page, so we omit it rather than fabricate a glyph we can't confirm.
    """
    if not any(ch < " " and ch not in "\t\n\r" or "\x7f" <= ch <= "\x9f"
               for ch in text):
        return text
    return "".join(
        ch for ch in text
        if ch in "\t\n\r" or (ch >= " " and not "\x7f" <= ch <= "\x9f")
    )


def _u16(b: bytes, off: int = 0) -> int:
    return int.from_bytes(b[off : off + 2], "big")


def _s16(b: bytes, off: int = 0) -> int:
    return int.from_bytes(b[off : off + 2], "big", signed=True)


def _substitute_font(typeface: str) -> Optional[Tuple[str, str]]:
    """Pick a CSS (family, weight) for a FOCA typeface, or None to skip.

    A document's embedded character set names its typeface (e.g.
    "COURIER", "TIMES-ROMAN", "TIMES-BOLD"); mapping that to a matching
    web font makes substitute text far closer to the original metrics than
    Arial, which also stops the inline-width fit from over-stretching it.
    """
    t = typeface.upper()
    weight = "bold" if "BOLD" in t else "normal"
    if "COURIER" in t or "MONO" in t:
        return "Courier New, monospace", weight
    if "TIMES" in t or "ROMAN" in t or "SERIF" in t:
        return "Times New Roman, serif", weight
    if "ARIAL" in t and "NARROW" in t:
        return "Arial Narrow, Arial, sans-serif", weight
    if "HELVETICA" in t or "ARIAL" in t or "SANS" in t:
        return "Arial, sans-serif", weight
    return None


# IBM / Apache FOP coded-font & character-set names encode the typeface in
# the 3rd character (e.g. C0H200B0 = Helvetica, C04200B0 = Courier,
# C0N200B0 = Times New Roman). When a font is *external* (not embedded and
# no MDR), this name is the only clue to whether it's serif/sans/mono.
_CODED_FONT_TYPEFACE = {
    "H": "HELVETICA", "4": "COURIER", "N": "TIMES", "T": "TIMES",
    "S": "TIMES", "5": "TIMES",
}


def _coded_font_substitute(name: str) -> Optional[Tuple[str, str]]:
    """Infer a substitute font from an IBM/FOP coded-font name, or None."""
    if len(name) >= 3 and name[:2] == "C0":
        return _substitute_font(_CODED_FONT_TYPEFACE.get(name[2], ""))
    return None


def _coded_font_point_size(name: str) -> Optional[float]:
    """Point size encoded in an IBM/FOP character-set name, or None.

    IBM raster character-set names like ``C0H200B0`` carry the point size in
    the 7th character: ``'0'`` (as in ``…00``) means 10 pt, otherwise
    ``10 + the letter's position in the alphabet`` — B=12, D=14, F=16, H=18 …
    Verified against the FOP fop-pairs' PDF ``Tf`` sizes (exact on 7 of 8
    pairs; only the scaled-text ``textdeko`` demo uses sizes not in any name).
    Only C0-prefixed names qualify, so it never fires on non-IBM names.
    """
    if len(name) < 7 or name[:2] != "C0":
        return None
    c = name[6]
    if c == "0":
        return 10.0
    if "A" <= c <= "Z":
        return 10.0 + (ord(c) - ord("A") + 1)
    return None


# Short label for a CSS font stack, for fidelity notes ("…rendered as Arial").
_FAMILY_LABEL = {
    "Arial, sans-serif": "Arial",
    "Arial Narrow, Arial, sans-serif": "Arial Narrow (or Arial if unavailable)",
    "Times New Roman, serif": "Times New Roman",
    "Courier New, monospace": "Courier New",
}


@dataclass(frozen=True)
class _McfFont:
    name: str
    height: int
    horizontal: int
    utf16: bool
    character_rotation: int


def _mcf2_coded_fonts(data: bytes) -> Dict[int, _McfFont]:
    """Read named coded fonts and explicit outline metrics in MCF format 2."""
    result: Dict[int, _McfFont] = {}
    pos = 0
    while pos + 2 <= len(data):
        length = _u16(data, pos)
        if length < 2 or pos + length > len(data):
            break
        local_id = None
        name = ""
        height = horizontal = rotation = 0
        utf16 = False
        for tid, value in iter_triplets(data[pos + 2:pos + length]):
            if tid == 0x24 and len(value) == 2 and value[0] in (0, 5):
                local_id = value[1]
            elif tid == 0x02 and len(value) > 2 and value[:2] == b"\x8e\x00":
                name = value[2:].decode("cp500").strip()
            elif tid == 0x1F and 7 <= len(value) <= 18:
                height = _u16(value, 2)
            elif tid == 0x5D and len(value) == 2:
                horizontal = _u16(value)
            elif tid == 0x26 and len(value) == 2:
                rotation = _u16(value)
            elif tid == 0x50 and len(value) == 4:
                utf16 = value[2:] == b"\x72\x00"
        if local_id is not None and name:
            result[local_id] = _McfFont(name, height, horizontal, utf16, rotation)
        pos += length
    return result


def _typeface_label(cs_name: str, typefaces: Dict[str, str]) -> str:
    """Readable typeface for a character set: embedded name, else coded-font."""
    tf = typefaces.get(cs_name or "", "")
    if tf:
        return tf.title().replace("-", " ")
    if len(cs_name) >= 3 and cs_name[:2] == "C0":
        return _CODED_FONT_TYPEFACE.get(cs_name[2], "").title()
    return ""


def parse_mdr_fonts(data: bytes) -> Dict[int, FontInfo]:
    """Extract font name/size per local id from an MDR (Map Data Resource).

    The MDR body is repeating groups (u16 length includes itself), each
    holding triplets. For data-object fonts the useful ones are:

    - 0x02 FQN type 0xDE: the font's full name (e.g. "Arial Bold")
    - 0x8B data-object font descriptor: point size in 1/20 pt at offset 2,
      which at 1440 L-units/inch is the size in L-units directly
    - 0x02 FQN type 0xBE: the local id PTX SCFL sequences select
    """
    fonts: Dict[int, FontInfo] = {}
    pos = 0
    while pos + 2 <= len(data):
        group_len = _u16(data, pos)
        if group_len < 2 or pos + group_len > len(data):
            break
        name: Optional[str] = None
        size: Optional[int] = None
        local_id: Optional[int] = None
        name_codec = None
        data_object_font = unicode_font = False
        encoding_override = False
        horizontal_size = character_rotation = 0
        for tid, tdata in iter_triplets(data[pos + 2 : pos + group_len]):
            if tid in (0x20, 0x50) or (tid == 0x02 and tdata[:1] == b"\x85"):
                encoding_override = True
            if tid == 0x01 and len(tdata) == 4:
                name_codec = codec_for_cpgid(_u16(tdata, 2))
            elif tid == 0x02 and len(tdata) >= 3:
                if tdata[:2] == b"\xde\0":
                    try:
                        name = (tdata[2:].decode(name_codec) if name_codec else _decode_trn(tdata[2:])).strip()
                    except UnicodeDecodeError:
                        name = None
                elif tdata[0] == 0xBE:
                    local_id = tdata[-1]
            elif tid == 0x8B and len(tdata) >= 4:
                size = _u16(tdata, 2)
                # TrueType/OpenType technology with Microsoft's Unicode cmap.
                data_object_font = tdata[1] == 0x20
                unicode_font = data_object_font and tdata[8:12] == b"\0\3\0\1"
                if unicode_font:
                    horizontal_size, character_rotation = _u16(tdata, 4), _u16(tdata, 6)
        if local_id is not None:
            family = name or "Arial"
            weight = "normal"
            for marker in (" Bold", " bold"):
                if marker in family:
                    family = family.replace(marker, "")
                    weight = "bold"
            fonts[local_id] = FontInfo(family=family, weight=weight, size=size,
                                       data_object_font=data_object_font,
                                       utf16_text=unicode_font and not encoding_override,
                                       inline_name=name if unicode_font and not encoding_override else None,
                                       horizontal_size=horizontal_size, character_rotation=character_rotation)
        pos += group_len
    return fonts


def _sec_color(params: bytes) -> Optional[str]:
    """Decode an SEC (Set Extended Color) RGB value, if that's what it is."""
    # reserved(1) colorspace(1) reserved(4) sizes(4) value(...)
    if len(params) >= 13 and params[1] == 0x01 and params[6:9] == b"\x08\x08\x08":
        r, g, b = params[10], params[11], params[12]
        return f"#{r:02x}{g:02x}{b:02x}"
    return None


@dataclass
class _EmbeddedFont:
    """A coded font whose code page and glyphs are both embedded.

    Lets document text be drawn in the file's own font: each text byte
    resolves through ``cp_map`` (code point → GCGID) to a glyph. Raster
    fonts use ``glyphs`` (GCGID → foca.Glyph bitmap); outline fonts (Type 1
    / CFF) instead carry ``outline_glyphs`` (GCGID → type1.Glyph path) and
    a design-unit ``units_per_em`` so each glyph can be drawn as an SVG
    path scaled to the run's point size.
    """

    cp_map: Dict[int, str]
    glyphs: Dict[str, object]
    ref_height: int = 1  # tallest glyph box (pels): the uniform scale base
    outline_glyphs: Optional[Dict[str, object]] = None
    units_per_em: int = 0
    codec: Optional[str] = None  # codec for the hidden text-extraction layer
    resolution: int = 0  # raster font pattern resolution (pels/inch)
    point_size: float = 0.0  # raster font nominal size (points)


# A TRN run is drawn in the embedded font only when at least this fraction
# of its bytes resolve to a real glyph; below it the whole run falls back to
# a substitute font, so a few unbridged bytes (e.g. punctuation an external
# code page can't map) never riddle a word with blank gaps.
_EMBED_COVERAGE_MIN = 0.7

# Embedded *raster* glyphs are 1-bit bitmaps: crisp when large but thin and
# aliased once a small body font is scaled down to screen. So only draw them
# for display-size fonts (titles, headings) and let smaller text fall back to
# a clean substitute font. Outline (vector) glyphs have no such limit.
_EMBED_MIN_POINT_SIZE = 20.0


@dataclass
class _FixedRasterSection:
    font: Font
    glyphs: Dict[int, Glyph]
    space_code: tuple


@dataclass
class _FixedCodedFont:
    double_byte: bool
    sections: Dict[int, _FixedRasterSection]
    codec: Optional[str] = None
    space_code: Optional[tuple] = None


class _TextState:
    """Mutable PTOCA interpreter state, carried across PTX fields of a page."""

    def __init__(
        self,
        fonts: Optional[Dict[int, FontInfo]] = None,
        codepage: str = "cp500",
        font_codepages: Optional[Dict[int, str]] = None,
        embedded_text_fonts: Optional[Dict[int, _EmbeddedFont]] = None,
        embed_small_fonts: bool = False,
        coded_raster_fonts: Optional[Dict[int, _FixedCodedFont]] = None,
        inline_fonts: Optional[dict] = None,
        preview_inline_fonts: bool = False,
    ) -> None:
        self.codepage = codepage
        # When True, small embedded raster fonts (below the display-size gate)
        # are still drawn in the document's own glyphs, anti-aliased, instead
        # of falling back to a substitute font.
        self.embed_small_fonts = embed_small_fonts
        # Coded fonts whose code page and glyphs are embedded in the file,
        # so their text can be drawn in the document's own raster font.
        self.embedded_text_fonts = (
            embedded_text_fonts if embedded_text_fonts is not None else {}
        )
        # Per-coded-font code pages from MCF labels; the plain codepage
        # is the fallback for fonts the file leaves unlabeled.
        self.font_codepages = font_codepages if font_codepages is not None else {}
        self.coded_raster_fonts = coded_raster_fonts if coded_raster_fonts is not None else {}
        self.i = 0
        self.b = 0
        self.inline_margin = 0
        self.baseline_increment = 0
        # Variable-space character increment (SVI), in L-units. None means
        # no SVI seen, so spaces fall back to the font's own advance.
        self.space_increment: Optional[int] = None
        self.color = DEFAULT_COLOR
        self.font_id: Optional[int] = None
        self.field_offset: Optional[int] = None
        # For implicit pages (no BPG/EPG): flow text and wrap at this
        # inline position, like a text dump, instead of letting runs
        # without explicit moves pile up on one endless line.
        self.wrap_width: Optional[int] = None
        # STO inline direction as clockwise degrees (0=right,90=down,
        # 180=left,270=up); also determines coordinate axis mapping.
        self.orientation: int = 0
        self.try_inline_fonts = inline_fonts is not None or preview_inline_fonts
        self.preview_inline_fonts = preview_inline_fonts
        self.inline_fonts = inline_fonts or {}
        self.inline_orientation_verified = True
        self.inline_page_units_verified = False
        self.inline_text_geometry: tuple[int, bytes] | None = None
        self.inline_position_verified = False
        self.baseline_position_verified = False
        # Keep the caller's dict: it may be filled by MDRs seen later
        # (the page's AEG comes after BPG).
        self.fonts = fonts if fonts is not None else {}

    def apply(self, cs: ControlSequence, page: Page) -> None:
        t, p = cs.cs_type, cs.params
        if t == 0xC6 and len(p) >= 2:  # AMI (DSPLCMNT is SBIN per PTOCA)
            self.i = _s16(p)
            self.inline_position_verified = True
        elif t == 0xC8 and len(p) >= 2:  # RMI
            self.i += _s16(p)
        elif t == 0xD2 and len(p) >= 2:  # AMB (DSPLCMNT is SBIN per PTOCA)
            self.b = _s16(p)
            self.baseline_position_verified = True
        elif t == 0xD4 and len(p) >= 2:  # RMB
            self.b += _s16(p)
        elif t == 0xC0 and len(p) >= 2:  # SIM
            self.inline_margin = _u16(p)
        elif t == 0xC4 and len(p) >= 2:  # SVI: set variable-space increment
            self.space_increment = _u16(p)
        elif t == 0xD0 and len(p) >= 2:  # SBI
            self.baseline_increment = _s16(p)
        elif t == 0xD8:  # BLN
            self.b += self.baseline_increment
            self.i = self.inline_margin
        elif t == 0xF0 and len(p) >= 1:  # SCFL
            self.font_id = p[0]
        elif t == 0x74 and len(p) >= 2:  # STC
            self.color = _STC_COLORS.get(_u16(p), DEFAULT_COLOR)
        elif t == 0x80:  # SEC
            color = _sec_color(p)
            if color is None:
                _render_issue(page, "COLOR_APPROXIMATION", self.field_offset,
                              "An extended text color could not be decoded.")
            self.color = color or self.color
        elif t == 0xF6 and len(p) >= 2:  # STO
            # INLORENT is a u16 in units of 1/128 degree, CW from +X.
            # Standard values: 0=right, 11520=90°CW=down, 23040=180°=left,
            # 34560=270°CW=up.  Position resets to the page origin.
            self.orientation = (_u16(p) // 128) % 360
            self.inline_orientation_verified = (
                len(p) == 4 and self.orientation in (0, 90, 180, 270)
                and _u16(p) == self.orientation * 128
                and _u16(p, 2) == ((self.orientation + 90) % 360) * 128
            )
            self.inline_position_verified = self.baseline_position_verified = False
            if self.orientation not in (0, 90, 180, 270):
                _render_issue(page, "TEXT_ROTATION_APPROXIMATION", self.field_offset,
                              "This text orientation is not fully supported.")
            self.i = 0
            self.b = 0
        elif t == 0xDA:  # TRN
            info = self.fonts.get(self.font_id, FontInfo())
            # Prefer an MDR-declared L-unit size; else a point size decoded
            # from the coded-font name, scaled to the page resolution; else a
            # ~12pt default.
            size = (
                info.size
                or (round(info.size_pt * page.units_per_inch / 72)
                    if info.size_pt else 0)
                or max(page.units_per_inch // 6, 8)
            )
            verify_inline = self.try_inline_fonts and info.data_object_font
            if verify_inline and (not info.utf16_text or self.font_id in self.font_codepages):
                if not self.preview_inline_fonts:
                    _render_issue(page, "TRUETYPE_FONT_NOT_VERIFIED", self.field_offset,
                                  "The data-object font uses an unsupported source encoding.")
                    return
                self._preview_font_fallback(page)
                verify_inline = False
            coded = self.coded_raster_fonts.get(self.font_id)
            if not verify_inline and not info.utf16_text and coded is not None:
                self._emit_coded_raster(page, p, coded, size)
                return
            emb = self.embedded_text_fonts.get(self.font_id)
            if not verify_inline and not info.utf16_text and emb is not None:
                drawn = (
                    self._emit_embedded_outlines(page, p, emb, size, info.mcf_horizontal_ratio)
                    if emb.outline_glyphs
                    else self._emit_embedded_glyphs(page, p, emb, size)
                )
                if drawn:
                    return
                # Too few bytes resolved to embedded glyphs (e.g. a run that
                # is mostly punctuation an external code page can't bridge):
                # fall through and draw the whole run in a substitute font.
            # Default size is ~12pt in the page's own resolution (1440/inch
            # gives 240; FOP emits 240/inch where 12pt is just 40).
            cp = self.font_codepages.get(self.font_id, self.codepage)
            if info.utf16_text and (not info.data_object_font or self.font_id not in self.font_codepages):
                used_codec, n_sub = "utf-16-be", 0
                try:
                    decoded = p.decode(used_codec)
                except UnicodeDecodeError:
                    _render_issue(page, "TEXT_NOT_FULLY_RENDERED", self.field_offset,
                                  "A text run contains invalid UTF-16.")
                    return
                text = _strip_controls(decoded)
                n_stripped = len(decoded) - len(text)
                if info.cid_face is not None and decoded and not n_stripped:
                    if self._emit_inline_font(page, text, info, info.cid_face, cid=True):
                        return
                    unmapped = sorted({ord(char) for char in text if info.cid_face.cid_for_char(char) is None})
                    if unmapped:
                        codes = ", ".join(f"U+{code:04X}" for code in unmapped[:4])
                        if len(unmapped) > 4:
                            codes += ", …"
                        _render_issue(page, "CID_GLYPH_NOT_MAPPED", self.field_offset,
                                      f"The embedded AFP font has no glyph mapping for {codes}.")
                if verify_inline and decoded:
                    face = self.inline_fonts.get(info.inline_name)
                    if face is not None and not n_stripped and self._emit_inline_font(page, text, info, face):
                        return
                    if self.preview_inline_fonts:
                        self._preview_font_fallback(page)
                    else:
                        _render_issue(page, "TRUETYPE_FONT_NOT_VERIFIED", self.field_offset,
                                      "The inline TrueType glyphs or positioning could not be verified.")
                # The Unicode declaration makes these runs readable in preview.
                # Keep newly decoded runs out of strict PDF output until the
                # renderer can reconcile their shapes with the source font.
                if (info.data_object_font and not self.preview_inline_fonts and text
                        and not text.isascii() and text != _decode_trn(p, cp)):
                    _render_issue(page, "TRUETYPE_FONT_NOT_VERIFIED", self.field_offset,
                                  "The preview cannot verify the source TrueType font's glyphs and metrics.")
            else:
                text, n_stripped, used_codec, n_sub = _decode_trn_counted(p, cp)
            if n_stripped or n_sub:
                _render_issue(page, "TEXT_NOT_FULLY_RENDERED", self.field_offset,
                              "Some characters could not be decoded or displayed as requested.")
            if (
                self.wrap_width is not None
                and self.i > 0
                and self.i + len(text) * size * _CHAR_ADVANCE_RATIO
                > self.wrap_width
            ):
                self.i = 240
                self.b += int(size * 1.4)
            if text.strip():
                if len(page.texts) < MAX_RUNS_PER_PAGE:
                    # For 90°/270°: inline is the vertical axis and
                    # baseline is horizontal, so swap to page coords.
                    if self.orientation in (90, 270):
                        tx, ty = self.b, self.i
                    else:
                        tx, ty = self.i, self.b
                    notes = list(info.notes)
                    if n_stripped:
                        notes.append(FidelityNote(
                            "glyph",
                            f"{n_stripped} character(s) omitted — code "
                            f"point(s) the {used_codec} codec can't map "
                            f"(usually a producer-specific symbol)."))
                    # A run that is mostly EBCDIC substitute chars (X'3F') is
                    # one whose glyphs the producer had no AFP font for and
                    # dropped wholesale — e.g. a ZapfDingbats/Symbol specimen
                    # FOP couldn't map. Flag it so the blanks/placeholders are
                    # explained rather than read as real content.
                    nonspace = sum(1 for ch in text if ch != " ")
                    if n_sub >= 3 and nonspace and n_sub / nonspace > 0.5:
                        notes.append(FidelityNote(
                            "glyph",
                            f"{n_sub} glyph(s) the producer couldn't encode in "
                            f"the AFP code page (wrote substitute X'3F') — the "
                            f"original glyphs (e.g. symbol/dingbat font) are "
                            f"absent from this AFP, not just unrendered here."))
                    if (used_codec != "utf-16-be"
                            and self.font_id not in self.font_codepages):
                        notes.append(FidelityNote(
                            "codepage",
                            f"No code page declared for this font — text "
                            f"decoded with the fallback {used_codec}."))
                    # A run carries its SVI space width only when the
                    # producer set one and the run actually has spaces to
                    # widen; otherwise spaces use the substitute font default.
                    sw = self.space_increment if " " in text else None
                    page.texts.append(
                        TextRun(
                            x=tx,
                            y=ty,
                            text=text,
                            color=self.color,
                            font_id=self.font_id,
                            font_size=size,
                            font_family=info.family,
                            font_weight=info.weight,
                            orientation=self.orientation,
                            src=self.field_offset,
                            fit=not info.mcf_size_declared,
                            space_width=sw,
                            notes=notes,
                            horizontal_ratio=info.mcf_horizontal_ratio,
                            declared_size=info.mcf_size_declared,
                        )
                    )
                else:
                    page.truncated = True
            # Advance the pen: non-space glyphs by the flat estimate, spaces
            # by the SVI width when one is in effect (so a justified line's
            # later runs still land in the right place).
            n_space = text.count(" ")
            glyph_adv = (len(text) - n_space) * size * _CHAR_ADVANCE_RATIO * info.mcf_horizontal_ratio
            space_adv = n_space * (
                self.space_increment
                if self.space_increment is not None
                else size * _CHAR_ADVANCE_RATIO * info.mcf_horizontal_ratio
            )
            self.i += int(glyph_adv + space_adv)
            if text:
                self.inline_position_verified = False
        elif t in (0xE4, 0xE6) and len(p) >= 2:  # DIR / DBR
            if self.inline_fonts and self.orientation:
                _render_issue(page, "TEXT_ROTATION_APPROXIMATION", self.field_offset,
                              "A rotated text rule could not be positioned reliably.")
            self._add_rule(page, p, axis="I" if t == 0xE4 else "B")
        elif t != 0xF8:
            _render_issue(page, "PTOCA_PARTIAL", self.field_offset,
                          f"Text control 0x{t:02X} is unsupported or malformed; positioning or visibility may differ.")

    def _preview_font_fallback(self, page):
        code = "TRUETYPE_PREVIEW_APPROXIMATION"
        if not any(issue["code"] == code for issue in page.render_issues):
            _render_issue(page, code, self.field_offset,
                          "The original TrueType text could not be drawn reliably. "
                          "Preview may display a substitute font.")

    def _emit_inline_font(self, page, text, info, face, *, cid=False):
        if cid:
            vertical_size = round(info.size_pt * 20) if info.mcf_size_declared and info.size_pt else 0
            horizontal_size = vertical_size * info.mcf_horizontal_ratio
            units, get_glyph = face.units_per_em, face.svg_glyph
        else:
            vertical_size = info.size
            horizontal_size = info.horizontal_size or vertical_size
            units, get_glyph = face.units, face.glyph
        # Existing PTOCA handles rotations approximately. Only use its
        # coordinates here after explicit placement in supported I/B axes.
        if (not self.inline_position_verified or not self.baseline_position_verified
                or not self.inline_orientation_verified or not vertical_size or info.character_rotation
                or self.wrap_width is not None or not self._matches_page_geometry(page)):
            return False
        scale_y = vertical_size * page.units_per_inch / (1440 * units)
        scale_x = horizontal_size * page.units_per_inch / (1440 * units)
        dx = 0.0
        paths = []
        for char in text:
            if (unicodedata.category(char).startswith("M")
                    or unicodedata.bidirectional(char) in {"R", "AL", "AN"}):
                return False
            glyph = get_glyph(char)
            if glyph is None:
                return False
            shape, width = glyph
            if shape:
                paths.append((dx, shape))
            if char in {" ", "\N{NO-BREAK SPACE}"} and self.space_increment not in (None, 0x8000):
                if self.space_increment > 0x7FFF:
                    return False
                dx += self.space_increment
            else:
                dx += width * scale_x
        if paths:
            if len(page.texts) >= MAX_RUNS_PER_PAGE:
                page.truncated = True
                return True
            x, y = {
                0: (self.i, self.b),
                90: (page.width - self.b, self.i),
                180: (page.width - self.i, page.height - self.b),
                270: (self.b, page.height - self.i),
            }[self.orientation]
            page.texts.append(TextRun(x=x, y=y, text=text, color=self.color, font_id=self.font_id,
                                      font_size=round(scale_y * units), orientation=self.orientation,
                                      src=self.field_offset, fit=False, outlines=(scale_x, scale_y, paths),
                                      declared_size=True))
        self.i += round(dx)
        return True

    def _matches_page_geometry(self, page: Page) -> bool:
        # Scope exact placement to text and page coordinate spaces that match.
        if not self.inline_page_units_verified:
            return False
        if self.inline_text_geometry is None:
            return True
        field, data = self.inline_text_geometry
        units = page.units_per_inch * 10
        if data[:2] != bytes(2) or (_u16(data, 2), _u16(data, 4)) != (units, units):
            return False
        if field == 0xD3A69B and len(data) in (10, 12):  # PTD format 1
            return (_u16(data, 6), _u16(data, 8)) == (page.width, page.height)
        if field == 0xD3B19B and len(data) in (12, 14):  # PTD format 2 without initial conditions
            return (int.from_bytes(data[6:9], "big"), int.from_bytes(data[9:12], "big")) == (page.width, page.height)
        return False

    def _add_rule(self, page: Page, p: bytes, axis: str) -> None:
        if len(page.rules) >= MAX_RUNS_PER_PAGE:
            page.truncated = True
            return
        length = _s16(p)
        thickness = _s16(p, 2) if len(p) >= 4 else 20
        # Keep hairlines visible once scaled, but the floor must track the
        # page resolution: a fixed 10 is ~0.5pt at 1440/inch (fine) yet 3pt
        # at FOP's 240/inch (6x too thick). Round upi/144 to a ~0.5pt floor —
        # 2 units at 240/inch (solid, not faint) and 10 at 1440 (unchanged).
        min_thick = max(1, round(page.units_per_inch / 144))
        if 0 < abs(thickness) < min_thick:
            thickness = min_thick if thickness >= 0 else -min_thick
        page.rules.append(
            Rule(
                x=self.i,
                y=self.b,
                length=length,
                thickness=thickness,
                axis=axis,
                color=self.color,
                src=self.field_offset,
            )
        )

    def _embed_covers(
        self, data: bytes, emb: "_EmbeddedFont", glyphs: Dict[str, object]
    ) -> bool:
        """True if enough of ``data`` resolves to real embedded glyphs.

        Empty/blank runs count as covered (nothing to draw). Otherwise the
        fraction of bytes whose code-page GCGID has a glyph must reach
        ``_EMBED_COVERAGE_MIN``, else the caller draws a substitute instead.
        """
        if not data:
            return True
        mapped = sum(1 for byte in data if emb.cp_map.get(byte) in glyphs)
        return mapped / len(data) >= _EMBED_COVERAGE_MIN

    def _record_embedded_text(
        self, page: Page, data: bytes, emb: "_EmbeddedFont", x: int, y: int
    ) -> None:
        """Keep a run's decoded text for export when it is drawn as glyphs."""
        if not emb.codec:
            return
        try:
            text = data.decode(emb.codec, errors="replace")
        except LookupError:
            return
        if text.strip():
            page.text_layer.append(
                TextRun(x=x, y=y, text=text, font_id=self.font_id,
                        src=self.field_offset)
            )

    def _emit_coded_raster(
        self, page: Page, data: bytes, coded: _FixedCodedFont, size: int,
    ) -> None:
        """Render fixed FOCA pels, preserving DBCS pairs even when unmapped."""
        ox, oy, rot = self._oriented_origin()
        step = 2 if coded.double_byte else 1
        dx = 0.0
        warned_text = False
        if data and not coded.codec:
            page.coded_text_incomplete = True
        missing_note = FidelityNote("glyph", "Embedded coded font has an unmapped or incomplete character.")
        for pos in range(0, len(data), step):
            if len(page.images) + len(page.texts) >= MAX_RUNS_PER_PAGE:
                page.truncated = True
                break
            section_number = data[pos] if coded.double_byte else 0
            cp_pos = pos + step - 1
            cp = data[cp_pos] if cp_pos < len(data) else None
            section = coded.sections.get(section_number)
            if section is None and cp is not None and (section_number, cp) == coded.space_code:
                section = next(iter(coded.sections.values()), None)
            glyph = section.glyphs.get(cp) if section is not None else None
            if section is not None:
                font = section.font
                metric = page.units_per_inch / font.fixed_metrics_dpi
                if (section_number, cp) == section.space_code:
                    if self.space_increment is not None:
                        dx += self.space_increment
                        continue
                    if font.space_increment is not None:
                        dx += font.space_increment * metric
                        continue
                if glyph is not None:
                    pel = page.units_per_inch / (font.resolution or font.fixed_metrics_dpi)
                    notes = []
                    if not coded.codec and not warned_text:
                        notes.append(FidelityNote("codepage",
                            "Embedded glyphs are visible; Unicode text is unavailable for this font."))
                        warned_text = True
                    page.images.append(ImageRef(
                        x=ox + round(dx + glyph.a_space * metric),
                        y=oy - round(glyph.box_top * metric),
                        width=max(1, round(glyph.width * pel)),
                        height=max(1, round(glyph.height * pel)),
                        mime="image/png", data=glyph.png, recolor=self.color,
                        rotate=rot, notes=notes,
                    ))
                    dx += glyph.char_increment * metric
                    continue
            # A visible placeholder, never decode either half of a DBCS pair
            # with the document's single-byte fallback.
            page.coded_text_incomplete = True
            _render_issue(page, "GLYPH_NOT_RENDERED", self.field_offset,
                          "An embedded character shape is unavailable; a placeholder is shown.")
            x, y = ((ox, oy + round(dx)) if self.orientation in (90, 270)
                    else (ox + round(dx), oy))
            page.texts.append(TextRun(
                x=x, y=y, text="□", color=self.color, font_size=size,
                font_id=self.font_id, orientation=self.orientation,
                src=self.field_offset, fit=False, notes=[missing_note], preview_only=True,
            ))
            dx += size if coded.double_byte else max(1, size // 2)
        if coded.codec and len(page.text_layer) < MAX_RUNS_PER_PAGE and not page.truncated:
            text, _, _, _ = _decode_trn_counted(data, coded.codec)
            if text.strip():
                page.text_layer.append(TextRun(x=ox, y=oy, text=text,
                    font_id=self.font_id, src=self.field_offset))
        self.i += round(dx)

    def _emit_embedded_glyphs(
        self, page: Page, data: bytes, emb: "_EmbeddedFont", size: int
    ) -> bool:
        """Draw a TRN run with the file's own embedded raster glyphs.

        Each byte resolves through the code page to a GCGID and its glyph
        bitmap. Pattern pels map to page L-units by the font's resolution
        (``upi / pels-per-inch``); the inline pen advances by the glyph's
        FNI character increment (in 1000ths of an em) scaled by the em in
        L-units (``point_size/72 × upi``) — so spacing follows the real
        metrics, not the bitmap width. Falls back to the older box-height
        scaling when a font omits resolution/point-size. Returns False
        without drawing when the font is too small for crisp bitmaps or too
        few bytes resolve, so the caller can substitute the whole run.
        """
        # Small raster fonts look rough scaled down; by default only large
        # display fonts (titles/headings) render as bitmaps and the rest
        # substitute. With embed_small_fonts on, small fonts are drawn too —
        # anti-aliased (crisp=False) rather than nearest-neighbor, so the
        # downscaled 1-bit shapes don't read as blocky.
        small = emb.point_size < _EMBED_MIN_POINT_SIZE
        if small and not self.embed_small_fonts:
            return False
        crisp = not small
        if not self._embed_covers(data, emb, emb.glyphs):
            return False
        self._record_embedded_text(page, data, emb, self.i, self.b)
        # Lay the glyphs out in the run's local horizontal frame anchored at
        # the page-space origin, then rotate every glyph around that shared
        # origin for STO 90/180/270 — one rotation carries both the glyph
        # rotation and the inline direction. The origin swaps axes for
        # 90/270, matching the substitute-text path.
        ox, oy, rot = self._oriented_origin()
        upi = page.units_per_inch
        # Pattern pel → L-unit. With a known resolution the point-size
        # factors cancel to a plain upi/resolution ratio; otherwise fall
        # back to mapping the tallest glyph box to the run size.
        pel = (upi / emb.resolution) if emb.resolution else (
            size / (emb.ref_height or 1))
        # Em → L-unit, for the 1000/em character increments.
        em = round(emb.point_size / 72 * upi) if emb.point_size else size
        default_adv = max(1, round(0.5 * em))  # advance for an unmapped byte
        # Honor an STC/SEC text color on the 1-bit glyph bitmaps: a non-default
        # color recolors the ink (and drops the white box) at render time.
        # Black needs no recolor — the bitmap is already black-on-white.
        recolor = self.color if self.color and self.color != DEFAULT_COLOR else None
        lx = 0  # inline offset from the origin, along the local +x axis
        for byte in data:
            if len(page.images) >= MAX_RUNS_PER_PAGE:
                page.truncated = True
                break
            gcgid = emb.cp_map.get(byte)
            glyph = emb.glyphs.get(gcgid) if gcgid else None
            if glyph is None:
                lx += default_adv
                continue
            inc = getattr(glyph, "char_increment", 0)
            adv = round(inc / 1000 * em) if inc else default_adv
            png = getattr(glyph, "png", None)
            if png and glyph.height and glyph.width:
                w = max(1, round(glyph.width * pel))
                h = max(1, round(glyph.height * pel))
                # The glyph box bottom sits below the baseline by its FNI
                # baseline offset (1000/em), so descenders (g, p, q, y) drop
                # under the line instead of resting on it.
                drop = round(getattr(glyph, "baseline_offset", 0) / 1000 * em)
                page.images.append(
                    ImageRef(
                        x=ox + lx, y=oy - h + drop, width=w, height=h,
                        mime="image/png", data=png, crisp=crisp,
                        recolor=recolor, rotate=rot,
                    )
                )
            lx += max(adv, 1)
        self.i += lx
        return True

    def _emit_embedded_outlines(
        self, page: Page, data: bytes, emb: "_EmbeddedFont", size: int,
        horizontal_ratio: float = 1.0,
    ) -> bool:
        """Draw a TRN run with the file's own embedded outline glyphs.

        Each byte resolves through the code page to a GCGID and its outline
        (Type 1 or CFF). The whole run is emitted as one vector graphic: a
        single ``<path>`` of every glyph laid out in the font's design-unit
        space, then scaled so the em maps to the run's point size. Unlike
        the raster path, advances are exact — each glyph steps by its own
        design-unit advance width. Returns False without drawing when too
        few bytes resolve, so the caller can substitute.
        """
        if not self._embed_covers(data, emb, emb.outline_glyphs):
            return False
        self._record_embedded_text(page, data, emb, self.i, self.b)
        if len(page.graphics) >= MAX_RUNS_PER_PAGE:
            page.truncated = True
            return True
        em = emb.units_per_em or 1000
        ascent = round(0.90 * em)   # baseline depth from the box top
        box_h = round(1.20 * em)    # headroom for caps + descenders
        space = round(0.5 * em)     # advance for a byte with no glyph
        scale = size / em           # design units → L-units
        paths: List[str] = []
        x_design = 0.0
        for byte in data:
            gcgid = emb.cp_map.get(byte)
            glyph = emb.outline_glyphs.get(gcgid) if gcgid else None
            segments = getattr(glyph, "segments", None)
            if not segments:
                x_design += space
                continue
            paths.append(glyph_to_path_d(glyph, scale=1, ox=x_design, oy=ascent))
            x_design += getattr(glyph, "advance", 0) or space
        if paths:
            fill = self.color or DEFAULT_COLOR
            ox, oy, rot = self._oriented_origin()
            svg = f'<path d="{"".join(paths)}" fill="{fill}"/>'
            if horizontal_ratio != 1.0:
                svg = f'<g transform="scale({horizontal_ratio:.8g} 1)">{svg}</g>'
            page.graphics.append(
                VectorGraphic(
                    x=ox,
                    y=oy - round(ascent * scale),
                    width=max(1, round(x_design * scale * horizontal_ratio)),
                    height=max(1, round(box_h * scale)),
                    graphic=GocaGraphic(
                        svg=svg,
                        gps_w=max(1, round(x_design * horizontal_ratio)),
                        gps_h=box_h,
                    ),
                    rotate=rot,
                )
            )
        self.i += round(x_design * scale * horizontal_ratio)
        return True

    def _oriented_origin(self) -> tuple:
        """Page-space run origin and rotation for the current STO orientation.

        Returns ``(ox, oy, rot)`` where glyphs are laid out from ``(ox, oy)``
        along the local +x axis and ``rot`` is ``(angle, ox, oy)`` (or None at
        0°). For 90°/270° the inline axis is vertical, so the I/B scalars swap
        into page coordinates — the same convention as the substitute-text
        path, so embedded and substitute runs rotate identically.
        """
        o = self.orientation
        if o in (90, 270):
            ox, oy = self.b, self.i
        else:
            ox, oy = self.i, self.b
        return ox, oy, ((o, ox, oy) if o else None)


def _estimate_font_sizes(page: Page, known_fonts: Dict[int, FontInfo]) -> None:
    """Set each text run's font size from observed inter-run spacing.

    Fallback for fonts whose size was not declared by an MDR descriptor:
    most producers position every run with an explicit move, so the gap
    between two consecutive runs on the same baseline, divided by the
    first run's character count (+1 for the implied space), approximates
    that font's character width — and Latin text averages roughly half
    the point size.
    """
    sized = {fid for fid, info in known_fonts.items()
             if info.size or info.size_pt}
    # Clamp to ~4pt..60pt in the page's own resolution.
    lo = max(page.units_per_inch // 18, 4)
    hi = page.units_per_inch * 5 // 6

    # Primary estimate: baseline pitch. A font's consecutive baselines
    # are line-spaced at ~1.2x its point size, and column gaps can't
    # pollute the vertical axis the way they do horizontal gaps.
    baselines: dict = {}
    for r in page.texts:
        if not r.declared_size and r.font_id not in sized:
            baselines.setdefault(r.font_id, set()).add(r.y)
    pitch_est: dict = {}
    # The same font can be used in both a tightly spaced address and a
    # widely spaced table. A global median then makes the address overlap.
    # Use a repeated pitch in a single column when there is enough evidence;
    # retain the upstream median fallback for sparse or irregular layouts.
    from bisect import bisect_right
    columns: dict = {}
    for run in page.texts:
        if not run.declared_size and run.font_id not in sized and run.orientation == 0:
            columns.setdefault((run.font_id, run.x), set()).add(run.y)
    repeated: dict = {}
    for (fid, _x), positions in columns.items():
        ordered = sorted(positions)
        gaps = sorted(b - a for a, b in zip(ordered, ordered[1:])
                      if page.units_per_inch // 12 <= b - a <= page.units_per_inch // 2)
        for position, gap in enumerate(gaps):
            if bisect_right(gaps, gap + 4) - position >= 3:
                repeated.setdefault(fid, []).append(gap)
                break
    for fid, ys in baselines.items():
        ordered = sorted(ys)
        diffs = [
            b - a
            for a, b in zip(ordered, ordered[1:])
            if 0 < b - a <= page.units_per_inch // 2
        ]
        if diffs:
            diffs.sort()
            pitch = min(repeated[fid]) if fid in repeated else diffs[len(diffs) // 2]
            pitch_est[fid] = max(lo, min(hi, int(pitch / 1.2)))

    # Fallback for single-line fonts: horizontal gaps that imply a
    # plausible character width (~5pt-35pt; larger means column jump).
    min_char = page.units_per_inch / 30
    max_char = page.units_per_inch / 4
    samples: dict = {}
    for a, b in zip(page.texts, page.texts[1:]):
        if (
            a.y == b.y
            and b.x > a.x
            and a.text
            and a.font_id not in sized
            and not a.declared_size
            and a.font_id not in pitch_est
        ):
            per_char = (b.x - a.x) / (len(a.text) + 1)
            if min_char <= per_char <= max_char:
                samples.setdefault(a.font_id, []).append(per_char)

    for run in page.texts:
        if run.declared_size or run.font_id in sized:
            continue  # MDR declared an exact size; nothing approximated
        inferred = False
        if run.font_id in pitch_est:
            run.font_size = pitch_est[run.font_id]
            inferred = True
        else:
            widths = samples.get(run.font_id)
            if widths:
                widths.sort()
                median = widths[len(widths) // 2]
                run.font_size = max(lo, min(hi, int(median / 0.52)))
                inferred = True
        # Fidelity: the producer didn't declare this font's point size.
        pt = round(run.font_size / page.units_per_inch * 72)
        if inferred:
            msg = (f"Point size not declared — estimated ≈{pt}pt from "
                   f"the producer's line spacing.")
        else:
            msg = (f"Point size not declared and not inferable (single "
                   f"line) — using a default of ≈{pt}pt.")
        if not any(n.msg == msg for n in run.notes):
            run.notes.append(FidelityNote("font", msg))


def _annotate_image_notes(pages: List[Page]) -> None:
    """Note images rendered through an optical/scaling approximation."""
    for page in pages:
        for img in page.images:
            if img.bands and not any(n.cat == "image" for n in img.notes):
                img.notes.append(FidelityNote(
                    "image",
                    "CMYK image composited from 4 ink planes via SVG "
                    "filters + multiply blend — on-screen colours are an "
                    "optical approximation of the printed inks."))


_IMAGE_MAGICS = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG", "image/png"),
    (b"GIF8", "image/gif"),
)


def _sniff_image(data: bytes) -> Optional[str]:
    """Return the MIME type if the bytes look like a known raster format."""
    for magic, mime in _IMAGE_MAGICS:
        if data.startswith(magic):
            return mime
    return None


@dataclass
class _ImageObject:
    """A decoded BIM...EIM image object, ready to place or page."""

    mime: str
    blob: bytes
    upi: int  # object-area units per inch, from its OBD (or image dpi)
    width: int  # object-area size in those units
    height: int
    x: int = 0  # OBP offsets, in the including page's units
    y: int = 0
    bands: Optional[List[bytes]] = None  # CMYK plane JPEGs


def _parse_obd(data: bytes) -> Tuple[Optional[int], int, int]:
    """Return (units_per_inch, width, height) from OBD triplets.

    0x4B (Measurement Units) gives units per unit base (00 = 10 inches);
    0x4C (Object Area Size) gives the extent in those units.
    """
    upi: Optional[int] = None
    width = height = 0
    for tid, tdata in iter_triplets(data):
        if tid == 0x4B and len(tdata) >= 4:
            upi = _u16(tdata, 2) // 10 or None
        elif tid == 0x4C and len(tdata) >= 7:
            width = int.from_bytes(tdata[1:4], "big")
            height = int.from_bytes(tdata[4:7], "big")
    return upi, width, height


def _parse_obp(data: bytes) -> Tuple[int, int]:
    """Return the object area's (x, y) origin from an OBP field."""
    # OAPosID(1) RGLength(1) XoaOSet(3) YoaOSet(3) ...
    if len(data) < 8:
        return 0, 0
    x = int.from_bytes(data[2:5], "big", signed=True)
    y = int.from_bytes(data[5:8], "big", signed=True)
    return x, y


def _axis_aligned_object(obp: Optional[bytes]) -> bool:
    # Page/overlay coordinates, with zero content origin and upright axes.
    return (obp is not None and len(obp) == 24 and obp[:2] == b"\x01\x17"
            and obp[8:23] == bytes.fromhex("00002d000000000000000000002d00")
            and obp[23] in (0, 1))


def _image_area_fill(obd, obp, descriptor, mapping, page_upi) -> Optional[VectorGraphic]:
    """Render a complete OEG that paints an RGB background without IPD."""
    if (obd is None or descriptor is None or len(descriptor) != 9
            or mapping != b"\x00\x05\x03\x04\x10" or not _axis_aligned_object(obp)):
        return None
    triplets = list(iter_triplets(obd))
    if [kind for kind, _ in triplets] != [0x43, 0x4B, 0x4C, 0x4E]:
        return None
    _, units, extent, color = (value for _, value in triplets)
    if (len(units) != 6 or units[:2] != bytes(2) or len(extent) != 7
            or len(color) != 13 or color[:10] != bytes.fromhex("00010000000008080800")):
        return None
    dpi = _u16(units, 2)
    if (not dpi or _u16(units, 4) != dpi or descriptor[:5] != b"\x00" + units[2:]):
        return None
    _, w, h = _parse_obd(obd)
    if not w or not h or (_u16(descriptor, 5), _u16(descriptor, 7)) != (w, h):
        return None
    x, y = _parse_obp(obp)
    scale = page_upi * 10 / dpi
    path = f'<rect x="0" y="0" width="1" height="1" fill="#{color[10:].hex()}"/>'
    return VectorGraphic(x, y, w * scale, h * scale, GocaGraphic(path, 1, 1), view_box=(0, 0, 1, 1))


_IM_FIELDS = {0xD3A67B, 0xD3A77B, 0xD3AC7B, 0xD3EE7B, 0xD3A97B}


def _finish_image_object(
    ipd: bytes, obd: Optional[bytes], obp: Optional[bytes], *, issues=None
) -> Optional[_ImageObject]:
    """Decode a completed BIM...EIM capture into a placeable object."""
    segment = parse_image_segment(ipd)
    if segment is None:
        if issues is not None:
            issues.append("The image stream is empty, malformed or has no supported content.")
        return None
    if issues is not None:
        issues.extend(segment.parse_issues)
    bands: Optional[List[bytes]] = None
    blob = image_blob(segment)
    if blob is not None:
        mime, payload = blob
    else:
        bands = cmyk_jpeg_bands(segment)
        if bands is None:
            if issues is not None:
                issues.append(f"Image encoding 0x{segment.compression:02X}, {segment.bits} bits per element, could not be decoded safely.")
            logger.info(
                "skipping IOCA image: compression 0x%02X, %d bits/IDE "
                "not decoded",
                segment.compression,
                segment.bits,
            )
            return None
        mime, payload = "image/jpeg", b""
    upi, width, height = _parse_obd(obd) if obd else (None, 0, 0)
    if width <= 0 or height <= 0:
        # No usable object area: fall back to the pixel grid at the
        # image's own resolution (0x94 resolution is per 10 inches).
        upi = segment.hres // 10 or None
        width, height = segment.width, segment.height
    if width <= 0 or height <= 0:
        if issues is not None:
            issues.append("The image has no usable declared dimensions.")
        return None
    x, y = _parse_obp(obp) if obp else (0, 0)
    return _ImageObject(
        mime=mime, blob=payload, upi=upi or 1440, width=width,
        height=height, x=x, y=y, bands=bands,
    )


def _scale(value: int, from_upi: int, to_upi: int) -> int:
    return value * to_upi // from_upi if from_upi else value


def _parse_iob(
    data: bytes,
    resources: Dict[str, List[bytes]],
    images: Dict[str, _ImageObject],
    page_upi: int,
) -> Optional[ImageRef]:
    """Build an ImageRef from an IOB (Include Object) field, if renderable.

    IOB layout: name(8) reserved(1) ObjType(1) XoaOset(3) YoaOset(3)
    orientation(4) XocaOset(3) YocaOset(3) RefCSys(1), then triplets —
    0x4C (Object Area Size) carries the placed extent in the units of
    0x4B (Measurement Units), defaulting to the page's own units. The
    name resolves an object-container resource (raster bytes sniffed
    from OCD data) or a decoded IOCA image object.
    """
    if len(data) < 27:
        return None
    try:
        name = data[:8].decode("cp500").strip()
    except UnicodeDecodeError:
        return None
    x = int.from_bytes(data[10:13], "big", signed=True)
    y = int.from_bytes(data[13:16], "big", signed=True)
    upi: Optional[int] = None
    width = height = 0
    for tid, tdata in iter_triplets(data[27:]):
        if tid == 0x4C and len(tdata) >= 7:  # Object Area Size
            width = int.from_bytes(tdata[1:4], "big")
            height = int.from_bytes(tdata[4:7], "big")
        elif tid == 0x4B and len(tdata) >= 4:  # Measurement Units
            upi = _u16(tdata, 2) // 10 or None

    bands: Optional[List[bytes]] = None
    chunks = resources.get(name)
    if chunks is not None:
        # Assemble only referenced containers, once per version of the
        # resource. Earlier ImageRefs keep their immutable bytes if a later
        # container appends more data under the same name.
        if len(chunks) > 1:
            chunks[:] = [b"".join(chunks)]
        blob = chunks[0]
        mime = _sniff_image(blob)
        if mime is None:
            return None
    else:
        obj = images.get(name)
        if obj is None:
            return None
        mime, blob, bands = obj.mime, obj.blob, obj.bands
        if width <= 0 or height <= 0:  # fall back to the object's OBD
            upi, width, height = obj.upi, obj.width, obj.height
    if width <= 0 or height <= 0:
        return None
    return ImageRef(
        x=x,
        y=y,
        width=_scale(width, upi or page_upi, page_upi),
        height=_scale(height, upi or page_upi, page_upi),
        mime=mime,
        data=blob,
        bands=bands,
    )


def _parse_pgd(data: bytes) -> Tuple[int, int, int]:
    """Return (width, height, units_per_inch) from PGD field data."""
    # XpgBase(1) YpgBase(1) XpgUnits(2) YpgUnits(2) XpgSize(3) YpgSize(3)
    units = _u16(data, 2)
    width = int.from_bytes(data[6:9], "big")
    height = int.from_bytes(data[9:12], "big")
    # Unit base 00 = per 10 inches. A declared value below 10 would floor to
    # 0 units/inch and divide-by-zero downstream; treat it as absent.
    units_per_inch = units // 10 if units >= 10 else 1440
    return width, height, units_per_inch


def _scan_code_pages(
    fields: List[StructuredField], *, fixed_spaces: Optional[Dict[str, tuple]] = None,
) -> Dict[str, Dict[int, str]]:
    """Map each embedded code page (BCP...ECP) to its code-point → GCGID."""
    out: Dict[str, Dict[int, str]] = {}
    name: Optional[str] = None
    cpi = b""
    cpc = b""
    for f in fields:
        if f.sf_id == 0xD3A887:  # BCP
            name = (f.token_name or "").strip()
            cpi = b""
            cpc = b""
        elif name and f.sf_id == 0xD3A787:  # CPC
            cpc = f.data
        elif name and f.sf_id == 0xD38C87:  # CPI
            cpi += f.data
        elif f.sf_id == 0xD3A987:  # ECP
            if name and cpi:
                out[name] = parse_code_page(cpi)
                if fixed_spaces is not None:
                    if len(cpc) >= 12 and cpc[9] == 10 and len(cpi) % 10 == 0:
                        fixed_spaces[name] = (cpc[10], cpc[11])
                    else:
                        fixed_spaces.pop(name, None)
            name, cpi = None, b""
    return out


def _render_issue(page, code, offset, message):
    if page is None:
        return
    item = {"code": code, "offset": offset, "message": message}
    if item in page.render_issues:
        return
    if len(page.render_issues) < 127:
        page.render_issues.append(item)
    elif not any(issue["code"] == "ADDITIONAL_RENDER_ISSUES" for issue in page.render_issues):
        page.render_issues.append({"code": "ADDITIONAL_RENDER_ISSUES", "offset": offset,
                                  "message": "Additional display issues exceed the diagnostic limit; inspect the source."})


def extract_pages(
    fields: List[StructuredField], codepage: str = "cp500",
    embed_small_fonts: bool = False,
    *, font_resource_cache: Optional[dict] = None, inline_fonts: Optional[dict] = None,
    preview_inline_fonts: bool = False, goca_device_dpi: Optional[int] = None,
) -> List[Page]:
    """Walk a parsed document and build a rough page model per BPG...EPG.

    PTX fields outside any page bracket (some synthetic files put text
    directly under BDT) are collected onto one implicit page, appended
    after the bracketed pages and grown to fit its content.

    IOCA image objects (BIM...EIM) are decoded wherever they appear:
    inline in a page they are placed by their own OBP/OBD, in a
    resource group or page segment they are registered by name for IOB
    inclusion, and in a document with no pages at all (standalone
    object files) each becomes its own page-sized view.
    """
    pages: List[Page] = []
    current: Optional[Page] = None
    state: Optional[_TextState] = None
    implicit: Optional[Page] = None
    implicit_state: Optional[_TextState] = None
    pgd_default: Optional[Tuple[int, int, int]] = None
    fonts: Dict[int, FontInfo] = {}
    named_mcf_fonts = set()
    font_codepages: Dict[int, str] = {}
    # Embedded font resources, for drawing text in the file's own raster
    # glyphs: code pages (name → code-point→GCGID) and character sets
    # (name → GCGID→glyph). Pre-scanned so they are ready when an MCF maps
    # a local id to them. embedded_text_fonts is filled by the MCF handler
    # and shared by reference with each _TextState.
    # Only these fields affect the three resource scans. A caller may reuse
    # one entry within an unchanged source; per-page font bindings stay local.
    key = (tuple(f.offset for f in fields if f.sf_id & 0xFF in (0x87, 0x89, 0x8A, 0xCE))
           if font_resource_cache is not None else None)
    if font_resource_cache is not None and font_resource_cache.get("key") == key:
        fixed_spaces, code_pages, coded_objects, _parsed_fonts = font_resource_cache["resources"]
    else:
        fixed_spaces: Dict[str, tuple] = {}
        code_pages = _scan_code_pages(fields, fixed_spaces=fixed_spaces)
        coded_objects = scan_coded_fonts(fields)
        _parsed_fonts = parse_fonts(fields)
        if font_resource_cache is not None:
            font_resource_cache.update(key=key, resources=(fixed_spaces, code_pages, coded_objects, _parsed_fonts))
    char_set_glyphs = {
        font.name: {g.gcgid: g for g in font.glyphs}
        for font in _parsed_fonts
        if font.glyphs and font.name
    }
    fixed_fonts = {font.name: font for font in _parsed_fonts if font.fixed_metrics_dpi}
    coded_raster_fonts: Dict[int, _FixedCodedFont] = {}
    coded_cache: Dict[str, _FixedCodedFont] = {}
    # Raster char-set metrics (resolution dpi, point size) for sizing and
    # advancing the embedded bitmap glyphs at their true scale.
    char_set_metrics = {
        font.name: (font.resolution, font.point_size)
        for font in _parsed_fonts
        if font.glyphs and font.name
    }
    # Outline (Type 1 / CFF) character sets: GCGID → outline glyph + the
    # font's design-unit em, for drawing document text as real glyph paths.
    char_set_outlines = {
        font.name: (font.outline_glyphs, font.units_per_em)
        for font in _parsed_fonts
        if font.outline_glyphs and font.name
    }
    char_set_cid_faces = {font.name: font.cid_face for font in _parsed_fonts if font.cid_face and font.name}
    # Even when a char set's glyphs can't be drawn (its code page is
    # external), its typeface tells us a better substitute font than Arial.
    char_set_typefaces = {
        font.name: font.typeface
        for font in _parsed_fonts
        if font.name and font.typeface
    }
    embedded_text_fonts: Dict[int, _EmbeddedFont] = {}
    resources: Dict[str, List[bytes]] = {}
    container: Optional[str] = None
    image_resources: Dict[str, _ImageObject] = {}
    loose_images: List[_ImageObject] = []
    resource_name: Optional[str] = None  # enclosing BRS or BPS token
    page_segments: Dict[str, Optional[Page]] = {}
    segment_name: Optional[str] = None
    captures = []
    overlays: Dict[str, Optional[Page]] = {}  # Canonical names, None on collision
    overlay_aliases: Dict[str, Optional[Page]] = {}
    mpo_map: Dict[int, str] = {}  # MPO: overlay local id -> name, for IPO-by-id
    in_overlay = False
    in_aeg = False
    overlay_name: Optional[Tuple[str, str]] = None
    in_image = False
    image_ipd = bytearray()
    image_obd: Optional[bytes] = None
    image_obp: Optional[bytes] = None
    image_name: Optional[str] = None
    in_barcode = False
    barcode_bdd = b""
    barcode_bdas: List[bytes] = []
    in_graphic = False
    graphic_gdd = b""
    graphic_gads: List[bytes] = []
    graphic_mapping = 0
    legacy_im: Optional[Dict[int, bytes]] = None
    object_starts = {}
    document_issues = Page()
    known_extra_fields = {0xD3B15F, 0xD3A88A, 0xD3A78A, 0xD38C8A, 0xD3A98A,
                          0xD3A8C5, 0xD3A6C5, 0xD3B1DF, 0xD3A9C5}

    for f in fields:
        if f.sf_id == 0xD3A9AF:
            while captures:
                abandoned = current
                current, state, in_overlay, overlay_name, segment_name, _ = captures.pop()
                target = current if current is not None else document_issues
                if abandoned is not None:
                    for issue in abandoned.render_issues:
                        _render_issue(target, issue["code"], issue["offset"], issue["message"])
                _render_issue(target, "UNCLOSED_RESOURCE", f.offset,
                              "A resource definition was not closed before the page ended; its content is unverified.")
        owner = current if current is not None else document_issues
        if f.sf_id == 0xD3A8C9:  # BAG
            in_aeg = True
        elif f.sf_id in (0xD3A9C9, 0xD3A8AF, 0xD3A9AF, 0xD3A8DF, 0xD3A9DF):
            in_aeg = False
        legacy_ctc = (f.sf_id == 0xD3A79B and in_aeg
                      and f.data == b"\x00" * 8 + b"\x2d\x00")
        legacy_image_field = f.sf_id == 0xD3A87B or (legacy_im is not None and f.sf_id in _IM_FIELDS)
        if (f.sf_id not in SF_NAMES and f.sf_id not in known_extra_fields
                and not legacy_ctc and not legacy_image_field and not (in_graphic and f.sf_id == 0xD3ABBB)):
            _render_issue(owner, "UNKNOWN_STRUCTURED_FIELD", f.offset,
                          f"Structured field 0x{f.sf_id:06X} is not recognized; its effect on display is unverified.")
        if f.flags:
            _render_issue(owner, "FIELD_FLAGS_UNVERIFIED", f.offset,
                          "Structured-field flags/extensions are not fully interpreted by the preview.")
        if f.sf_id == 0xD3A6AF and len(f.data) < 12:
            _render_issue(owner, "MALFORMED_DESCRIPTOR", f.offset, "A page descriptor is truncated.")
        if f.sf_id in (0xD3A9AF, 0xD3A95F, 0xD3A9DF):
            for kind, start in object_starts.items():
                _render_issue(owner, "UNCLOSED_OBJECT", start,
                              f"A {kind} object was not completed; its content may be missing.")
            object_starts.clear()
            in_image = in_graphic = in_barcode = False
            legacy_im = None
        if f.sf_id in (0xD3A8FB, 0xD3A8BB, 0xD3A8EB, 0xD3A87B) and object_starts:
            for kind, start in object_starts.items():
                _render_issue(owner, "UNCLOSED_OBJECT", start,
                              f"A {kind} object was interrupted by another object.")
            object_starts.clear()
            in_image = in_graphic = in_barcode = False
            legacy_im = None
        if legacy_im is not None and (f.sf_id not in _IM_FIELDS or f.flags):
            legacy_im_valid = False
        if f.sf_id == 0xD3A892:  # BOC opens an object container resource
            container = f.token_name
        elif f.sf_id == 0xD3A992:  # EOC
            container = None
        elif f.sf_id == 0xD3EE92 and container:  # OCD carries its bytes
            # Repeated bytes concatenation copies the whole prefix for every
            # field, even for resources that the requested page never uses.
            resources.setdefault(container, []).append(f.data)
        elif f.sf_id == 0xD3A8CE:  # BRS
            resource_name = f.token_name
        elif f.sf_id == 0xD3A85F:  # BPS can inherit its enclosing BRS name
            captures.append((current, state, in_overlay, overlay_name, segment_name, "segment"))
            segment_name = (f.token_name or "").strip() or resource_name
            current = Page()
            parent = captures[-1][0]
            if parent is not None:
                current.width, current.height, current.units_per_inch = parent.width, parent.height, parent.units_per_inch
            elif pgd_default:
                current.width, current.height, current.units_per_inch = pgd_default
            state = _TextState(fonts, codepage, font_codepages, embedded_text_fonts,
                               embed_small_fonts, coded_raster_fonts, inline_fonts, preview_inline_fonts)
        elif f.sf_id == 0xD3A95F:  # EPS
            if captures and captures[-1][-1] == "segment":
                if segment_name and current is not None:
                    _estimate_font_sizes(current, fonts)
                    page_segments[segment_name] = None if segment_name in page_segments else current
                current, state, in_overlay, overlay_name, segment_name, _ = captures.pop()
        elif f.sf_id == 0xD3A9CE:  # ERS
            resource_name = None
        elif f.sf_id == 0xD3A87B:  # BII starts a legacy IM raster
            object_starts["legacy IM image"] = f.offset
            legacy_im = {}
            legacy_im_name = f.data
            legacy_im_raster = bytearray()
            legacy_im_valid = current is not None and not f.flags and len(f.data) in (0, 8)
        elif legacy_im is not None and f.sf_id == 0xD3A97B:
            object_starts.pop("legacy IM image", None)
            image = None
            if legacy_im_valid and (not f.data or f.data == legacy_im_name):
                image = decode_im_image(legacy_im.get(0xD3A77B, b""), legacy_im.get(0xD3A67B, b""),
                                        bytes(legacy_im_raster), page_units_per_inch=current.units_per_inch,
                                        cell=legacy_im.get(0xD3AC7B))
            if image is None:
                _render_issue(owner, "IMAGE_NOT_RENDERED", f.offset,
                              "The legacy IM image structure or raster could not be verified.")
            else:
                current.images.append(ImageRef(image.x, image.y, image.width, image.height,
                                               "image/png", image.png, crisp=True))
            legacy_im = None
        elif legacy_im is not None and f.sf_id in _IM_FIELDS:
            if f.sf_id == 0xD3EE7B:  # IRD can span multiple consecutive fields
                if len(legacy_im_raster) + len(f.data) > (MAX_IM_PIXELS + 7) // 8:
                    legacy_im_valid = False
                elif legacy_im_valid:
                    legacy_im_raster.extend(f.data)
            elif (f.sf_id in legacy_im or legacy_im_raster
                  or f.sf_id != (0xD3A77B, 0xD3A67B, 0xD3AC7B)[len(legacy_im)]):
                legacy_im_valid = False
            else:
                legacy_im[f.sf_id] = f.data
        elif f.sf_id == 0xD3A8FB:  # BIM starts an image object capture
            object_starts["image"] = f.offset
            in_image = True
            image_ipd = bytearray()
            image_obd = image_obp = None
            image_descriptor = image_mapping = None
            image_had_ipd = False
            image_name = f.token_name
        elif f.sf_id == 0xD3A9FB and in_image:  # EIM completes it
            object_starts.pop("image", None)
            in_image = False
            if not image_had_ipd and current is not None:
                fill = _image_area_fill(image_obd, image_obp, image_descriptor, image_mapping,
                                        current.units_per_inch)
                if fill is not None:
                    current.graphics.append(fill)
                    continue
            decode_issues = []
            obj = _finish_image_object(bytes(image_ipd), image_obd, image_obp, issues=decode_issues)
            if obj is None:
                message = " ".join(decode_issues) or "An image could not be decoded or placed."
                _render_issue(owner, "IMAGE_NOT_RENDERED", f.offset, message)
            else:
                for message in decode_issues:
                    _render_issue(owner, "IMAGE_DATA_PARTIAL", f.offset, message)
            if obj is not None:
                if current is not None:  # inline: place on the page now
                    current.images.append(
                        ImageRef(
                            x=obj.x,
                            y=obj.y,
                            width=_scale(
                                obj.width, obj.upi, current.units_per_inch
                            ),
                            height=_scale(
                                obj.height, obj.upi, current.units_per_inch
                            ),
                            mime=obj.mime,
                            data=obj.blob,
                            bands=obj.bands,
                        )
                    )
                else:
                    for key in (image_name, resource_name):
                        if key:
                            image_resources.setdefault(key, obj)
                    loose_images.append(obj)
        elif (in_image or in_barcode or in_graphic) and f.sf_id == 0xD3A66B:  # OBD
            image_obd = f.data
        elif (in_image or in_barcode or in_graphic) and f.sf_id == 0xD3AC6B:  # OBP
            image_obp = f.data
        elif in_image and f.sf_id == 0xD3EEFB:  # IPD: IOCA segment bytes
            image_had_ipd = True
            image_ipd += f.data
        elif in_image and f.sf_id == 0xD3A6FB:  # IDD
            image_descriptor = f.data
        elif in_image and f.sf_id == 0xD3ABFB:  # MIO
            image_mapping = f.data
        elif f.sf_id == 0xD3A8EB:  # BBC starts a bar code object
            object_starts["barcode"] = f.offset
            in_barcode = True
            barcode_bdd = b""
            barcode_bdas = []
            image_obd = image_obp = None
        elif in_barcode and f.sf_id == 0xD3A6EB:  # BDD: symbol descriptor
            barcode_bdd = f.data
        elif in_barcode and f.sf_id == 0xD3EEEB:  # BDA: one symbol each
            barcode_bdas.append(f.data)
        elif f.sf_id == 0xD3A9EB and in_barcode:  # EBC completes it
            object_starts.pop("barcode", None)
            in_barcode = False
            if current is not None:
                if not barcode_bdas:
                    _render_issue(current, "BARCODE_NOT_RENDERED", f.offset,
                                  "A barcode object contains no readable symbol data.")
                ox, oy = _parse_obp(image_obp) if image_obp else (0, 0)
                upi = current.units_per_inch
                for bda in barcode_bdas:
                    bar = parse_barcode(barcode_bdd, bda)
                    generated = barcode_png(bar) if bar else None
                    if generated is None:
                        if not (bda and bda[0] & 0x04):
                            _render_issue(current, "BARCODE_NOT_RENDERED", f.offset,
                                          "A barcode uses an unsupported symbology, options or invalid data.")
                        continue
                    png, modules = generated
                    side = round(modules * bar.module_mils * upi / 1000)
                    current.images.append(
                        ImageRef(
                            x=ox + _scale(bar.x, bar.upi, upi),
                            y=oy + _scale(bar.y, bar.upi, upi),
                            width=side,
                            height=side,
                            mime="image/png",
                            data=png,
                            crisp=True,
                        )
                    )
        elif f.sf_id == 0xD3A8BB:  # BGR starts a graphics object
            object_starts["graphic"] = f.offset
            in_graphic = True
            graphic_gdd = b""
            graphic_gads = []
            graphic_mapping = 0
            image_obd = image_obp = None
        elif in_graphic and f.sf_id == 0xD3ABBB:  # MGO: mapping option triplet
            if (not graphic_mapping and len(f.data) == 5
                    and f.data[:4] == b"\x00\x05\x03\x04" and f.data[4] in (0x10, 0x20)):
                graphic_mapping = f.data[4]
            else:
                _render_issue(current, "GRAPHIC_MAPPING_UNVERIFIED", f.offset,
                              "A graphics object has an unsupported or repeated mapping option.")
        elif in_graphic and f.sf_id == 0xD3A6BB:  # GDD: graphics descriptor
            graphic_gdd = f.data
        elif in_graphic and f.sf_id == 0xD3EEBB:  # GAD: drawing order stream
            graphic_gads.append(f.data)
        elif f.sf_id == 0xD3A9BB and in_graphic:  # EGR completes it
            object_starts.pop("graphic", None)
            in_graphic = False
            if current is not None:
                goca_issues = []
                ox, oy = _parse_obp(image_obp) if image_obp else (0, 0)
                obd = _parse_obd(image_obd) if image_obd else (None, 0, 0)
                upi = current.units_per_inch
                ow = _scale(obd[1], obd[0] or upi, upi)
                oh = _scale(obd[2], obd[0] or upi, upi)
                graphic_scale = 1.0
                view_box = None
                if graphic_mapping and ow > 0 and oh > 0:
                    window = parse_gdd(graphic_gdd)
                    if window is not None:
                        gps_upi, left, right, bottom, top = window
                        if graphic_mapping == 0x20 and right > left and top > bottom:
                            # SVG's default xMidYMid meet implements Scale to Fit.
                            graphic_scale = gps_upi / upi * min(ow / (right - left), oh / (top - bottom))
                        elif (graphic_mapping == 0x10 and obd[0] and gps_upi > 0
                              and _axis_aligned_object(image_obp)):
                            # Axis-aligned Position and Trim with zero content offset.
                            # Keep native GPS scale and clip at the object area.
                            view_box = (0, 0, obd[1] * gps_upi / obd[0], obd[2] * gps_upi / obd[0])
                if graphic_mapping == 0x10 and view_box is None:
                    _render_issue(current, "GRAPHIC_MAPPING_UNVERIFIED", f.offset,
                                  "The graphic's Position and Trim geometry could not be verified.")
                goca = draw_goca(graphic_gdd, b"".join(graphic_gads), issues=goca_issues,
                                 image_device_dpi=goca_device_dpi,
                                 graphic_scale=(graphic_scale, graphic_scale))
                for message in goca_issues:
                    _render_issue(current, "GOCA_PARTIAL", f.offset, message)
                if goca is not None:
                    if (ow <= 0 or oh <= 0) and goca.units_per_inch > 0 and not graphic_mapping:
                        ow = round(goca.gps_w * upi / goca.units_per_inch)
                        oh = round(goca.gps_h * upi / goca.units_per_inch)
                    if ow > 0 and oh > 0:
                        current.graphics.append(
                            VectorGraphic(x=ox, y=oy, width=ow, height=oh, graphic=goca, view_box=view_box)
                        )
                    else:
                        _render_issue(current, "GRAPHIC_NOT_RENDERED", f.offset,
                                      "A vector graphic has no usable declared display size.")
                else:
                    _render_issue(current, "GRAPHIC_NOT_RENDERED", f.offset, "A vector graphic could not be decoded.")
        elif f.sf_id == 0xD3AFC3 and current is not None:  # IOB places one
            image = _parse_iob(
                f.data, resources, image_resources, current.units_per_inch
            )
            if image is not None:
                current.images.append(image)
            else:
                _render_issue(current, "OBJECT_NOT_RENDERED", f.offset,
                              "An included object is missing or cannot be rendered.")
        elif f.sf_id == 0xD3AF5F and current is not None and len(f.data) < 14:
            _render_issue(current, "MALFORMED_INCLUDE", f.offset, "An Include Page Segment field is truncated.")
        elif f.sf_id == 0xD3AF5F and current is not None:  # IPS
            name = f.data[:8].decode("cp500").strip()
            x = int.from_bytes(f.data[8:11], "big", signed=True)
            y = int.from_bytes(f.data[11:14], "big", signed=True)
            resource = page_segments.get(name)
            if in_overlay and captures and captures[-1][-1] == "overlay":
                # An overlay can reference a segment defined later in the
                # resource group. Evaluate it when the overlay is invoked.
                if len(current.deferred_segments) >= MAX_RUNS_PER_PAGE:
                    current.truncated = True
                else:
                    current.deferred_segments.append((name, x, y, f.offset, _placement_positions(current)))
            elif resource is not None:
                _compose_page(current, resource, x, y)
            else:
                _render_issue(current, "MISSING_PAGE_SEGMENT", f.offset,
                              "An included page segment has no supported embedded definition.")
        elif f.sf_id == 0xD3ABD8:  # MPO: map overlay local id -> name
            mpo_map.update(_parse_mpo(f.data))
        elif f.sf_id == 0xD3AFD8 and current is not None:  # IPO: place overlay
            if len(f.data) < 14:
                _render_issue(current, "MALFORMED_INCLUDE", f.offset, "An Include Page Overlay field is truncated.")
            elif _resolve_overlay(f.data, overlays, mpo_map, overlay_aliases) is None:
                _render_issue(current, "MISSING_OVERLAY", f.offset,
                              "An included overlay has no supported embedded definition.")
            if len(f.data) >= 14:
                _include_overlay(current, overlays, mpo_map, f.data, overlay_aliases, page_segments)
        elif f.sf_id == 0xD3A8DF:  # BMO: capture an overlay like a page
            captures.append((current, state, in_overlay, overlay_name, segment_name, "overlay"))
            current = Page()
            parent = captures[-1][0]
            if parent is not None:
                current.width, current.height, current.units_per_inch = parent.width, parent.height, parent.units_per_inch
            elif pgd_default:
                current.width, current.height, current.units_per_inch = pgd_default
            state = _TextState(fonts, codepage, font_codepages, embedded_text_fonts,
                               embed_small_fonts, coded_raster_fonts, inline_fonts, preview_inline_fonts)
            in_overlay = True
            inner = f.token_name or ""
            overlay_name = (resource_name or inner, inner)
        elif f.sf_id == 0xD3A9DF:  # EMO: store the captured overlay by name
            if current is not None and in_overlay:
                _estimate_font_sizes(current, fonts)
                if overlay_name:
                    outer, inner = overlay_name
                    if outer:
                        overlays[outer] = None if outer in overlays else current
                    if inner and inner != outer:
                        overlay_aliases[inner] = None if inner in overlay_aliases else current
            if captures and captures[-1][-1] == "overlay":
                current, state, in_overlay, overlay_name, segment_name, _ = captures.pop()
            else:
                current, state, in_overlay, overlay_name = None, None, False, None
        elif f.sf_id == 0xD3A8AF:  # BPG
            current = Page()
            if pgd_default:
                current.width, current.height, current.units_per_inch = pgd_default
            state = _TextState(fonts, codepage, font_codepages, embedded_text_fonts,
                               embed_small_fonts, coded_raster_fonts, inline_fonts, preview_inline_fonts)
        elif f.sf_id == 0xD3A9AF:  # EPG
            if current is not None:
                _estimate_font_sizes(current, fonts)
                pages.append(current)
            current, state = None, None
        elif f.sf_id == 0xD3ABC3:  # MDR maps fonts to SCFL local ids
            fonts.update(parse_mdr_fonts(f.data))
        elif f.sf_id in (0xD3AB8A, 0xD3B18A):  # MCF labels coded fonts
            fmt1 = f.sf_id == 0xD3B18A
            mcf2 = _mcf2_coded_fonts(f.data) if not fmt1 else {}
            coded_names = mcf1_coded_font_names(f.data) if fmt1 else {lid: font.name for lid, font in mcf2.items()}
            mappings = mcf_font_resources(f.data, format1=fmt1)
            for lid in mappings:
                coded_raster_fonts.pop(lid, None)
                embedded_text_fonts.pop(lid, None)
                font_codepages.pop(lid, None)
                if lid in named_mcf_fonts:
                    fonts.pop(lid, None)
                    named_mcf_fonts.remove(lid)
            for local_id, cp in parse_mcf_codepages(f.data, format1=fmt1).items():
                if cp.codec:
                    font_codepages[local_id] = cp.codec
            # Pair each local id with its embedded code page + character set
            # so the run can be drawn in the file's own raster glyphs.
            for lid, (cp_name, cs_name) in mappings.items():
                coded_name = coded_names.get(lid)
                attributes = mcf2.get(lid)
                if attributes and coded_name and not cp_name and not cs_name:
                    named_sections = coded_objects.get(coded_name, {})
                    if 0 in named_sections:
                        cp_name, cs_name = named_sections[0]
                if coded_name and not cp_name and not cs_name:
                    # Some jobs reference the X1 variant but package the
                    # X0 resource with the same stem. Prefer the exact name.
                    if coded_name not in coded_objects and coded_name.startswith("X1"):
                        coded_name = "X0" + coded_name[2:]
                    section_refs = coded_objects.get(coded_name)
                    if section_refs and coded_name not in coded_cache:
                        sections = {}
                        for number, (cp_ref, cs_ref) in section_refs.items():
                            font = fixed_fonts.get(cs_ref)
                            glyph_set = char_set_glyphs.get(cs_ref)
                            if font and glyph_set and cp_ref in fixed_spaces:
                                sections[number] = _FixedRasterSection(
                                    font,
                                    {cp: glyph_set[g] for cp, g in code_pages[cp_ref].items()
                                     if g in glyph_set},
                                        fixed_spaces[cp_ref] if number else (0, fixed_spaces[cp_ref][1]),
                                )
                        if 0 not in section_refs or sections:
                            codec = (codec_for_codepage_name(section_refs[0][0])
                                     if 0 in sections else None)
                            spaces = {section.space_code for section in sections.values()}
                            coded_cache[coded_name] = _FixedCodedFont(
                                0 not in section_refs, sections, codec,
                                next(iter(spaces)) if len(spaces) == 1 else None)
                    if coded_name in coded_cache:
                        coded_raster_fonts[lid] = coded_cache[coded_name]
                        continue
                cp_map = code_pages.get(cp_name or "")
                glyphs = char_set_glyphs.get(cs_name or "")
                outlines = char_set_outlines.get(cs_name or "")
                # External code page (not embedded) but the character set IS
                # embedded: reconstruct byte→GCGID from the codec via the
                # standard GCGID naming rules, so the file's own glyphs can
                # still be drawn instead of a substitute font.
                if not cp_map:
                    codec = font_codepages.get(lid)
                    if codec:
                        gset = set(glyphs or ()) | set(
                            outlines[0] if outlines else ())
                        bridged = bridge_code_page(codec, gset)
                        if bridged:
                            cp_map = bridged
                codec = font_codepages.get(lid)  # for the hidden text layer
                if cp_map and glyphs:
                    ref = max((g.height for g in glyphs.values()), default=1)
                    res, psize = char_set_metrics.get(cs_name or "", (0, 0.0))
                    embedded_text_fonts[lid] = _EmbeddedFont(
                        cp_map, glyphs, ref, codec=codec,
                        resolution=res, point_size=psize,
                    )
                elif cp_map and outlines and outlines[0]:
                    outline_glyphs, em = outlines
                    embedded_text_fonts[lid] = _EmbeddedFont(
                        cp_map, {}, 1,
                        outline_glyphs=outline_glyphs, units_per_em=em,
                        codec=codec,
                    )
                # Choose a substitute font: prefer the embedded char set's
                # typeface, else infer from the coded-font name (external
                # fonts). MDR, if present, already set a better one.
                sub = (_substitute_font(char_set_typefaces.get(cs_name or "", ""))
                       or _coded_font_substitute(cs_name or ""))
                # The external char-set name also encodes its point size, the
                # only size signal when the file embeds no font and has no MDR.
                size_pt = _coded_font_point_size(cs_name or "")
                if attributes:
                    named_mcf_fonts.add(lid)
                    family, weight = sub or ("Arial", "normal")
                    declared = 0 < attributes.height <= 32767
                    ratio = (attributes.horizontal / attributes.height
                             if declared and 0 < attributes.horizontal <= 32767 else 1.0)
                    fonts[lid] = FontInfo(
                        family=family, weight=weight,
                        size_pt=attributes.height / 20 if declared else size_pt,
                        utf16_text=attributes.utf16,
                        character_rotation=attributes.character_rotation,
                        mcf_size_declared=declared, mcf_horizontal_ratio=ratio,
                        cid_face=char_set_cid_faces.get(cs_name or "") if attributes.utf16 else None,
                    )
                elif sub and lid not in fonts:
                    fonts[lid] = FontInfo(
                        family=sub[0], weight=sub[1], size_pt=size_pt)
                elif lid not in fonts and lid not in embedded_text_fonts:
                    # External font whose typeface we can't even infer from the
                    # coded-font name (e.g. C0EXxxxx): register it anyway so the
                    # run is still flagged, drawn in the default Arial.
                    fonts[lid] = FontInfo(size_pt=size_pt)
                # Fidelity: flag ids that will draw in a substitute font (i.e.
                # not via the file's own embedded glyphs) so the viewer can
                # explain the approximation. Skip ids drawn in real glyphs.
                info = fonts.get(lid)
                if info is not None and (lid not in embedded_text_fonts or info.utf16_text):
                    label = _typeface_label(cs_name or "", char_set_typefaces)
                    fam = _FAMILY_LABEL.get(info.family, info.family)
                    cs_embedded = bool(
                        char_set_glyphs.get(cs_name or "")
                        or char_set_outlines.get(cs_name or "")
                    )
                    disp = (cs_name or coded_name or "").strip() or "?"
                    if cs_embedded or cs_name in char_set_typefaces:
                        msg = (
                            f"Drawn in substitute font {fam}"
                            + (f" for {label}" if label else "")
                            + " — the embedded glyphs aren't used at this size."
                        )
                    else:
                        who = f"{label} (“{disp}”)" if label else f"“{disp}”"
                        msg = (
                            f"{who} is referenced but not embedded in this "
                            f"file — rendered with the system {fam}; "
                            f"glyph widths are approximated."
                        )
                    if not any(n.msg == msg for n in info.notes):
                        info.notes.append(FidelityNote("font", msg))
        elif f.sf_id == 0xD3A6AF and len(f.data) >= 12:  # PGD
            parsed = _parse_pgd(f.data)
            if current is not None:
                current.width, current.height, current.units_per_inch = parsed
                units = current.units_per_inch * 10
                state.inline_page_units_verified = (
                    f.data[:2] == bytes(2) and (_u16(f.data, 2), _u16(f.data, 4)) == (units, units)
                )
            else:
                pgd_default = parsed
        elif f.sf_id in (0xD3A69B, 0xD3B19B) and state is not None:  # PTD
            state.inline_text_geometry = (f.sf_id, f.data)
        elif f.sf_id == 0xD3A89B and state is not None and state.inline_fonts:  # BPT
            # The page-level SVI setting survives BPT. Other text state
            # restarts at the default until the object's own controls apply.
            state.i = state.b = state.inline_margin = state.orientation = 0
            state.baseline_increment = round(current.units_per_inch / 6)
            state.color = DEFAULT_COLOR
            state.font_id = None
            state.inline_position_verified = state.baseline_position_verified = False
            state.inline_orientation_verified = True
        elif f.sf_id == 0xD3EE9B:  # PTX
            if current is None:
                if implicit is None:
                    implicit = Page()
                    if pgd_default:
                        (
                            implicit.width,
                            implicit.height,
                            implicit.units_per_inch,
                        ) = pgd_default
                    implicit_state = _TextState(fonts, codepage, font_codepages, embedded_text_fonts,
                                 embed_small_fonts, coded_raster_fonts)
                    implicit_state.wrap_width = implicit.width - 480
                    implicit_state.i = 240
                    implicit_state.b = 320
                target, target_state = implicit, implicit_state
            else:
                target, target_state = current, state
            target_state.field_offset = f.offset
            text_issues = []
            for cs in iter_control_sequences(f.data, issues=text_issues):
                target_state.apply(cs, target)
            for message in text_issues:
                _render_issue(target, "PTOCA_MALFORMED", f.offset, message)

    if implicit is not None and (implicit.texts or implicit.rules):
        _estimate_font_sizes(implicit, fonts)
        pages.extend(_paginate_implicit(implicit))
    if not pages:
        # Font resource files (BFN...EFN, no document pages) get a
        # specimen sheet of their embedded raster glyphs.
        specimen = _font_specimen_pages(parse_fonts(fields))
        if specimen:
            pages = specimen
    if not pages and overlays and not any(f.sf_id == 0xD3A8A8 for f in fields):
        # Standalone overlay *resource* files (BMO...EMO with no enclosing
        # document — no BDT — and no IPO to place them) carry their own
        # geometry and content; present each as its own page, the way AFP
        # viewers open a bare overlay. An overlay merely defined-but-unused
        # inside a real document (which has a BDT) is left alone.
        for overlay in overlays.values():
            if overlay is not None:
                _attach_overlay_segments(overlay, page_segments)
            if overlay is not None and (overlay.texts or overlay.rules or overlay.images or overlay.graphics):
                pages.append(overlay)
    if not pages and page_segments and not any(f.sf_id == 0xD3A8A8 for f in fields):
        pages.extend(resource for resource in page_segments.values()
                     if resource is not None and (resource.texts or resource.images or resource.rules or resource.graphics))
    if not pages and loose_images:
        # Standalone object / resource-only files have no pages to
        # place these on; show each image object at its own extent.
        for obj in loose_images:
            page = Page(
                width=obj.width, height=obj.height, units_per_inch=obj.upi
            )
            page.images.append(
                ImageRef(
                    x=0, y=0, width=obj.width, height=obj.height,
                    mime=obj.mime, data=obj.blob, bands=obj.bands,
                )
            )
            pages.append(page)
    _annotate_image_notes(pages)
    for page in pages:
        for issue in document_issues.render_issues:
            _render_issue(page, issue["code"], issue["offset"], issue["message"])
    return pages


def _parse_mpo(data: bytes) -> Dict[int, str]:
    """Map overlay local id → name from a Map Page Overlay (MPO) field.

    MPO is a series of repeating groups, each a 2-byte length then triplets:
    the Resource Local Identifier triplet (X'24') carries the local id (its
    last byte) and the Fully Qualified Name triplet (X'02') carries the
    overlay name (a FQN type/format byte pair then the EBCDIC name). The map
    lets an IPO reference an overlay by local id instead of by name.
    """
    out: Dict[int, str] = {}
    pos = 0
    while pos + 2 <= len(data):
        rg_len = int.from_bytes(data[pos : pos + 2], "big")
        if rg_len < 2 or pos + rg_len > len(data):
            break
        local_id: Optional[int] = None
        name: Optional[str] = None
        for tid, tdata in iter_triplets(data[pos + 2 : pos + rg_len]):
            if tid == 0x24 and tdata:  # Resource Local Identifier
                local_id = tdata[-1]
            elif tid == 0x02 and len(tdata) >= 3:  # Fully Qualified Name
                try:
                    name = tdata[2:].decode("cp500").strip()
                except UnicodeDecodeError:
                    name = None
        if local_id is not None and name:
            out[local_id] = name
        pos += rg_len
    return out


def _resolve_overlay(
    ref: bytes, overlays: Dict[str, Optional[Page]], mpo_map: Dict[int, str],
    aliases: Dict[str, Optional[Page]],
) -> Optional[Page]:
    """Find the overlay an IPO references, by name or by MPO local id.

    The reference is normally an 8-EBCDIC-char name. When that doesn't match
    a captured overlay and the field is instead a single non-space, non-zero
    byte, it is treated as an MPO local id and resolved through ``mpo_map`` —
    but only ever to an overlay actually captured in the file, so a stray id
    can never fabricate content. (No corpus file references by id; the path
    is exercised by unit tests, like the TLE feature.)
    """
    try:
        name = ref[:8].decode("cp500").strip()
    except UnicodeDecodeError:
        name = ""
    if name and (name in overlays or name in aliases):
        return overlays.get(name, aliases.get(name))
    nonblank = [b for b in ref[:8] if b not in (0x00, 0x40)]  # 0x40 = EBCDIC SP
    if len(nonblank) == 1:
        mapped = mpo_map.get(nonblank[0])
        if mapped:
            return overlays.get(mapped, aliases.get(mapped))
    return None


def _include_overlay(
    page: Page, overlays: Dict[str, Optional[Page]], mpo_map: Dict[int, str], ipo: bytes,
    aliases: Dict[str, Optional[Page]],
    page_segments: Dict[str, Optional[Page]],
) -> None:
    """Composite a page overlay onto a page (IPO field).

    IPO layout: overlay reference (8 EBCDIC bytes — a name, or an MPO local
    id) then signed 3-byte X and Y offsets, in the including page's L-units.
    The overlay's text, rules, images and graphics are copied in, shifted by
    the offset and scaled if the overlay declared a different resolution.
    Keep the placement separate from the page objects before and after it
    so an early form or watermark cannot paint over later page content.
    """
    overlay = _resolve_overlay(ipo, overlays, mpo_map, aliases)
    if overlay is None:
        return
    _attach_overlay_segments(overlay, page_segments)
    ox = int.from_bytes(ipo[8:11], "big", signed=True) if len(ipo) >= 11 else 0
    oy = int.from_bytes(ipo[11:14], "big", signed=True) if len(ipo) >= 14 else 0
    before = page.paint_position()
    _compose_page(page, overlay, ox, oy)
    after = page.paint_position()
    if before != after:
        page.overlay_boundaries.extend((before, after))


_PLACEMENT_LISTS = ("texts", "text_layer", "rules", "images", "graphics")


def _placement_positions(page: Page) -> Tuple[int, ...]:
    return tuple(len(getattr(page, field)) for field in _PLACEMENT_LISTS)


def _attach_overlay_segments(overlay: Page, segments: Dict[str, Optional[Page]]) -> None:
    # Reverse insertion leaves all saved positions valid and preserves the
    # order of adjacent includes. Each captured overlay is resolved once.
    for name, x, y, offset, positions in reversed(overlay.deferred_segments):
        segment = segments.get(name)
        if segment is None:
            _render_issue(overlay, "MISSING_PAGE_SEGMENT", offset,
                          "An included page segment has no supported embedded definition.")
            continue
        before_append = _placement_positions(overlay)
        _compose_page(overlay, segment, x, y)
        for name, position, appended_at in zip(_PLACEMENT_LISTS, positions, before_append, strict=True):
            values = getattr(overlay, name)
            if len(values) > appended_at and position < appended_at:
                values[position:] = values[appended_at:] + values[position:appended_at]
    overlay.deferred_segments.clear()


def _compose_page(page: Page, overlay: Page, ox: int, oy: int) -> None:
    """Place a resource's visible objects and decoded text in page coordinates."""
    src_upi = overlay.units_per_inch or page.units_per_inch
    dst_upi = page.units_per_inch
    for issue in overlay.render_issues:
        _render_issue(page, issue["code"], issue["offset"], issue["message"])
    page.coded_text_incomplete |= overlay.coded_text_incomplete
    page.truncated |= overlay.truncated

    def sx(v: int) -> int:
        return ox + _scale(v, src_upi, dst_upi)

    def sy(v: int) -> int:
        return oy + _scale(v, src_upi, dst_upi)

    def sz(v: int) -> int:
        return _scale(v, src_upi, dst_upi)

    def capacity(destination, source):
        count = max(0, MAX_RUNS_PER_PAGE - len(destination))
        if len(source) > count:
            page.truncated = True
        return source[:count]

    def rotate(value):
        return (value[0], sx(value[1]), sy(value[2])) if value else None

    for t in capacity(page.texts, overlay.texts):
        outlines = t.outlines
        if outlines is not None and src_upi != dst_upi:
            x_scale, y_scale, placements = outlines
            ratio = dst_upi / src_upi
            outlines = (x_scale * ratio, y_scale * ratio, [(x * ratio, path) for x, path in placements])
        page.texts.append(
            replace(t, x=sx(t.x), y=sy(t.y), font_size=sz(t.font_size),
                    space_width=sz(t.space_width) if t.space_width is not None else None, outlines=outlines)
        )
    for t in capacity(page.text_layer, overlay.text_layer):
        page.text_layer.append(replace(t, x=sx(t.x), y=sy(t.y), font_size=sz(t.font_size)))
    for r in capacity(page.rules, overlay.rules):
        page.rules.append(
            replace(
                r, x=sx(r.x), y=sy(r.y),
                length=sz(r.length), thickness=sz(r.thickness),
            )
        )
    for im in capacity(page.images, overlay.images):
        page.images.append(
            replace(
                im, x=sx(im.x), y=sy(im.y),
                width=sz(im.width), height=sz(im.height),
                rotate=rotate(im.rotate),
            )
        )
    for g in capacity(page.graphics, overlay.graphics):
        page.graphics.append(
            replace(
                g, x=sx(g.x), y=sy(g.y),
                width=sz(g.width), height=sz(g.height),
                rotate=rotate(g.rotate),
            )
        )


def _font_specimen_pages(fonts: List[Font]) -> List[Page]:
    """Lay out each embedded font as a labeled specimen sheet.

    Raster fonts get one page of decoded glyph bitmaps. Outline (Type 1 /
    CID) fonts, whose shapes we do not rasterize, instead get a metadata
    page listing the typeface, technology and per-character increments so
    the file is not rendered blank. The trivial space pattern is skipped.
    """
    upi = 1440
    page_w = 12240
    margin = 600
    title_size = 440  # ~22pt
    label_size = 170  # ~8.5pt
    glyph_h = 700
    cell_w = 1700
    cell_h = 1300
    grid_top = 980

    pages: List[Page] = []
    for font in fonts:
        glyphs = [g for g in font.glyphs if g.width >= 3 and g.height >= 3]
        if not glyphs:
            if font.is_outline and font.chars:
                pages.append(_outline_font_page(font))
            continue
        cols = max(1, (page_w - 2 * margin) // cell_w)
        rows = (len(glyphs) + cols - 1) // cols
        page = Page(
            width=page_w,
            height=grid_top + rows * cell_h + margin,
            units_per_inch=upi,
        )
        label = font.typeface or font.name or "embedded font"
        page.texts.append(
            TextRun(
                x=margin,
                y=margin,
                text=f"Embedded raster font: {label} — {len(glyphs)} glyphs",
                font_size=title_size,
                font_weight="bold",
            )
        )
        for i, g in enumerate(glyphs):
            col, row = i % cols, i // cols
            cell_x = margin + col * cell_w
            cell_y = grid_top + row * cell_h
            gw = round(glyph_h * g.width / g.height)
            gh = glyph_h
            max_w = cell_w - 200
            if gw > max_w:  # very wide glyph: fit to the cell width
                gh = round(gh * max_w / gw)
                gw = max_w
            page.images.append(
                ImageRef(
                    x=cell_x + (cell_w - gw) // 2,
                    y=cell_y + (glyph_h - gh),
                    width=gw,
                    height=gh,
                    mime="image/png",
                    data=g.png,
                )
            )
            page.texts.append(
                TextRun(
                    x=cell_x + 40,
                    y=cell_y + glyph_h + label_size + 60,
                    text=g.gcgid or "?",
                    color="#666666",
                    font_size=label_size,
                    font_family="Consolas",
                )
            )
        for t in page.texts:  # fixed grid layout: never width-fit
            t.fit = False
        pages.append(page)
    return pages


# Outline fonts have no bitmaps; the metadata page shows up to this many
# character metrics before summarizing the remainder.
_OUTLINE_CHARS_SHOWN = 256


def _outline_glyph_page(font: Font) -> Page:
    """Lay out an outline font's decoded glyph shapes as a specimen grid.

    Each glyph is drawn as an SVG path nested in a VectorGraphic, scaled
    from the font's design-unit em and sat on a common baseline, labeled by
    its glyph name (or GCGID). This is the font's true printed shape.
    """
    upi = 1440
    page_w = 12240
    margin = 600
    title_size = 440  # ~22pt
    sub_size = 220  # ~11pt
    label_size = 160  # ~8pt
    cell_w = 1500
    cell_h = 1500
    glyph_h = 1000  # drawn glyph height in L-units
    grid_top = 1640

    em = font.units_per_em or 1000
    ascent = round(0.80 * em)
    descent = round(0.24 * em)
    box_h = ascent + descent  # design-unit height of the drawn box
    gw = round(glyph_h * em / box_h)  # L-unit width of the em-square box

    drawable = [
        (cm, font.outline_glyphs[cm.gcgid])
        for cm in font.chars
        if cm.gcgid in font.outline_glyphs
        and font.outline_glyphs[cm.gcgid].segments
    ]
    cols = max(1, (page_w - 2 * margin) // cell_w)
    rows = (len(drawable) + cols - 1) // cols
    page = Page(
        width=page_w,
        height=grid_top + rows * cell_h + margin,
        units_per_inch=upi,
    )
    label = font.typeface or font.name or "embedded font"
    page.texts.append(
        TextRun(
            x=margin, y=margin,
            text=f"Embedded outline font: {label}",
            font_size=title_size, font_weight="bold", fit=False,
        )
    )
    page.texts.append(
        TextRun(
            x=margin, y=margin + sub_size + 160,
            text=f"{len(drawable)} glyphs · {font.tech_label} · "
                 f"{em}-unit em — actual embedded outlines",
            color="#666666", font_size=sub_size, fit=False,
        )
    )
    for i, (cm, glyph) in enumerate(drawable):
        col, row = i % cols, i // cols
        cell_x = margin + col * cell_w
        cell_y = grid_top + row * cell_h
        # Path in the box's own (y-down) space: baseline at y=ascent.
        d = glyph_to_path_d(glyph, scale=1, ox=0, oy=ascent)
        page.graphics.append(
            VectorGraphic(
                x=cell_x + (cell_w - gw) // 2,
                y=cell_y,
                width=gw,
                height=glyph_h,
                graphic=GocaGraphic(
                    svg=f'<path d="{d}" fill="#1a1a2a"/>',
                    gps_w=em,
                    gps_h=box_h,
                ),
            )
        )
        page.texts.append(
            TextRun(
                x=cell_x + 40,
                y=cell_y + glyph_h + label_size + 40,
                text=cm.name or cm.gcgid,
                color="#666666",
                font_size=label_size,
                font_family="Consolas",
                fit=False,
            )
        )
    return page


def _outline_font_page(font: Font) -> Page:
    """Build a specimen page for an outline font.

    When the Type 1 outlines were decoded, draw the actual glyph shapes in
    a labeled grid (what the font would print). Otherwise fall back to a
    metadata page listing the typeface, technology and per-character
    increments, so the file still surfaces its contents instead of
    rendering blank.
    """
    if any(g.segments for g in font.outline_glyphs.values()):
        return _outline_glyph_page(font)
    upi = 1440
    page_w = 12240
    margin = 600
    title_size = 440  # ~22pt
    sub_size = 220  # ~11pt
    label_size = 200  # ~10pt
    # Three columns when a Font Name Map gives readable glyph names (which
    # need the extra width); otherwise four columns of bare GCGIDs.
    named = any(c.name for c in font.chars)
    cols = 3 if named else 4
    cell_w = (page_w - 2 * margin) // cols
    row_h = 340
    grid_top = 1640

    chars = font.chars[:_OUTLINE_CHARS_SHOWN]
    remaining = len(font.chars) - len(chars)
    rows = (len(chars) + cols - 1) // cols
    extra = 1 if remaining else 0
    page = Page(
        width=page_w,
        height=grid_top + (rows + extra) * row_h + margin,
        units_per_inch=upi,
    )

    label = font.typeface or font.name or "embedded font"
    page.texts.append(
        TextRun(
            x=margin, y=margin,
            text=f"Embedded outline font: {label}",
            font_size=title_size, font_weight="bold",
        )
    )
    orient = (
        f" × {font.orientations} orientations" if font.orientations > 1 else ""
    )
    page.texts.append(
        TextRun(
            x=margin, y=margin + sub_size + 160,
            text=f"{font.tech_label} — {len(font.chars)} characters{orient}; "
                 f"glyph shapes not rasterized",
            color="#666666", font_size=sub_size,
        )
    )
    heading = (
        "GCGID · glyph name · inline increment (font design units):"
        if named
        else "GCGID + inline increment (font design units):"
    )
    page.texts.append(
        TextRun(
            x=margin, y=margin + 2 * (sub_size + 160),
            text=heading,
            color="#666666", font_size=sub_size,
        )
    )

    for i, cm in enumerate(chars):
        col, row = i % cols, i // cols
        gid = cm.gcgid or "?"
        cell = f"{gid:<8}  {cm.name}  {cm.char_increment}" if named \
            else f"{gid:<8}  {cm.char_increment}"
        page.texts.append(
            TextRun(
                x=margin + col * cell_w,
                y=grid_top + row * row_h,
                text=cell,
                color="#444444",
                font_size=label_size,
                font_family="Consolas",
            )
        )
    if remaining:
        page.texts.append(
            TextRun(
                x=margin,
                y=grid_top + rows * row_h + row_h // 2,
                text=f"... and {remaining} more characters",
                color="#666666",
                font_size=sub_size,
            )
        )
    for t in page.texts:  # fixed grid layout: never width-fit
        t.fit = False
    return page


def _paginate_implicit(page: Page) -> List[Page]:
    """Split an implicit page's flowed content into page-height chunks."""
    xs = [r.x for r in page.texts] + [r.x for r in page.rules]
    if xs:  # explicitly positioned content may still exceed the width
        page.width = max(page.width, max(xs) + 6 * DEFAULT_FONT_SIZE)
    usable = max(1, page.height - 320)  # a tiny declared height must not // 0
    chunks: Dict[int, Page] = {}
    for kind in ("texts", "rules"):
        for item in getattr(page, kind):
            idx = item.y // usable
            chunk = chunks.setdefault(
                idx,
                Page(
                    width=page.width,
                    height=page.height,
                    units_per_inch=page.units_per_inch,
                    render_issues=[dict(issue) for issue in page.render_issues],
                    coded_text_incomplete=page.coded_text_incomplete,
                ),
            )
            item.y -= idx * usable
            getattr(chunk, kind).append(item)
    ordered = [chunks[idx] for idx in sorted(chunks)]
    if ordered and page.truncated:
        ordered[-1].truncated = True
    return ordered
