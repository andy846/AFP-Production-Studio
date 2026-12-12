"""Single-face native replacement with exhaustive input character checks."""
from dataclasses import dataclass

from afpstudio.engineering.conversion import validate_svg
from afpstudio.engineering.inline_fonts import InlineFonts, _font_name
from afpstudio.engineering.native_resources import _name
from afpstudio.engineering.organizer import OrganizerError, _span
from afpstudio.engineering.pdf_export import _diagnostics
from afpstudio.viewer.index import BDT, BOC, EDT, EOC
from afpstudio.viewer.renderer import PageResourceCache

_PAGE = (0xD3A8AF, 0xD3A6AF, 0xD3ABC3, 0xD3A69B, 0xD3A89B, 0xD3EE9B, 0xD3A99B, 0xD3A9AF)


@dataclass
class FontScope:
    start: int
    end: int
    header: bytes
    digest: str
    fonts: InlineFonts
    used: dict


def _run(payload):
    """One directly positioned, horizontal UTF-16BE run with explicit local ID 1."""
    if (len(payload) < 17 or payload[:4] != b"\x2b\xd3\x04\xc7" or payload[6:8] != b"\x04\xd3"
            or payload[10:13] != b"\x03\xf1\x01" or payload[13] != len(payload)-13 or payload[14] != 0xDA):
        raise OrganizerError("Only one directly positioned Unicode run per page is supported for font replacement.")
    try:
        text = payload[15:].decode("utf-16-be")
    except UnicodeError as exc:
        raise OrganizerError("Invalid Unicode text in a font reference.") from exc
    if not text.isprintable() or not text.strip() or any(ord(c) > 65535 for c in text):
        raise OrganizerError("Unverified character in a font reference.")
    return text


def font_scope(org, name, context):
    doc = org.document
    index = doc.index
    rows = org.document_rows()
    if (index.input_format != "standard" or doc.external_media or not org.complete or not doc.preflight.parse_complete
            or len(rows) != 1 or rows[0].first != 1 or rows[0].last != index.page_count
            or not 1 <= index.page_count <= 10000 or index.field_count < 13
            or index.sf_ids[0] != BDT or index.offsets[0] or index.sf_ids[-1] != EDT
            or index.lengths[0] > 17 or index.lengths[-1] > 17 or index.sf_ids[1] != BOC or any(index.flags)):
        raise OrganizerError("Choose one standard Document with a single direct inline TrueType font.")
    used = {}
    with doc.path.open("rb") as stream:
        def payload(i):
            stream.seek(index.offsets[i]+9)
            return stream.read(index.lengths[i]-9)

        start = int(index.offsets[1])
        header = payload(1)
        face = _font_name(header)
        if not face or _name(header[:8]) != name or not face.isprintable() or len(face.encode("utf-16-be")) > 251:
            raise OrganizerError("The selected object is not the named inline Unicode font.")
        i = 2
        while i < index.field_count and index.sf_ids[i] == 0xD3EE92:
            context.check_cancelled()
            i += 1
        if (i >= index.field_count or index.sf_ids[i] != EOC or payload(i) != header[:8]
                or index.field_count != i + 2 + len(_PAGE)*index.page_count):
            raise OrganizerError("Expected one named font container and plain text pages without other resources.")
        i += 1
        end = int(index.offsets[i])
        digest = _span(stream, start, end-start, context)
        encoded = face.encode("utf-16-be")
        link = bytes([len(encoded)+4, 2, 0xDE, 0]) + encoded + b"\x05\x02\xbe\x00\x01"
        for page in range(1, index.page_count+1):
            context.check_cancelled()
            if tuple(index.sf_ids[i:i+len(_PAGE)]) != _PAGE:
                raise OrganizerError("Expected plain text pages with one explicit Unicode mapping per page.")
            mapping = payload(i+2)
            if (len(mapping) != 18+len(link) or int.from_bytes(mapping[:2], "big") != len(mapping)
                    or mapping[2:6] != b"\x10\x8b\x00\x20" or mapping[18:] != link
                    or payload(i+4) != payload(i+6) or index.lengths[i+4] > 17
                    or index.lengths[i] > 17 or index.lengths[i+7] > 17):
                raise OrganizerError("Font mapping or page brackets cannot be verified.")
            for char in _run(payload(i+5)):
                used.setdefault(char, page)
            if len(used) > 2048:
                raise OrganizerError("The font verification limit is 2,048 distinct characters.")
            i += len(_PAGE)
    fonts = InlineFonts(doc.path, index, context.check_cancelled)
    if not fonts.faces.get(face):
        raise OrganizerError("The embedded static TrueType face cannot be verified.")
    return FontScope(start, end, header, digest, fonts, used)


def font_replacement(left, right, name, context):
    old = font_scope(left, name, context)
    new = font_scope(right, name, context)
    if old.header != new.header or old.digest == new.digest:
        raise OrganizerError("Choose a different font with the same object header and face name.")
    a, b = (next(iter(item.fonts.faces.values())) for item in (old, new))
    if a.units != b.units:
        raise OrganizerError("The replacement glyph units differ.")
    changed = set()
    for char, page in old.used.items():
        context.check_cancelled()
        x, y = a.glyph(char), b.glyph(char)
        if not x or not y or x[1] != y[1] or a.metrics[a.mapping[ord(char)]] != b.metrics[b.mapping[ord(char)]]:
            raise OrganizerError(f"Missing glyph or differing glyph metrics for U+{ord(char):04X} on page {page}.")
        if x[0] != y[0]:
            changed.add(page)
    if not changed:
        raise OrganizerError("No used glyph has a different outline.")
    changes = {"resource_name": name, "resource_type": "TrueType", "verified_characters": len(old.used),
               "original_resource_sha256": old.digest, "replacement_resource_sha256": new.digest,
               "first_changed_outline_page": min(changed), "affected_pages": left.document.index.page_count}
    detail = (f"TrueType {name} · {old.digest[:10]} → {new.digest[:10]} · {len(old.used)} characters checked"
              f" · Check changed outlines from page {min(changed)}")
    ranges = ((0, old.start), (new.start, new.end), (old.end, left.document.index.file_size))
    return ranges, (0, 1, 0), detail, changes


class CheckedView:
    """Give the visual comparator the embedded outlines and reject omitted content."""
    def __init__(self, doc, fonts=None):
        self.doc = doc
        self.resources = PageResourceCache(doc.path, doc.index, inline_fonts=fonts) if fonts else None

    def page_svg(self, page, cache):
        svg = self.doc.page_svg(page, resources=self.resources)
        root = validate_svg(svg)
        issues = _diagnostics(root)
        if any(issue["impact"] == "omission" for issue in issues) or self.resources and (
                issues or not root.findall(".//{*}use") or root.findall(".//{*}text")):
            raise OrganizerError(f"The resource preview cannot be verified on page {page+1}.")
        return svg

