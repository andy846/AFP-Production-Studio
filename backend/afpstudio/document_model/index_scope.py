"""Verify page ownership while the structure index walks the field headers."""
from __future__ import annotations

from dataclasses import dataclass

from afpstudio.viewer.index import BAG, BDT, BNG, BPF, BPG, HEADER_BYTES


DECLARED_CODECS = {37: "cp037", 500: "cp500"}
UNSUPPORTED_CODEC = ""
MAX_SCOPE_DEPTH = 64
_CORE = (BDT, BNG, BPG)
_NAME_BYTES = 8
_TRIPLET_START = {BPF: 8, BDT: 10, BNG: 8, BPG: 8}
_INCLUDE_PAGE = 0xD3AFAF
_BDI = 0xD3A8A7


def declared_codec(data: bytes) -> str:
    """The second half of X'01' is CCSID or CPGID, depending on GCSGID."""
    if len(data) != 4:
        return UNSUPPORTED_CODEC
    return DECLARED_CODECS.get(int.from_bytes(data[2:], "big"), UNSUPPORTED_CODEC)


@dataclass(slots=True)
class Scope:
    field: int
    offset: int
    parent: Scope | None
    codec: str | None
    name: str | None = None
    document_id: int | None = None
    page: int | None = None
    first_page: int | None = None
    last_page: int | None = None
    closed: bool = False
    valid: bool = True
    group_header: bool = True
    aeg_start: int | None = None

    @property
    def verified(self):
        # Parent references keep a later-detected boundary error from making
        # earlier TLEs in that scope look safe.
        scope = self
        while scope is not None:
            if not scope.closed or not scope.valid:
                return False
            scope = scope.parent
        return True

    @property
    def group(self):
        scope = self
        while scope is not None and scope.field != BNG:
            scope = scope.parent
        return scope

    def add_page(self, page):
        if self.first_page is None:
            self.first_page = page
        elif page != self.last_page + 1:
            self.valid = False
        self.last_page = page


class VerifiedScopes:
    """Tracks actual nested envelopes instead of the viewer's tolerant replay state."""

    def __init__(self, fallback_codec, triplets):
        self.fallback_codec = fallback_codec
        self.triplets = triplets
        self.stack = []
        self.documents = []
        self.groups = []
        self.pages = {}
        self.document_count = 0
        self.complete = True

    def _invalidate(self):
        self.complete = False
        for scope in self.stack:
            if scope.field in (BNG, BPG):
                scope.valid = False

    def _name(self, source, index, i, inherited, start, *, end=False):
        """Decode the effective bracket name and return its local code page."""
        if index.flags[i]:
            return None, inherited, False
        length = int(index.lengths[i]) - HEADER_BYTES
        if length == 0:
            return None, inherited, True

        source.seek(int(index.offsets[i]) + HEADER_BYTES)
        payload = source.read(length)
        if len(payload) != length or length < _NAME_BYTES:
            return None, inherited, False

        token = payload[:_NAME_BYTES]
        token_codec = codec = inherited
        first_declaration = True
        replacement = None
        try:
            for _, kind, data in self.triplets(payload, start):
                if kind == 0x01:
                    codec = declared_codec(data)
                    if first_declaration:
                        token_codec = codec
                        first_declaration = False
                elif kind == 0x02 and (data[:1] == b"\x01" or end):
                    if replacement is not None or data[:2] != b"\x01\x00" or len(data) < 3:
                        return None, codec, False
                    replacement = data[2:], codec
        except ValueError:
            return None, UNSUPPORTED_CODEC, False

        if end and replacement is None and token.startswith(b"\xff\xff"):
            return None, codec, True
        name_bytes, name_codec = replacement or (token.rstrip(b"\0\x40"), token_codec)
        if not name_bytes or name_codec == UNSUPPORTED_CODEC:
            return None, codec, not end and replacement is None
        name = name_bytes.decode(name_codec or self.fallback_codec)
        if not name.isprintable():
            return None, codec, not end and replacement is None
        return name, codec, True

    def _begin(self, source, index, i, field):
        parent = self.stack[-1] if self.stack else None
        parent_field = parent.field if parent else None
        offset = int(index.offsets[i])
        codec = parent.codec if parent else None
        name = None
        valid = not index.flags[i]
        if field == BAG and parent_field == BPG:
            if parent.aeg_start is not None:
                self._invalidate()
            parent.aeg_start = offset
        if field in _TRIPLET_START:
            name, codec, valid = self._name(source, index, i, codec, _TRIPLET_START[field])

        if field == BPF:
            valid = valid and parent is None
        if field == BDT:
            self.document_count += 1
            valid = valid and (parent is None or (parent_field == BPF and parent.parent is None))
            document_id = self.document_count
            if not valid:
                for ancestor in self.stack:
                    if ancestor.field == BDT:
                        ancestor.valid = False
        else:
            document_id = parent.document_id if parent else None
        if field in (BNG, BPG):
            valid = valid and parent_field in (BDT, BNG)
            if parent_field == BNG:
                parent.group_header = False

        if not valid and field in (*_CORE, BPF):
            self._invalidate()
        scope = Scope(field, offset, parent, codec, name, document_id, valid=valid)
        self.stack.append(scope)
        if field == BDT:
            self.documents.append(scope)
        elif field == BNG:
            self.groups.append(scope)
        elif field == BPG:
            scope.page = int(index.pages[i]) + 1
            self.pages[scope.page] = scope

    def _end(self, source, index, i, field):
        begin = field - 0x100
        expected = next((n for n in range(len(self.stack) - 1, -1, -1)
                         if self.stack[n].field == begin), None)
        if expected is None:
            self._invalidate()
            return

        matches = True
        if begin in (*_CORE, BPF):
            opened = self.stack[expected]
            name, _, valid = self._name(source, index, i, opened.codec, _NAME_BYTES, end=True)
            matches = valid and (name is None or name == opened.name)
            if valid and not matches:
                # An end that names an ancestor crossed intervening scopes.
                expected = next((n for n in range(expected - 1, -1, -1)
                                 if self.stack[n].field == begin and self.stack[n].name == name),
                                expected)
        if not matches or expected != len(self.stack) - 1:
            self._invalidate()
            for scope in self.stack[expected:]:
                scope.valid = False
        scope = self.stack[expected]
        del self.stack[expected:]
        scope.closed = True

        if scope.field == BPG and scope.valid:
            for group in self.stack:
                if group.field in (BDT, BNG):
                    group.add_page(scope.page)

    def advance(self, source, index, i, field):
        category = field & 0xFFFF00
        if category == 0xD3A800:
            if len(self.stack) >= MAX_SCOPE_DEPTH:
                return False
            self._begin(source, index, i, field)
        elif category == 0xD3A900:
            self._end(source, index, i, field)
        elif field == _INCLUDE_PAGE:
            # Included pages have no explicit page ordinal here.
            for scope in self.stack:
                if scope.field == BNG:
                    scope.group_header = False
            self._invalidate()
        return True

    def attachment(self):
        parent = self.stack[-1] if self.stack else None
        if parent is None:
            return None, "unscoped_tag"
        if any(scope.field == _BDI for scope in self.stack):
            return parent, "external_index"
        if parent.field == BPG or (parent.field == BNG and parent.group_header):
            return parent, None
        if parent.field == BDT:
            return parent, "document_level"
        return parent, "unsupported_placement"

    def finish(self):
        if self.stack:
            self.complete = False
