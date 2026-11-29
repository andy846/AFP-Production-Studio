"""MO:DCA media analysis.

This module answers one question per page: which medium map does the
document ask for, and what does the AFP itself say about the media that
map implies?

The structures below mirror MO:DCA:

* a **form map** (BFM ... EFM) contains **medium maps** (BMM ... EMM),
* a medium map carries a **medium descriptor** (MDD) with the sheet
  extent, **medium copy count** (MCC) with the copy groups, **medium
  modification control** (MMC) with the device keywords, and
  **map media type** / **map media destination** (MMT / MMD) entries
  that name the paper and the destination,
* an **invoke medium map** (IMM) activates a medium map. An IMM inside a
  page bracket applies to that page; an IMM outside one applies to the
  pages that follow until another IMM supersedes it.

Nothing here resolves media against a printer. That is the job of the
printer profile, and it happens in :mod:`afpstudio.preflight.engine`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from afpstudio.viewer.index import (
    BDT,
    EDT,
    BFM,
    BMM,
    BNG,
    BRG,
    BRS,
    BPG,
    ENG,
    EFM,
    EMM,
    EPG,
    ERG,
    ERS,
    IMM,
    MCC,
    MDD,
    MMD,
    MMT,
    MMC,
    PGD,
    PMC,
    DocumentIndex,
    decode_ebcdic_name,
)

# Medium map keywords carried by MMC (MO:DCA medium modification control).
KWD_MEDIA_SOURCE_SELECTOR_FORMAT = 0xE0
KWD_MEDIA_SOURCE_SELECTOR = 0xE1
KWD_MEDIA_TYPE_LOCAL_ID_HIGH = 0xE8
KWD_MEDIA_TYPE_LOCAL_ID_LOW = 0xE9
KWD_MEDIA_DESTINATION_SELECTOR_HIGH = 0x90
KWD_MEDIA_DESTINATION_SELECTOR_LOW = 0x91
KWD_DUPLEX_CONTROL = 0xF4
KWD_MEDIUM_OVERLAY_LOCAL_ID = 0xF2

#: Triplet identifiers used by the media controls.
TRIPLET_FULLY_QUALIFIED_NAME = 0x02
TRIPLET_MEDIUM_MAP_PAGE_NUMBER = 0x56
TRIPLET_MEDIUM_ORIENTATION = 0x68

FQN_TYPE_MEDIA_TYPE = 0x11
FQN_TYPE_MEDIA_DESTINATION = 0x12

#: Duplex control values (MO:DCA medium modification control keyword 0xF4).
DUPLEX_CONTROL_NAMES = {
    0x01: "simplex",
    0x02: "duplex-long-edge",
    0x03: "duplex-short-edge",
}

#: Millimetres per unit for each MO:DCA unit base.
#: 0x00 means "units are ten inches", 0x01 "units are ten centimetres"
#: and 0x02 is a logical resolution ratio with no physical size.
UNIT_BASE_MM = {0x00: 254.0, 0x01: 100.0, 0x02: None}

UNIT_BASE_NAMES = {
    0x00: "tenths of an inch",
    0x01: "tenths of a centimetre",
    0x02: "logical resolution ratio",
}

ORIENTATIONS = {
    0x00: "portrait",
    0x01: "landscape",
    0x02: "reverse portrait",
    0x03: "reverse landscape",
    0x04: "portrait 90 degrees",
    0x05: "landscape 90 degrees",
}

# Layout evidence used by the read-only 1-up preview.
PGP1, PGP2 = 0xD3ACAF, 0xD3B1AF
SHEET_SPECIAL_FIELDS = frozenset({PGP2, PMC, 0xD3B1DF, 0xD3ABD8, 0xD3A088, 0xD3A7A8})

#: Fields the media walk needs. Everything else in the file is ignored.
MEDIA_FIELDS = frozenset(
    {
        BDT,
        EDT,
        BNG,
        ENG,
        BRG,
        ERG,
        BRS,
        ERS,
        BPG,
        BMM,
        EMM,
        EPG,
        BFM,
        EFM,
        IMM,
        MDD,
        MCC,
        MMC,
        MMT,
        MMD,
        PGD,
        PMC, PGP1,
    }
)


class MediaParseError(Exception):
    """Raised when a media control cannot be decoded."""


@dataclass
class MediumDescriptor:
    """The sheet extent declared by a medium descriptor."""

    x_unit_base: int
    y_unit_base: int
    x_units_per_unit_base: int
    y_units_per_unit_base: int
    x_extent: int
    y_extent: int
    flag: int

    @property
    def unit_base_name(self) -> str:
        return UNIT_BASE_NAMES.get(
            self.x_unit_base, f"unknown 0x{self.x_unit_base:02X}"
        )

    def _mm(self, extent: int, base: int, per_base: int) -> float | None:
        scale = UNIT_BASE_MM.get(base)
        if scale is None or per_base <= 0:
            return None
        return extent * scale / per_base

    @property
    def width_mm(self) -> float | None:
        if self.x_extent <= 0:
            # A zero extent means the medium does not state a size; it does
            # not mean a zero sized sheet.
            return None
        return self._mm(
            self.x_extent, self.x_unit_base, self.x_units_per_unit_base
        )

    @property
    def height_mm(self) -> float | None:
        if self.y_extent <= 0:
            return None
        return self._mm(
            self.y_extent, self.y_unit_base, self.y_units_per_unit_base
        )

    @property
    def size_known(self) -> bool:
        return self.width_mm is not None and self.height_mm is not None


@dataclass
class PageDescriptor:
    """The page presentation space declared by a page descriptor."""

    x_unit_base: int
    y_unit_base: int
    x_units_per_unit_base: int
    y_units_per_unit_base: int
    x_size: int
    y_size: int
    offset: int = 0

    def _mm(self, size: int, base: int, per_base: int) -> float | None:
        scale = UNIT_BASE_MM.get(base)
        if scale is None or per_base <= 0 or size <= 0:
            return None
        return size * scale / per_base

    @property
    def width_mm(self) -> float | None:
        return self._mm(
            self.x_size, self.x_unit_base, self.x_units_per_unit_base
        )

    @property
    def height_mm(self) -> float | None:
        return self._mm(
            self.y_size, self.y_unit_base, self.y_units_per_unit_base
        )

    @property
    def size_known(self) -> bool:
        return self.width_mm is not None and self.height_mm is not None


@dataclass
class CopyCountGroup:
    """One repeating group of a medium copy count."""

    starting_copy: int
    ending_copy: int
    mmc_identifier: int

    @property
    def copies(self) -> int:
        return max(0, self.ending_copy - self.starting_copy + 1)


@dataclass
class MediumModification:
    """The device keywords carried by a medium modification control."""

    identifier: int
    constant_data: int
    keywords: dict[int, list[int]] = field(default_factory=dict)

    def keyword(self, keyword_id: int) -> list[int]:
        return self.keywords.get(keyword_id, [])

    @property
    def duplex_control(self) -> int | None:
        values = self.keyword(KWD_DUPLEX_CONTROL)
        return values[0] if values else None

    @property
    def media_type_local_id(self) -> int | None:
        high = self.keyword(KWD_MEDIA_TYPE_LOCAL_ID_HIGH)
        low = self.keyword(KWD_MEDIA_TYPE_LOCAL_ID_LOW)
        if high and low:
            return (high[0] << 8) | low[0]
        return None

    @property
    def media_destination_local_id(self) -> int | None:
        high = self.keyword(KWD_MEDIA_DESTINATION_SELECTOR_HIGH)
        low = self.keyword(KWD_MEDIA_DESTINATION_SELECTOR_LOW)
        if high and low:
            return (high[0] << 8) | low[0]
        return None


@dataclass
class FormMapScope:
    """Physical identity and placement, including for a nameless BFM."""

    name: str | None
    offset: int
    placement: str
    resource_group_offset: int | None = None
    resource_offset: int | None = None
    document_id: str | None = None
    begin_valid: bool = False
    end_offset: int | None = None
    complete: bool = False


@dataclass
class MediumMapDefinition:
    """A medium map: one named choice of sheet and destination."""

    name: str
    offset: int
    form_map: str | None = None
    descriptor: MediumDescriptor | None = None
    copy_counts: list[CopyCountGroup] = field(default_factory=list)
    modification: MediumModification | None = None
    modifications: dict[int, MediumModification] = field(default_factory=dict)
    media_types: dict[int, str] = field(default_factory=dict)
    media_types_valid: bool = True
    media_destinations: dict[int, str] = field(default_factory=dict)
    form_scope: FormMapScope | None = None
    document_id: str | None = None
    complete: bool = False
    adjacent_imm_offset: int | None = None
    default_positions: list[bool] = field(default_factory=list)
    descriptor_controls: list[tuple[bool, int | None]] = field(default_factory=list)
    simple_begin: bool = False
    call_tray_copy_fields: list[tuple[int, list[CopyCountGroup], bool]] = field(default_factory=list)
    call_tray_modification_fields: list[tuple[int, MediumModification | None, bool]] = field(default_factory=list)

    @property
    def total_copies(self) -> int | None:
        """Number of copies the medium asks for, if it says so."""
        if not self.copy_counts:
            return None
        return sum(group.copies for group in self.copy_counts)

    @property
    def media_type_name(self) -> str | None:
        if not self.media_types:
            return None
        return next(iter(self.media_types.values()))

    @property
    def media_destination_name(self) -> str | None:
        if not self.media_destinations:
            return None
        return next(iter(self.media_destinations.values()))


@dataclass
class InvokeRecord:
    """An invocation of a medium map."""

    name: str
    offset: int
    page: int | None
    level: str
    in_page: bool = False
    medium_map_page_number: int | None = None
    orientation: str | None = None
    malformed: bool = False
    call_tray_valid: bool = True


@dataclass
class MediaAnalysis:
    """Everything the media walk learned about a document."""

    medium_maps: dict[str, MediumMapDefinition] = field(default_factory=dict)
    ambiguous_maps: set[str] = field(default_factory=set)
    invokes: list[InvokeRecord] = field(default_factory=list)
    form_maps: list[str] = field(default_factory=list)
    form_map_count: int = 0
    page_groups: dict[int, str] = field(default_factory=dict)
    page_descriptors: dict[int, PageDescriptor] = field(default_factory=dict)
    documents: int = 0
    warnings: list[dict] = field(default_factory=list)
    unsupported: list[dict] = field(default_factory=list)
    form_scopes: list[FormMapScope] = field(default_factory=list)
    medium_map_definitions: list[MediumMapDefinition] = field(default_factory=list)
    has_special_sheet_controls: bool = False
    has_unscoped_page_position: bool = False

    def definition(self, name: str) -> MediumMapDefinition | None:
        return self.medium_maps.get(name)


def _u16(data: bytes, off: int) -> int:
    return int.from_bytes(data[off : off + 2], "big")


def _u24(data: bytes, off: int) -> int:
    return int.from_bytes(data[off : off + 3], "big")


def parse_medium_descriptor(data: bytes) -> MediumDescriptor:
    """Decode an MDD payload (13 byte prefix)."""
    if len(data) < 13:
        raise MediaParseError("Medium descriptor is shorter than 13 bytes.")
    return MediumDescriptor(
        x_unit_base=data[0],
        y_unit_base=data[1],
        x_units_per_unit_base=_u16(data, 2),
        y_units_per_unit_base=_u16(data, 4),
        x_extent=_u24(data, 6),
        y_extent=_u24(data, 9),
        flag=data[12],
    )


def parse_copy_counts(data: bytes) -> list[CopyCountGroup]:
    """Decode an MCC payload (repeating groups of six bytes)."""
    groups: list[CopyCountGroup] = []
    pos = 0
    while pos + 6 <= len(data):
        groups.append(
            CopyCountGroup(
                starting_copy=_u16(data, pos),
                ending_copy=_u16(data, pos + 2),
                mmc_identifier=data[pos + 5],
            )
        )
        pos += 6
    return groups


def parse_page_descriptor(data: bytes, offset: int = 0) -> PageDescriptor:
    """Decode a PGD payload (12 byte prefix plus three reserved bytes)."""
    if len(data) < 12:
        raise MediaParseError("Page descriptor is shorter than 12 bytes.")
    return PageDescriptor(
        x_unit_base=data[0],
        y_unit_base=data[1],
        x_units_per_unit_base=_u16(data, 2),
        y_units_per_unit_base=_u16(data, 4),
        x_size=_u24(data, 6),
        y_size=_u24(data, 9),
        offset=offset,
    )


def parse_modification(data: bytes) -> MediumModification:
    """Decode an MMC payload (identifier, constant, then two byte keywords)."""
    if len(data) < 2:
        raise MediaParseError(
            "Medium modification control is shorter than 2 bytes."
        )
    keywords: dict[int, list[int]] = {}
    pos = 2
    while pos + 2 <= len(data):
        keyword_id = data[pos]
        parameter = data[pos + 1]
        keywords.setdefault(keyword_id, []).append(parameter)
        pos += 2
    return MediumModification(
        identifier=data[0], constant_data=data[1], keywords=keywords
    )


def _parse_map_entries(data: bytes, fqn_type: int, *, strict=False) -> dict[int, str]:
    """Decode an MMT or MMD payload into {local id: name}."""
    entries: dict[int, str] = {}
    pos = 0
    while pos + 8 <= len(data):
        group_length = _u16(data, pos)
        if group_length < 8 or pos + group_length > len(data):
            break
        local_id = data[pos + 2]
        group = data[pos + 8 : pos + group_length]
        name = _fqn_name(group, fqn_type)
        if strict and (not name or local_id in entries):
            raise MediaParseError("Incomplete or duplicate media type declaration.")
        if name:
            entries[local_id] = name
        pos += group_length
    if strict and (not entries or pos != len(data)):
        raise MediaParseError("Incomplete media type declaration.")
    return entries


def _fqn_name(group: bytes, fqn_type: int) -> str | None:
    """Find the media name inside a repeating group's triplets."""
    pos = 0
    while pos + 2 <= len(group):
        length = group[pos]
        triplet_id = group[pos + 1]
        if length < 2 or pos + length > len(group):
            break
        payload = group[pos + 2 : pos + length]
        if triplet_id == TRIPLET_FULLY_QUALIFIED_NAME and len(payload) >= 2:
            if payload[0] == fqn_type:
                return _decode_name(payload[2:])
        pos += length
    return None


def _decode_name(raw: bytes) -> str:
    """Decode a media name from an FQN payload."""
    try:
        text = raw.decode("cp500")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="replace").strip()
    return "".join(ch for ch in text if ch.isprintable()).strip()


def _name_of(data: bytes) -> str:
    if len(data) < 8:
        return ""
    return decode_ebcdic_name(data[:8])


def imm_triplets(data: bytes) -> list[tuple[int, bytes]]:
    """Triplets of an IMM payload, which starts with an eight byte name."""
    triplets: list[tuple[int, bytes]] = []
    pos = 8
    while pos + 2 <= len(data):
        length = data[pos]
        triplet_id = data[pos + 1]
        if length < 2 or pos + length > len(data):
            break
        triplets.append((triplet_id, bytes(data[pos + 2 : pos + length])))
        pos += length
    return triplets


def _begin_form_map_is_framed(data: bytes) -> bool:
    # An omitted name uses an empty payload. A present name occupies eight bytes.
    return not data or 8 + sum(len(payload) + 2 for _, payload in imm_triplets(data)) == len(data)


def _medium_map_page_number(triplets: list[tuple[int, bytes]]) -> int | None:
    for triplet_id, payload in triplets:
        if triplet_id == TRIPLET_MEDIUM_MAP_PAGE_NUMBER and len(payload) >= 4:
            return int.from_bytes(payload[:4], "big")
    return None


def _orientation(triplets: list[tuple[int, bytes]]) -> str | None:
    for triplet_id, payload in triplets:
        if triplet_id == TRIPLET_MEDIUM_ORIENTATION and payload:
            return ORIENTATIONS.get(payload[0], f"orientation 0x{payload[0]:02X}")
    return None


def analyse_media(index: DocumentIndex, path: Path, check_cancelled=None) -> MediaAnalysis:
    """Walk the media controls of an indexed document."""
    analysis = MediaAnalysis()
    form_map_stack: list[FormMapScope] = []
    medium_map_stack: list[MediumMapDefinition] = []
    page_group_stack: list[str] = []
    resource_groups: list[int] = []
    resources: list[int] = []
    closed_groups: dict[int, int] = {}
    closed_resources: dict[int, int] = {}
    first_document_offset: int | None = None
    document_id: str | None = None
    page = -1

    with path.open("rb") as handle:
        for i in range(index.field_count):
            if check_cancelled and i % 256 == 0:
                check_cancelled()
            sf_id = index.sf_ids[i]
            if sf_id in SHEET_SPECIAL_FIELDS or (sf_id == BPG and (index.flags[i] or index.lengths[i] not in (9, 17))):
                analysis.has_special_sheet_controls = True
            if sf_id == BPG:
                page += 1
                if page_group_stack:
                    analysis.page_groups[page] = page_group_stack[-1]
                continue
            if sf_id == ENG:
                if page_group_stack:
                    page_group_stack.pop()
                continue
            if sf_id not in MEDIA_FIELDS:
                continue

            offset = int(index.offsets[i])
            if sf_id == BRG:
                resource_groups.append(offset)
                continue
            if sf_id == BRS:
                resources.append(offset)
                continue
            if sf_id == ERG:
                if resource_groups:
                    closed_groups[resource_groups.pop()] = offset
                continue
            if sf_id == ERS:
                if resources:
                    closed_resources[resources.pop()] = offset
                continue

            handle.seek(offset + 9)
            data = handle.read(max(0, index.lengths[i] - 9))
            # An extended, segmented, or padded field needs separate payload handling.
            plain_payload = not (index.flags[i] & 0x31)

            if sf_id == BDT:
                if first_document_offset is None:
                    first_document_offset = offset
                analysis.documents += 1
                document_id = f"D{analysis.documents}"
                page_group_stack.clear()
            elif sf_id == EDT:
                document_id = None
                page_group_stack.clear()
            elif sf_id == BNG:
                name = index.token_at(i)
                if name:
                    page_group_stack.append(name)
            elif sf_id == BFM:
                name = index.token_at(i) or ""
                placement = "outside print-file prefix"
                if not analysis.documents and page == -1 and not form_map_stack:
                    if not resource_groups and not resources:
                        placement = "print-file prefix"
                    elif len(resource_groups) == len(resources) == 1:
                        placement = "print-file resource group"
                    elif not resource_groups and len(resources) == 1:
                        placement = "standalone resource envelope"
                if document_id and not resources and not resource_groups and not index.in_page[i]:
                    placement = "document-local form"
                scope = FormMapScope(
                    name=name or None, offset=offset, placement=placement,
                    resource_group_offset=resource_groups[-1] if resource_groups else None,
                    resource_offset=resources[-1] if resources else None,
                    document_id=document_id,
                    begin_valid=plain_payload and _begin_form_map_is_framed(data),
                )
                form_map_stack.append(scope)
                analysis.form_scopes.append(scope)
                analysis.form_map_count += 1
                if name:
                    analysis.form_maps.append(name)
            elif sf_id == EFM:
                if form_map_stack:
                    scope = form_map_stack.pop()
                    scope.end_offset = offset
                    end_name = _name_of(data)
                    scope.complete = (
                        scope.begin_valid and plain_payload and len(data) in (0, 8)
                        and (not end_name or end_name == scope.name or data[:2] == b"\xFF\xFF")
                        and scope.document_id == document_id and not index.in_page[i]
                        and not medium_map_stack
                        and scope.resource_offset == (resources[-1] if resources else None)
                        and scope.resource_group_offset == (resource_groups[-1] if resource_groups else None)
                    )
                else:
                    analysis.warnings.append({"code": "UNMATCHED_FORM_MAP_END", "offset": offset, "message": "End Form Map has no matching begin."})
            elif sf_id == BMM:
                name = index.token_at(i) or ""
                scope = form_map_stack[-1] if form_map_stack else None
                map_document = None
                if scope is not None:
                    if scope.placement == "document-local form":
                        map_document = scope.document_id
                elif not resources and not resource_groups and not index.in_page[i]:
                    map_document = document_id
                definition = MediumMapDefinition(
                    name=name, offset=offset, form_map=scope.name if scope else None,
                    form_scope=scope, document_id=map_document,
                    simple_begin=plain_payload and len(data) == 8,
                )
                medium_map_stack.append(definition)
                analysis.medium_map_definitions.append(definition)
                if name:
                    if name in analysis.medium_maps or name in analysis.ambiguous_maps:
                        analysis.medium_maps.pop(name, None)
                        analysis.ambiguous_maps.add(name)
                    else:
                        analysis.medium_maps[name] = definition
                else:
                    analysis.warnings.append(
                        {
                            "code": "MEDIUM_MAP_UNNAMED",
                            "offset": index.offsets[i],
                            "message": "A medium map was declared without a name.",
                        }
                    )
            elif sf_id == EMM:
                if medium_map_stack:
                    definition = medium_map_stack.pop()
                    end_name = _name_of(data)
                    definition.complete = plain_payload and (not end_name or end_name == definition.name)
                    if i + 1 < index.field_count and index.sf_ids[i + 1] == IMM:
                        definition.adjacent_imm_offset = int(index.offsets[i + 1])
            elif sf_id == PGP1:
                if medium_map_stack:
                    positions = medium_map_stack[-1].default_positions
                    positions.append(plain_payload and data == b"\0" * 6 and not index.in_page[i])
                else:
                    analysis.has_unscoped_page_position = True
            elif sf_id == MDD:
                if medium_map_stack:
                    extra = data[13:]
                    ordinary_orientation = (len(extra) == 3 and extra[:2] == bytes((3, TRIPLET_MEDIUM_ORIENTATION))
                                            and extra[2] in (0, 1))
                    medium_map_stack[-1].descriptor_controls.append((
                        plain_payload and not index.in_page[i] and (not extra or ordinary_orientation),
                        extra[2] if ordinary_orientation else None,
                    ))
                    try:
                        medium_map_stack[-1].descriptor = parse_medium_descriptor(
                            data
                        )
                    except MediaParseError as exc:
                        analysis.warnings.append(
                            {
                                "code": "MEDIUM_DESCRIPTOR_INVALID",
                                "offset": index.offsets[i],
                                "message": str(exc),
                            }
                        )
            elif sf_id == MCC:
                if medium_map_stack:
                    definition = medium_map_stack[-1]
                    definition.copy_counts = parse_copy_counts(data)
                    definition.call_tray_copy_fields.append(
                        (offset, definition.copy_counts, plain_payload and bool(data) and len(data) % 6 == 0)
                    )
            elif sf_id == PGD:
                if page >= 0 and index.in_page[i]:
                    try:
                        analysis.page_descriptors[page] = parse_page_descriptor(
                            data, index.offsets[i]
                        )
                    except MediaParseError as exc:
                        analysis.warnings.append(
                            {
                                "code": "PAGE_DESCRIPTOR_INVALID",
                                "offset": index.offsets[i],
                                "message": str(exc),
                            }
                        )
            elif sf_id == MMC:
                if medium_map_stack:
                    definition = medium_map_stack[-1]
                    try:
                        modification = parse_modification(data)
                        definition.modification = modification
                        definition.modifications[modification.identifier] = modification
                        definition.call_tray_modification_fields.append(
                            (offset, modification, plain_payload and len(data) % 2 == 0)
                        )
                    except MediaParseError as exc:
                        definition.call_tray_modification_fields.append((offset, None, False))
                        analysis.warnings.append(
                            {
                                "code": "MEDIUM_MODIFICATION_INVALID",
                                "offset": index.offsets[i],
                                "message": str(exc),
                            }
                        )
            elif sf_id == MMT:
                entries = _parse_map_entries(data, FQN_TYPE_MEDIA_TYPE)
                if medium_map_stack:
                    definition = medium_map_stack[-1]
                    try:
                        strict_entries = _parse_map_entries(data, FQN_TYPE_MEDIA_TYPE, strict=True)
                        if not plain_payload or strict_entries.keys() & definition.media_types.keys():
                            definition.media_types_valid = False
                    except MediaParseError:
                        definition.media_types_valid = False
                    definition.media_types.update(entries)
                else:
                    analysis.unsupported.append(
                        {
                            "code": "MEDIA_TYPE_OUTSIDE_MEDIUM_MAP",
                            "offset": index.offsets[i],
                            "message": (
                                "Map Media Type was found outside a medium map; "
                                "it was not attributed to one."
                            ),
                        }
                    )
            elif sf_id == MMD:
                entries = _parse_map_entries(data, FQN_TYPE_MEDIA_DESTINATION)
                if medium_map_stack:
                    medium_map_stack[-1].media_destinations.update(entries)
                else:
                    analysis.unsupported.append(
                        {
                            "code": "MEDIA_DESTINATION_OUTSIDE_MEDIUM_MAP",
                            "offset": index.offsets[i],
                            "message": (
                                "Map Media Destination was found outside a medium "
                                "map; it was not attributed to one."
                            ),
                        }
                    )
            elif sf_id == IMM:
                name = _name_of(data)
                triplets = imm_triplets(data)
                framed = 8 + sum(len(payload) + 2 for _, payload in triplets) == len(data)
                call_tray_valid = (
                    plain_payload and framed and not form_map_stack and not medium_map_stack
                    and not resource_groups and not resources
                )
                analysis.invokes.append(
                    InvokeRecord(
                        name=name,
                        offset=index.offsets[i],
                        page=page if index.in_page[i] else None,
                        level="page" if index.in_page[i] else "document",
                        in_page=bool(index.in_page[i]),
                        medium_map_page_number=_medium_map_page_number(triplets),
                        orientation=_orientation(triplets),
                        malformed=not name,
                        call_tray_valid=call_tray_valid,
                    )
                )

    print_start = first_document_offset
    if index.page_starts:
        first_page = index.page_starts[0]
        print_start = first_page if print_start is None else min(print_start, first_page)
    for scope in analysis.form_scopes:
        if not scope.complete or scope.placement == "document-local form":
            continue
        end = scope.end_offset
        if scope.resource_offset is not None:
            resource_end = closed_resources.get(scope.resource_offset)
            wrapper_end = (
                resource_end if scope.resource_group_offset is None
                else closed_groups.get(scope.resource_group_offset)
            )
            if end is None or resource_end is None or wrapper_end is None or not end < resource_end <= wrapper_end:
                scope.complete = False
                continue
            end = wrapper_end
        if scope.placement != "outside print-file prefix" and print_start is not None:
            scope.complete = end is not None and end < print_start
    return analysis


def load_form_definitions(path: Path) -> dict[str, MediumMapDefinition]:
    """Read an external form definition file and return its medium maps.

    Not every AFP carries its own form definition; print shops often keep
    the form definition in a separate file and reference it from the job
    ticket. Loading one here lets the preflight resolve a medium map that
    the document invokes but does not declare.
    """
    return analyse_external_form(path).medium_maps


def analyse_external_form(path: Path) -> MediaAnalysis:
    # Keep the whole external form alongside its legacy named-map index.
    from afpstudio.viewer.index import build_index

    path = Path(path)
    index = build_index(path)
    analysis = analyse_media(index, path)
    if analysis.ambiguous_maps:
        raise MediaParseError("External form definition contains duplicate medium map names.")
    return analysis
