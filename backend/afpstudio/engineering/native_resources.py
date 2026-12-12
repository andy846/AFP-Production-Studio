"""Bounded native resource edits. Refuse unknown reference scopes."""
import re
from dataclasses import dataclass

from afpstudio.engineering.organizer import OrganizerError, _span
from afpstudio.viewer.index import BMM, EMM, IMM

GRAPHICS = {0xD3A8DF: ("replace_overlay", 0xD3AFD8), 0xD3A85F: ("replace_segment", 0xD3AF5F)}


@dataclass(frozen=True)
class DirectGraphic:
    first: int
    last: int
    start: int
    end: int
    kind: str
    name: str
    include: int
    pages: frozenset[int]
    digest: str
    controls: tuple


def _name(data):
    name = data.decode("cp500").rstrip(" ")
    if len(data) != 8 or not re.fullmatch("[A-Z0-9@$#]{1,8}", name):
        raise OrganizerError("Use plain eight-byte EBCDIC resource names without suffixes.")
    return name


def _lines(data):
    """Accept positioned text with explicit local font 1 and no inherited controls."""
    pos = 0
    while pos < len(data):
        line = data[pos:pos+15]
        if (len(data)-pos < 19 or line[:4] != b"\x2b\xd3\x04\xc1"
                or line[6:13] != b"\x02\xd9\x03\xf1\x01\x04\xd3" or data[pos+16] != 0xDA):
            raise OrganizerError("Only self-positioned text with matching font controls can be replaced.")
        end = pos + 15 + data[pos+15]
        if end > len(data) or end < pos+19 or (end-pos-17) % 2:
            raise OrganizerError("Invalid text length in the selected resource.")
        try:
            text = data[pos+17:end].decode("utf-16-be")
        except UnicodeError as exc:
            raise OrganizerError("Unsupported resource text encoding.") from exc
        if not text.isprintable() or not text.strip():
            raise OrganizerError("Blank or non-printable resource text cannot be verified.")
        yield line
        pos = end


def direct_graphics(document, context):
    index = document.index
    first = 1
    begin = index.sf_ids[first]
    if begin not in GRAPHICS:
        raise OrganizerError("Place one direct text Overlay or Page Segment immediately after Begin Document.")
    kind, include = GRAPHICS[begin]
    controls = []
    pages = set()
    start = int(index.offsets[first])
    with document.path.open("rb") as stream:
        def payload(i):
            if index.flags[i]:
                raise OrganizerError("Resource field extensions are unsupported.")
            stream.seek(index.offsets[i] + 9)
            return stream.read(index.lengths[i] - 9)

        name = _name(payload(first))
        last = first + 1
        while last < index.field_count and index.sf_ids[last] == 0xD3EE9B:
            context.check_cancelled()
            controls.extend(_lines(payload(last)))
            if len(controls) > 4096 or last > 4096:
                raise OrganizerError("Resource exceeds the direct text inspection limit.")
            last += 1
        if not controls or last >= index.field_count or index.sf_ids[last] != begin + 0x100:
            raise OrganizerError("Expected one complete, text-only definition with no nested dependencies.")
        closing = payload(last)
        if closing and _name(closing) != name:
            raise OrganizerError("Resource bracket names differ.")
        end = int(index.offsets[last] + index.lengths[last])
        digest = _span(stream, start, end-start, context)
        for i in range(last+1, index.field_count):
            if i % 256 == 0:
                context.check_cancelled()
            if index.sf_ids[i] in GRAPHICS:
                raise OrganizerError("Duplicate or additional resource definitions cannot be resolved safely.")
            if index.sf_ids[i] == include:
                data = payload(i)
                if len(data) != 14 or _name(data[:8]) != name or not index.in_page[i]:
                    raise OrganizerError("A resource reference is outside a page, unresolved or has extra controls.")
                pages.add(int(index.pages[i])+1)
    if not pages:
        raise OrganizerError("The selected resource has no direct page references.")
    return DirectGraphic(first, last, start, end, kind, name, include, frozenset(pages), digest, tuple(controls))


def graphic_replacement(left, right, kind, name):
    old, new = left.graphics, right.graphics
    if not all(item and item.name == name and item.kind == kind for item in (old, new)):
        raise OrganizerError("Choose the same active, named text resource in both files.")
    if old.digest == new.digest or old.controls != new.controls:
        raise OrganizerError("Resource text must differ while placement and local font controls stay identical.")
    label = "Overlay" if kind == "replace_overlay" else "Page Segment"
    change = {"resource_name": name, "resource_type": label, "affected_pages": len(old.pages),
              "original_resource_sha256": old.digest, "replacement_resource_sha256": new.digest,
              "original_resource_offset": old.start, "replacement_resource_offset": new.start}
    detail = (f"{label} {name} · {old.digest[:10]} → {new.digest[:10]} · {len(old.pages):,} affected pages"
              " · Check replacement text and font on the target printer")
    ranges = ((0, old.start), (new.start, new.end), (old.end, left.document.index.file_size))
    return ranges, (0, 1, 0), detail, change


def map_aliases(left, right, context):
    primary = set(left.document.analysis.medium_maps)
    secondary = set(right.document.analysis.medium_maps)
    conflicts = sorted(primary & secondary)
    if not 1 <= len(conflicts) <= 12:
        raise OrganizerError("Select 1–12 conflicting Medium Maps, or use ordinary complete Document merge.")
    used = primary | secondary
    aliases = {}
    serial = 1
    for name in conflicts:
        while f"Z{serial:07d}" in used:
            serial += 1
        aliases[name] = f"Z{serial:07d}"
        serial += 1
    return aliases


def map_fields(document, aliases, context):
    """Enumerate exact name slots only. Never rewrite text, tags or unrelated names."""
    index = document.index
    current = None
    matched = set()
    with document.path.open("rb") as stream:
        for i, field in enumerate(index.sf_ids):
            if i % 256 == 0:
                context.check_cancelled()
            if field not in (BMM, EMM, IMM):
                continue
            if index.lengths[i] != 17 or index.flags[i]:
                raise OrganizerError("Renaming requires plain named BMM, EMM and IMM fields.")
            offset = int(index.offsets[i]) + 9
            stream.seek(offset)
            name = _name(stream.read(8))
            if field == BMM:
                if current is not None:
                    raise OrganizerError("Nested Medium Maps cannot be renamed.")
                current = name
                matched.add(name)
            elif field == EMM:
                if current != name:
                    raise OrganizerError("Medium Map bracket names differ.")
                current = None
            if name in aliases:
                yield offset, name.ljust(8).encode("cp500"), aliases[name].encode("cp500")
    if current is not None or set(aliases) - matched:
        raise OrganizerError("Cannot locate every reviewed Medium Map definition.")


class AliasWriter:
    """Apply checked, fixed-width edits even when a name crosses a copy block."""
    def __init__(self, destination, digest, slots):
        self.output = destination
        self.digest = digest
        self.slots = iter(slots)
        self.slot = next(self.slots, None)
        self.position = self.count = 0

    def write(self, data):
        block = bytearray(data)
        end = self.position + len(block)
        while self.slot and self.slot[0] < end:
            start, old, new = self.slot
            a, b = max(start, self.position), min(start+8, end)
            target = slice(a-self.position, b-self.position)
            if block[target] != old[a-start:b-start]:
                raise OrganizerError("A reviewed Medium Map name changed.")
            block[target] = new[a-start:b-start]
            if b < start + 8:
                break
            self.count += 1
            self.slot = next(self.slots, None)
        self.digest.update(block)
        self.output.write(block)
        self.position = end

