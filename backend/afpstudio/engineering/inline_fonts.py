"""Read bounded Unicode TrueType resources from the current AFP index."""
from io import BytesIO
from struct import error as StructError

from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.ttLib import TTFont, TTLibError
from readafp.ptoca import iter_triplets

from afpstudio.viewer.renderer import _read_fields

_BOC, _OCD, _EOC = 0xD3A892, 0xD3EE92, 0xD3A992
_FONT_OID = bytes.fromhex("06072b120004010133")
_MAX_FACE_BYTES = 16 * 1024 * 1024
_MAX_TOTAL_BYTES = 64 * 1024 * 1024
_MAX_FACES = 16
_MAX_GLYPH_CACHE = 2048
_MAX_PATH_CACHE_BYTES = 4 * 1024 * 1024
_FONT_ERRORS = (TTLibError, StructError, ValueError, KeyError, IndexError, AssertionError,
                OverflowError, RecursionError, NotImplementedError)


def _font_name(payload):
    triplets = list(iter_triplets(payload[8:]))
    if not any(tag == 0x10 and data[6:15] == _FONT_OID for tag, data in triplets):
        return None
    names = [data[2:] for tag, data in triplets if tag == 0x02 and data[:2] == b"\1\0"]
    if len(names) != 1:
        return None
    try:
        return names[0].decode("utf-16-be").strip() or None
    except UnicodeDecodeError:
        return None


class _Face:
    def __init__(self, buffer):
        self.font = TTFont(buffer, lazy=True)
        if "glyf" not in self.font or "fvar" in self.font:
            raise ValueError("Only static TrueType outlines are supported.")
        cmap = self.font["cmap"].getcmap(3, 1)
        if cmap is None:
            raise ValueError("The declared Microsoft Unicode cmap is missing.")
        self.mapping = cmap.cmap
        self.units = self.font["head"].unitsPerEm
        if not 16 <= self.units <= 16384:
            raise ValueError("Invalid TrueType units per em.")
        self.metrics = self.font["hmtx"].metrics
        self.glyphs = self.font.getGlyphSet()
        self._cache = {}
        self._cached_bytes = 0

    def glyph(self, char):
        name = self.mapping.get(ord(char))
        if not name or name == ".notdef":
            return None
        if name in self._cache:
            return self._cache[name]
        try:
            pen = SVGPathPen(self.glyphs)
            self.glyphs[name].draw(pen)
            path = pen.getCommands()
            width, _ = self.metrics[name]
            if len(path) > 32_768 or not 0 <= width <= 4 * self.units or not path and not char.isspace():
                return None
        except _FONT_ERRORS:
            return None
        result = path, width
        if len(self._cache) < _MAX_GLYPH_CACHE and self._cached_bytes + len(path) <= _MAX_PATH_CACHE_BYTES:
            self._cache[name] = result
            self._cached_bytes += len(path)
        return result


class InlineFontLimitError(ValueError):
    """The number of TrueType resource names is over the replay budget."""


class InlineFonts:
    """One source snapshot's inline faces and replay fields they replace."""

    def __init__(self, path, index, check):
        self.faces = {}
        self.container_fields = set()
        if index.documents > 1:
            return  # Inline resource lookup across document scopes is ambiguous.
        total = 0
        with path.open("rb") as source:
            for start, sf_id in enumerate(index.sf_ids):
                if sf_id != _BOC or index.in_page[start]:
                    continue
                check()
                header, = _read_fields(source, index, [start])
                name = _font_name(header.data)
                if not name:
                    continue
                end = start + 1
                size = 0
                while end < index.field_count and index.sf_ids[end] == _OCD:
                    size += index.lengths[end] - 9
                    end += 1
                if name in self.faces:
                    self.faces[name] = None
                    continue
                if len(self.faces) >= _MAX_FACES:
                    raise InlineFontLimitError("Too many inline TrueType resources.")
                self.faces[name] = None
                if (end >= index.field_count or index.sf_ids[end] != _EOC
                        or not 0 < size <= _MAX_FACE_BYTES or total + size > _MAX_TOTAL_BYTES
                        or any(index.flags[start:end + 1])):
                    continue
                closing, = _read_fields(source, index, [end])
                if closing.data and closing.data != header.data[:8]:
                    continue
                buffer = BytesIO()
                for field in _read_fields(source, index, list(range(start + 1, end))):
                    buffer.write(field.data)
                if buffer.getbuffer()[:4].tobytes() != b"\0\1\0\0":
                    continue
                buffer.seek(0)
                total += size
                try:
                    self.faces[name] = _Face(buffer)
                except _FONT_ERRORS:
                    continue
                self.container_fields.update(range(start, end + 1))
