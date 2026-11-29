"""Source evidence for the MMC E1 input-media selector."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from afpstudio.preflight.media import (
    KWD_MEDIA_SOURCE_SELECTOR,
    KWD_MEDIA_SOURCE_SELECTOR_FORMAT,
    KWD_MEDIA_TYPE_LOCAL_ID_HIGH,
    KWD_MEDIA_TYPE_LOCAL_ID_LOW,
    InvokeRecord,
    MediaAnalysis,
    MediumMapDefinition,
    MediumModification,
)

FORMAT_ONE_SELECTORS = frozenset({0x01, 0x02, 0x03, 0x04, 0x41, 0x64})


@dataclass(frozen=True)
class CallTrayEvidence:
    status: str
    selectors: tuple[int, ...]
    evidence: str
    definition: MediumMapDefinition | None = field(default=None, repr=False, compare=False)


def _definition_location(definition: MediumMapDefinition, source: str) -> str:
    scope = definition.form_scope
    location = []
    if scope is not None:
        location.append(f"FormDef {scope.name or '(unnamed)'} BFM @{scope.offset}")
        if scope.resource_group_offset is not None:
            location.append(f"BRG @{scope.resource_group_offset}")
        if scope.resource_offset is not None:
            location.append(f"BRS @{scope.resource_offset}")
        location.append(scope.placement)
    elif definition.document_id:
        location.append(f"document {definition.document_id}")
    location.append(f"BMM @{definition.offset} {definition.name or '(unnamed)'}")
    return source + " " + ", ".join(location)


def _distinct(values):
    return tuple(dict.fromkeys(values))


def _selector_formats(modification: MediumModification) -> tuple[tuple[int, ...], str]:
    explicit = _distinct(modification.keyword(KWD_MEDIA_SOURCE_SELECTOR_FORMAT))
    formats = explicit or (1,)
    label = "E0 format " + ", ".join(map(str, formats))
    if not explicit:
        label += " (default)"
    return formats, label


def _describe_selected(definition: MediumMapDefinition) -> CallTrayEvidence:
    scope = definition.form_scope
    if not definition.complete or (scope is not None and not scope.complete):
        return CallTrayEvidence("unresolved", (), "Incomplete FormDef or medium map brackets.")

    copy_fields = definition.call_tray_copy_fields
    if len(copy_fields) != 1:
        offsets = ", ".join(f"MCC @{offset}" for offset, _, _ in copy_fields)
        explanation = f"Multiple copy count fields ({offsets})" if offsets else "Missing MCC"
        return CallTrayEvidence("unresolved", (), f"{explanation}.")

    mcc_offset, groups, valid = copy_fields[0]
    location = f"MCC @{mcc_offset}"
    if not valid:
        return CallTrayEvidence("unresolved", (), f"{location}. Invalid MCC payload.")

    modifications = defaultdict(list)
    unknown_id = []
    for offset, modification, valid in definition.call_tray_modification_fields:
        if modification is None:
            unknown_id.append(f"invalid MMC @{offset}")
        else:
            modifications[modification.identifier].append((offset, modification, valid))

    evidence = []
    selectors = []
    unresolved = bool(unknown_id)
    conflict = False
    front = None
    for ordinal, group in enumerate(groups, start=1):
        side = "back" if front is not None else "front"
        start, end = group.starting_copy, group.ending_copy
        copies = f"copy {start}" if start == end else f"copies {start}-{end}"
        details = [f"subgroup {ordinal} {copies} {side}"]
        group_selectors = ()
        group_format = None
        media_type_override = False
        duplex = None

        if start < 1 or start > end:
            unresolved = True
            details.append("invalid copy range")

        if group.mmc_identifier == 0:
            details.append("MCC MMC ID 0 (no modification)")
        else:
            matches = modifications[group.mmc_identifier]
            if not matches:
                unresolved = True
                details.append(f"missing MMC ID {group.mmc_identifier}")
            if len(matches) > 1:
                conflict = True
                details.append(f"duplicate MMC ID {group.mmc_identifier}")
            raw = []
            for offset, modification, valid in matches:
                if not valid:
                    unresolved = True
                    details.append(f"invalid MMC @{offset} ID {group.mmc_identifier}")
                    continue
                values = _distinct(modification.keyword(KWD_MEDIA_SOURCE_SELECTOR))
                raw.extend(values)
                selector_text = "E1 " + ", ".join(map(str, values)) if values else "no E1"
                details.append(f"MMC @{offset} ID {group.mmc_identifier} {selector_text}")
                if values:
                    formats, label = _selector_formats(modification)
                    details.append(label)
                    if len(formats) > 1:
                        conflict = True
                    else:
                        group_format = formats[0]
                        if group_format not in (1, 2):
                            unresolved = True
                            details.append("unsupported E0 format")
                        elif (
                            group_format == 1 and any(value not in FORMAT_ONE_SELECTORS for value in values)
                            or group_format == 2 and 0 in values
                        ):
                            unresolved = True
                            details.append("reserved E1 selector value")

                if modification.keyword(KWD_MEDIA_TYPE_LOCAL_ID_HIGH) or modification.keyword(KWD_MEDIA_TYPE_LOCAL_ID_LOW):
                    media_type_override = True
                    media_type = modification.media_type_local_id
                    if media_type is None:
                        details.append("incomplete E8/E9 media type ID")
                    else:
                        details.append(f"E8/E9 media type ID {media_type} can override E1")

                if len(matches) == 1:
                    duplex = modification.duplex_control
            group_selectors = _distinct(raw)
            if len(group_selectors) > 1:
                conflict = True
            if group_selectors and media_type_override:
                unresolved = True
        selectors.extend(group_selectors)

        if front is not None:
            front_start, front_end, front_duplex, front_selectors, front_format, front_media_type = front
            if (start, end) != (front_start, front_end):
                unresolved = True
                details.append("copy range differs from paired front")
            if duplex is not None and duplex != front_duplex:
                conflict = True
                details.append("duplex control differs from paired front")
            if group_selectors and front_selectors:
                if group_selectors != front_selectors or group_format != front_format:
                    conflict = True
                    details.append("E1 or its format differs from paired front")
            if (group_selectors or front_selectors) and (media_type_override or front_media_type):
                unresolved = True
            front = None
        elif duplex in (2, 3):
            front = (start, end, duplex, group_selectors, group_format, media_type_override)
        elif duplex not in (None, 1):
            unresolved = True
            details.append(f"unknown duplex control {duplex}")
        evidence.append(", ".join(details))

    if front is not None:
        unresolved = True
        evidence.append("missing paired back subgroup")
    evidence.extend(unknown_id)

    if conflict:
        status = "conflict"
    elif unresolved:
        status = "unresolved"
    else:
        status = "declared" if selectors else "not_declared"
    return CallTrayEvidence(status, _distinct(selectors), f"{location}. " + " | ".join(evidence))


class CallTrayPlan:
    """Resolve only source-select evidence, independently of printer preflight."""

    def __init__(
        self,
        analysis: MediaAnalysis,
        external_definitions: dict[str, MediumMapDefinition],
        external_media: dict[Path, MediaAnalysis] | None = None,
    ):
        self._selected: dict[int, CallTrayEvidence] = {}
        self._locations: dict[int, str] = {}
        self._embedded_names = defaultdict(list)
        self._external_names = defaultdict(list)
        self._local_names = defaultdict(list)
        self._local_starts: dict[str, int] = {}
        self._default_forms: list[list[MediumMapDefinition]] = []
        self._sources: list[MediumMapDefinition] = []

        self._add(analysis.form_scopes, analysis.medium_map_definitions, "embedded")
        if external_media:
            for ordinal, (path, form) in enumerate(external_media.items(), start=1):
                source = f"external #{ordinal} ({path.name})"
                self._add(form.form_scopes, form.medium_map_definitions, source, external=True)
        elif external_definitions:
            scopes = {id(m.form_scope): m.form_scope for m in external_definitions.values() if m.form_scope}
            self._add(scopes.values(), external_definitions.values(), "external", external=True)

        self._last_invocation = None
        self._last_evidence = None
        if len(self._default_forms) == 1 and self._default_forms[0]:
            self._default_evidence = self._with_context(
                self._default_forms[0][0], "No IMM. First BMM of the only eligible FormDef"
            )
        else:
            self._default_evidence = CallTrayEvidence(
                "unresolved", (), "No IMM. An active FormDef could not be identified."
            )

    def _add(self, scopes, definitions, source, *, external=False):
        maps_by_scope = {}
        for scope in scopes:
            eligible = scope.placement in ("print-file prefix", "print-file resource group")
            if eligible or (external and scope.placement == "standalone resource envelope"):
                maps_by_scope[id(scope)] = []
        self._default_forms.extend(maps_by_scope.values())

        for definition in definitions:
            self._sources.append(definition)
            self._locations[id(definition)] = _definition_location(definition, source)
            self._selected[id(definition)] = _describe_selected(definition)
            scope = definition.form_scope
            if scope is not None and id(scope) in maps_by_scope:
                maps_by_scope[id(scope)].append(definition)
                names = self._external_names if external else self._embedded_names
                names[definition.name].append(definition)
            elif external and scope is None:
                self._external_names[definition.name].append(definition)
            elif not external and definition.document_id:
                self._local_names[(definition.document_id, definition.name)].append(definition)
                if scope is not None:
                    self._local_starts.setdefault(definition.document_id, definition.offset)

    def definitions(self):
        """Include raw declarations in every map, even unselected MMCs."""
        rows = []
        for definition in self._sources:
            raw = []
            offsets = []
            for offset, modification, valid in definition.call_tray_modification_fields:
                if modification is None or not valid:
                    continue
                values = _distinct(modification.keyword(KWD_MEDIA_SOURCE_SELECTOR))
                if values:
                    raw.extend(values)
                    _, format_label = _selector_formats(modification)
                    offsets.append(
                        f"MMC @{offset} ID {modification.identifier} E1 {', '.join(map(str, values))}, {format_label}"
                    )
            if raw:
                location = self._locations[id(definition)]
                selected = self._selected[id(definition)].evidence
                rows.append({
                    "medium_map": definition.name,
                    "selectors": list(_distinct(raw)),
                    "evidence": f"{location}. Raw declarations: {' | '.join(offsets)}. {selected}",
                })
        return rows

    def page(self, record: InvokeRecord | None, previous: InvokeRecord | None,
             document_id: str, page_offset: int) -> CallTrayEvidence:
        if record is None:
            local_start = self._local_starts.get(document_id)
            if local_start is not None and local_start < page_offset:
                return CallTrayEvidence("unresolved", (), "No IMM. A document-local medium map is present.")
            return self._default_evidence

        carried = record is previous
        key = (record.offset, document_id, carried)
        if key != self._last_invocation:
            self._last_evidence = self._invoked(record, document_id, carried)
            self._last_invocation = key
        return self._last_evidence

    def _invoked(self, record: InvokeRecord, document_id: str, carried: bool) -> CallTrayEvidence:
        prefix = "carried IMM" if carried else "Explicit IMM"
        invoke = f"{prefix} @{record.offset}"
        if record.malformed:
            return CallTrayEvidence("unresolved", (), f"{invoke}. No usable medium map name.")
        invoke += f" {record.name}"
        if not record.call_tray_valid:
            return CallTrayEvidence("unresolved", (), f"{invoke}. Invalid IMM framing or placement.")
        # Direct internal BMMs require an immediately following IMM with the same name.
        local = [
            definition for definition in self._local_names.get((document_id, record.name), ())
            if definition.adjacent_imm_offset == record.offset
            or (definition.form_scope is not None and definition.offset < record.offset)
        ]
        matches = local or self._embedded_names.get(record.name) or self._external_names.get(record.name) or ()
        if not matches:
            return CallTrayEvidence("unresolved", (), f"{invoke}. Medium map definition unavailable in scope.")
        if len(matches) > 1:
            locations = " | ".join(self._locations[id(definition)] for definition in matches)
            return CallTrayEvidence("conflict", (), f"{invoke}. Multiple matching definitions: {locations}.")
        return self._with_context(matches[0], invoke)

    def _with_context(self, definition: MediumMapDefinition, invoke: str) -> CallTrayEvidence:
        selected = self._selected[id(definition)]
        location = self._locations[id(definition)]
        return CallTrayEvidence(selected.status, selected.selectors, f"{invoke}. {location}. {selected.evidence}", definition)
