"""Read the horizontal, single-FD Type 1 subset of FOCA CID fonts.

References: FOCA AFPC-0007-06 (FNG Font Patterns) and Adobe TN 5014.
The PostScript headers supply static metadata. They are never executed.
"""

import math
import re
import struct
from bisect import bisect_right

from readafp.type1 import _CHARSTRING_R, Glyph, _decrypt, _Interpreter

_MAX_FONT = 16 * 1024 * 1024
_MAX_HEADER = 64 * 1024
_MAX_RANGES = 4096
_MAX_GLYPH_DATA = 16 * 1024
_NUMBER = rb"-?[0-9]{1,10}"


def _outline_objects(fng):
    if not fng or len(fng) > _MAX_FONT:
        raise ValueError("FOCA outline size exceeds the supported limit")
    parts = {}
    start = 0
    while start < len(fng):
        if len(fng) - start < 13:
            raise ValueError("Truncated FOCA outline object")
        size, check, name_size = struct.unpack_from(">IIH", fng, start)
        end = start + size
        descriptor = start + 8 + name_size
        if name_size < 2 or end > len(fng) or descriptor + 3 > end:
            raise ValueError("Invalid FOCA outline object length")
        descriptor_size, kind = struct.unpack_from(">HB", fng, descriptor)
        if (descriptor_size != {1: 10, 5: 8}.get(kind)
                or descriptor + descriptor_size >= end or kind in parts):
            raise ValueError("Unsupported FOCA CID object descriptor")
        if kind == 5 and fng[descriptor + 3] != 0:
            raise ValueError("Auxiliary CIDFont is unsupported")
        data = fng[descriptor + descriptor_size:end]
        checksum = bytes(sum(data[lane::4]) % 256 for lane in range(4))
        if checksum != check.to_bytes(4, "big"):
            raise ValueError("Invalid FOCA outline checksum")
        parts[kind] = data
        start = end
    if set(parts) != {1, 5}:
        raise ValueError("CIDFont requires its embedded CMap")
    return parts[5], parts[1]


def _value(header, key, *, default=None, operator=b"def"):
    values = re.findall(rb"(?m)^\s*/" + key + rb"\s+(" + _NUMBER + rb")\s+" + operator + rb"\b", header)
    if len(values) == 1:
        return int(values[0])
    if not values and default is not None:
        return default
    raise ValueError("Unsupported or ambiguous CID metadata")


def _cid_system(header):
    identifiers = []
    for key in (b"Registry", b"Ordering"):
        names = re.findall(rb"/" + key + rb"\s+\(([^()\r\n]{1,128})\)\s+def\b", header)
        if len(names) != 1:
            raise ValueError("Missing or ambiguous CID system identifier")
        identifiers.append(names[0])
    return (*identifiers, _value(header, b"Supplement"))


def _cmap_ranges(cmap, cid_count):
    if (len(cmap) > _MAX_HEADER or not cmap.startswith(b"%!PS-Adobe")
            or not re.search(rb"\bbegincmap\b", cmap) or not re.search(rb"\bendcmap\b", cmap)
            or re.search(rb"\b(usecmap|beginnotdef\w*|beginbf\w*)\b", cmap)
            or _value(cmap, b"WMode", default=0) != 0):
        raise ValueError("Unsupported CID CMap")
    ranges = []
    blocks = re.findall(rb"(\d{1,4})\s+begin(cidrange|cidchar)\s+(.*?)\s+end\2\b", cmap, re.S)
    if not blocks or len(blocks) != len(re.findall(rb"\bbegin(?:cidrange|cidchar)\b", cmap)):
        raise ValueError("Invalid CID CMap blocks")
    for count, kind, contents in blocks:
        lines = contents.splitlines()
        if int(count) != len(lines) or len(ranges) + len(lines) > _MAX_RANGES:
            raise ValueError("Invalid CID CMap block size")
        for line in lines:
            pattern = rb"<([0-9A-Fa-f]{4})>\s+"
            if kind == b"cidrange":
                pattern += rb"<([0-9A-Fa-f]{4})>\s+"
            entry = re.fullmatch(pattern + rb"([0-9]{1,6})", line.strip())
            if entry is None:
                raise ValueError("Unsupported CID character encoding")
            start = int(entry[1], 16)
            end = int(entry[2], 16) if kind == b"cidrange" else start
            cid = int(entry[entry.lastindex])
            if end < start or cid + end - start >= cid_count:
                raise ValueError("CID CMap references an invalid glyph")
            ranges.append((start, end, cid))
    ranges.sort()
    if any(first[1] >= second[0] for first, second in zip(ranges, ranges[1:])):
        raise ValueError("Overlapping CID CMap ranges")
    return ranges


class _CidInterpreter(_Interpreter):
    """Constrain the existing Type 1 interpreter to verified CID operators."""

    def __init__(self, subrs):
        super().__init__(subrs, {})
        self.budget = 20_000
        self.has_width = False

    def run(self, cs, depth=0):
        self.budget -= len(cs)
        if self.budget < 0 or depth > 12:
            raise ValueError("CID charstring work exceeds the supported limit")
        super().run(cs, depth)

    def _operator(self, code, cs, index, depth):
        if code not in (1, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 21, 22, 30, 31):
            raise ValueError("Unsupported CID charstring operator")
        if code == 10 and (not self.stack or not 0 <= self.stack[-1] < len(self.subrs)
                           or self.stack[-1] != int(self.stack[-1])):
            raise ValueError("Invalid CID subroutine")
        if code == 11 and (not depth or index != len(cs)):
            raise ValueError("Invalid CID subroutine return")
        if code == 13:
            if len(self.stack) != 2 or self.has_width:
                raise ValueError("Invalid CID character width")
            self.has_width = True
        return super()._operator(code, cs, index, depth)

    def _escape(self, code):
        if code not in (0, 1, 2, 7, 12, 16, 17, 33):
            raise ValueError("Unsupported escaped CID charstring operator")
        if code == 7:
            if len(self.stack) != 4 or self.has_width:
                raise ValueError("Invalid CID character width")
            self.has_width = True
        super()._escape(code)

    def _callothersubr(self):
        if not self.stack or self.stack[-1] not in (0, 1, 2, 3):
            raise ValueError("Unsupported CID other subroutine")
        super()._callothersubr()


class CidFont:
    """A bounded CIDFontType 0 face and its bundled horizontal Unicode CMap."""

    def __init__(self, fng):
        program, cmap = _outline_objects(fng)
        marker = re.search(rb"\(Binary\)[ \t]+([0-9]{1,8})[ \t]+StartData(?:\r\n|[ \r\n])",
                           program[:_MAX_HEADER])
        if marker is None or not program.startswith(b"%!PS-Adobe"):
            raise ValueError("Unsupported CIDFont data encoding")
        header = program[:marker.start()]
        data_end = marker.end() + int(marker[1])
        matrices = re.findall(rb"/FontMatrix\s*\[([^\]]{1,120})\]", header)
        if (_value(header, b"CIDFontType") != 0 or _value(header, b"FDBytes") != 0
                or _value(header, b"FDArray", operator=b"array") != 1
                or _value(header, b"CharstringType", default=1) != 1 or len(matrices) != 1
                or data_end > len(program)):
            raise ValueError("Unsupported CIDFont layout")
        if len(cmap) > _MAX_HEADER or _cid_system(header) != _cid_system(cmap):
            raise ValueError("CIDFont and CMap system identifiers differ")
        matrix = [float(x) for x in matrices[0].split()]
        if (len(matrix) != 6 or not 0.0001 <= matrix[0] <= 0.01
                or matrix[1:5] != [0, 0, matrix[0], 0] or matrix[5] != 0):
            raise ValueError("Unsupported CIDFont matrix")
        self.units_per_em = round(1 / matrix[0])
        if not math.isclose(matrix[0] * self.units_per_em, 1.0, abs_tol=1e-9):
            raise ValueError("Unsupported fractional CIDFont design scale")
        self._data = program[marker.end():data_end]
        self._map_offset = _value(header, b"CIDMapOffset")
        self._address_bytes = _value(header, b"GDBytes")
        self._len_iv = _value(header, b"lenIV", default=4)
        count = _value(header, b"CIDCount")
        if (not 0 < count <= 65536 or not 1 <= self._address_bytes <= 4
                or not -1 <= self._len_iv <= 16 or self._map_offset < 0):
            raise ValueError("Invalid CIDFont offsets or counts")
        self._glyph_floor = self._map_offset + (count + 1) * self._address_bytes
        if self._glyph_floor > len(self._data):
            raise ValueError("Truncated CIDMap")
        self._subrs = self._read_subrs(header)
        self._ranges = _cmap_ranges(cmap, count)
        self._starts = [entry[0] for entry in self._ranges]
        self._cache = {}

    def _charstring(self, start, end):
        if not 0 <= start < end <= len(self._data) or end - start > _MAX_GLYPH_DATA:
            raise ValueError("Invalid CID charstring bounds")
        raw = self._data[start:end]
        return _decrypt(raw, _CHARSTRING_R, self._len_iv) if self._len_iv >= 0 else raw

    def _offset(self, position, width):
        return int.from_bytes(self._data[position:position + width], "big")

    def _read_subrs(self, header):
        count = _value(header, b"SubrCount", default=0)
        if count == 0:
            return []
        table = _value(header, b"SubrMapOffset")
        width = _value(header, b"SDBytes")
        end = table + (count + 1) * width
        if (not 0 < count <= 256 or not 1 <= width <= 4
                or not self._glyph_floor <= table <= end <= len(self._data)):
            raise ValueError("Invalid CID subroutine table")
        offsets = [self._offset(position, width) for position in range(table, end, width)]
        if offsets[0] < end:
            raise ValueError("CID subroutines overlap their table")
        self._glyph_floor = offsets[-1]
        return [self._charstring(start, stop) for start, stop in zip(offsets, offsets[1:])]

    def glyph(self, char):
        """Return a verified glyph or None when no supported outline exists."""
        cid = self.cid_for_char(char)
        if cid is None:
            return None
        if cid not in self._cache:
            glyph = self._glyph(cid)
            if len(self._cache) >= 256:
                self._cache.pop(next(iter(self._cache)))
            self._cache[cid] = glyph
        glyph = self._cache[cid]
        if glyph is not None and not glyph.segments and not char.isspace():
            return None
        return glyph

    def cid_for_char(self, char):
        """Return the embedded CMap's glyph ID, excluding .notdef."""
        code = ord(char)
        interval = bisect_right(self._starts, code) - 1
        if interval < 0:
            return None
        first, last, base = self._ranges[interval]
        if code > last:
            return None
        return base + code - first or None

    def svg_glyph(self, char):
        """Return an SVG path in y-up font coordinates and its advance."""
        glyph = self.glyph(char)
        if glyph is None:
            return None
        path = "".join(segment[0].upper() + " ".join(f"{value:.8g}" for value in segment[1:])
                       for segment in glyph.segments)
        if len(path) > 32_768:
            return None
        return path, glyph.advance

    def _glyph(self, cid):
        position = self._map_offset + cid * self._address_bytes
        start = self._offset(position, self._address_bytes)
        end = self._offset(position + self._address_bytes, self._address_bytes)
        if cid == 0 or start < self._glyph_floor:
            return None
        try:
            interpreter = _CidInterpreter(self._subrs)
            interpreter.run(self._charstring(start, end))
        except (ValueError, IndexError, struct.error, RecursionError, TypeError, ArithmeticError):
            return None
        if (not interpreter._done or not interpreter.has_width
                or not 0 <= interpreter.width <= self.units_per_em * 8
                or any(not math.isfinite(coord) or abs(coord) > self.units_per_em * 64
                       for segment in interpreter.segments for coord in segment[1:])):
            return None
        return Glyph(interpreter.width, interpreter.segments)
