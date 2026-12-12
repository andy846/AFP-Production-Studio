"""Two-source AFP operations. Only validated native byte ranges enter the derived stream."""
import hashlib
from bisect import bisect_left
from dataclasses import dataclass

from afpstudio.comparison import visual_difference
from afpstudio.document_model.model import DocumentStore
from afpstudio.engineering.font_swap import CheckedView, font_replacement, font_scope
from afpstudio.engineering.native_resources import AliasWriter, graphic_replacement, map_aliases, map_fields
from afpstudio.engineering.organizer import MAX_GROUPS, GroupPlan, Organizer, OrganizerError, _media, _span
from afpstudio.preflight.media import KWD_MEDIA_SOURCE_SELECTOR
from afpstudio.services.sheet_preview import _copy_mode
from afpstudio.viewer.index import BMM, EMM, MMC


@dataclass(frozen=True, slots=True)
class PairPlan(GroupPlan):
    owners: tuple[int, ...]
    detail: str
    change: dict
    aliases: dict


def _resource(org, name, context):
    """Mask only E1 values on a copy for comparison. Copy original map bytes for output."""
    definition = org.document.analysis.definition(name)
    if not definition or not definition.complete or not definition.simple_begin:
        raise OrganizerError("Choose an unambiguous embedded Medium Map with the same name in both sources.")
    index = org.document.index
    start = definition.offset
    normalized = bytearray()
    selectors = set()
    with org.document.path.open("rb") as stream:
        stream.seek(start)
        for i in range(bisect_left(index.offsets, start), index.field_count):
            context.check_cancelled()
            field = index.sf_ids[i]
            if (index.flags[i] or len(normalized) + index.lengths[i] > 1024 * 1024
                    or (field == BMM and normalized) or index.offsets[i] != start + len(normalized)):
                break
            data = bytearray(stream.read(index.lengths[i]))
            if len(data) != index.lengths[i]:
                break
            if field == MMC:
                values = [p+1 for p in range(11, len(data)-1, 2) if data[p] == KWD_MEDIA_SOURCE_SELECTOR]
                if len(values) != 1 or len(data) % 2 != 1:
                    raise OrganizerError("Every MMC must carry exactly one explicit CALL TRAY selector.")
                selectors.add(data[values[0]])
                data[values[0]] = 0
            normalized.extend(data)
            if field == EMM:
                end = start + len(normalized)
                if end > org.prefix_end or len(selectors) != 1:
                    break
                return start, end, normalized, selectors.pop(), _span(stream, start, end-start, context)
    raise OrganizerError("Cannot verify a bounded, single-tray Medium Map before the first group.")


def _replacement(left, right, name, context):
    if not isinstance(name, str) or not 1 <= len(name) <= 8:
        raise OrganizerError("Select the exact embedded Medium Map name to replace.")
    start, end, before, old, old_hash = _resource(left, name, context)
    a, b, after, new, new_hash = _resource(right, name, context)
    if before != after or old == new:
        raise OrganizerError("Only a CALL TRAY change is allowed. Check map name, size, sides and copy controls.")
    affected = 0
    for source, selector in ((left, old), (right, new)):
        count = 0
        for page in source.document.preflight.pages:
            context.check_cancelled()
            if page.medium_map == name:
                if page.requested.call_tray_selectors != (selector,) or page.requested.call_tray_status != "declared":
                    raise OrganizerError("The selected map has an unresolved tray assignment.")
                count += 1
        if not count:
            raise OrganizerError("The selected Medium Map must be active in both files.")
        if source is left:
            affected = count
    change = {"medium_map": name, "old_selector": old, "new_selector": new, "affected_pages": affected,
              "original_map_sha256": old_hash, "replacement_map_sha256": new_hash,
              "original_map_offset": start, "replacement_map_offset": a}
    detail = f"{name} · CALL TRAY {old} (0x{old:02X}) → {new} (0x{new:02X}) · {affected:,} affected pages"
    return ((0, start), (a, b), (end, left.document.index.file_size)), (0, 1, 0), detail, change


def _complete_documents(org, context):
    doc = org.document
    rows = org.document_rows()
    if not rows or len(rows) != len(org.documents) or sum(g.last-g.first+1 for g in rows) != doc.index.page_count:
        raise OrganizerError("Only full, nonempty Document brackets may be joined.")
    org.document_plan([row.number for row in rows], "documents", context)
    analysis = doc.analysis
    if (analysis.warnings or analysis.unsupported or analysis.ambiguous_maps or analysis.has_special_sheet_controls
            or any(not form.complete for form in analysis.form_scopes)
            or any(entry.malformed or not entry.call_tray_valid or entry.orientation is not None
                   or entry.medium_map_page_number is not None for entry in analysis.invokes)):
        raise OrganizerError("The Document media definitions or invocations are incomplete.")
    for definition in analysis.medium_map_definitions:
        if (not definition.complete or not definition.simple_begin or _copy_mode(definition) != "simplex"
                or len(definition.descriptor_controls) != 1 or not definition.descriptor_controls[0][0]):
            raise OrganizerError("Complete Document merging requires verified single-copy simplex media.")
    for page in doc.preflight.pages:
        context.check_cancelled()
        request = page.requested
        if (request.definition_source != "document" or request.duplex != "simplex"
                or request.call_tray_status in {"unresolved", "conflict"}
                or None in (request.page_width_mm, request.page_height_mm,
                            request.medium_width_mm, request.medium_height_mm)
                or request.page_width_mm > request.medium_width_mm + 1
                or request.page_height_mm > request.medium_height_mm + 1):
            raise OrganizerError("Each Document page needs its own verified simplex media and dimensions.")
    return rows


def pair_plan(left, right, kind, name, context):
    aliases = {}
    documents = kind in {"merge_documents", "merge_rename"}
    for source in (left, right):
        source.document.check_sources()
        if not documents and kind != "replace_font" and source.reason:
            raise OrganizerError(source.reason)
    if left.source_digest == right.source_digest:
        raise OrganizerError("Choose two different AFP inputs.")
    if documents:
        if kind == "merge_documents" and left.document.analysis.medium_maps.keys() & right.document.analysis.medium_maps.keys():
            raise OrganizerError("Medium Map names conflict. Use group merge for identical document headers.")
        groups = _complete_documents(left, context) + _complete_documents(right, context)
        if len(groups) > 500:
            raise OrganizerError("Merge at most 500 complete Documents.")
        ranges = ((0, left.document.index.file_size), (0, right.document.index.file_size))
        owners, change = (0, 1), {}
        detail = f"Current file ({len(left.documents)} documents) → second file ({len(right.documents)} documents)"
        if kind == "merge_rename":
            aliases = map_aliases(left, right, context)
            count = sum(1 for _ in map_fields(right.document, aliases, context))
            names = [f"{old} → {new}" for old, new in aliases.items()]
            detail += " · Second AFP only · " + ", ".join(names) + " · Recheck printer profile mappings"
            change = {"medium_map_aliases": names, "renamed_fields": count}
    elif kind == "merge":
        if len(left.groups) + len(right.groups) > MAX_GROUPS:
            raise OrganizerError("The combined group count exceeds 50,000.")
        # A single shared document header. No map renaming or resource shadowing.
        signatures = []
        for source in (left, right):
            if source.prefix_end + 17 != source.initial_end:
                raise OrganizerError("Each initial Medium Map must immediately precede its first group.")
            with source.document.path.open("rb") as stream:
                signatures.append(_span(stream, 0, source.prefix_end, context))
        if signatures[0] != signatures[1]:
            raise OrganizerError("Document headers or media resources differ. Resolve conflicts before joining groups.")
        last = left.groups[-1]
        first, _, mode = left.media[last.first]
        if mode != "simplex" and (last.last - first + 1) % 2:
            raise OrganizerError("The first file ends on an incomplete duplex sheet.")
        ranges = ((0, int(left.document.index.offsets[-1])),
                  (right.prefix_end, int(right.document.index.offsets[-1])),
                  (int(left.document.index.offsets[-1]), left.document.index.file_size))
        owners, groups = (0, 1, 0), left.groups + right.groups
        detail = f"Current file ({len(left.groups):,} groups) → second file ({len(right.groups):,} groups)"
        change = {}
    elif kind == "replace_font":
        ranges, owners, detail, change = font_replacement(left, right, name, context)
        groups = left.document_rows()
    elif kind in {"replace_overlay", "replace_segment"}:
        ranges, owners, detail, change = graphic_replacement(left, right, kind, name)
        groups = left.groups
    elif kind == "replace":
        ranges, owners, detail, change = _replacement(left, right, name, context)
        groups = left.groups
    else:
        raise OrganizerError("Unknown cross-file operation.")
    digest = left._plan_digest(kind, [right.source_digest, right.codec, ranges, change])
    return PairPlan(groups, ranges, digest, kind, owners, detail, change, aliases)


def write_pair(left, right, plan, destination, context):
    context.progress(.02, "Checking both source snapshots")
    sources = (left, right)
    approved = [source._approved_ranges(
        [span for owner, span in zip(plan.owners, plan.ranges, strict=True) if owner == n], context
    ) for n, source in enumerate(sources)]
    digest = hashlib.sha256()
    with destination.open("xb") as output:
        for owner, (start, end) in zip(plan.owners, plan.ranges, strict=True):
            with sources[owner].document.path.open("rb") as stream:
                if owner == 1 and plan.aliases:
                    writer = AliasWriter(output, digest, map_fields(right.document, plan.aliases, context))
                    copied = _span(stream, start, end-start, context, writer)
                    if writer.slot or writer.count != plan.change["renamed_fields"]:
                        raise OrganizerError("Medium Map rewrite count did not match review.")
                else:
                    copied = _span(stream, start, end-start, context, output, digest)
            if copied != approved[owner][start, end]:
                raise OrganizerError("A reviewed source range changed during output.")
    context.progress(.4, "Checking group order, media and sheet boundaries")
    store = DocumentStore()
    doc = store.open(destination, check_cancelled=context.check_cancelled, require_explicit_pages=True)
    try:
        doc.renderer.codepage = left.codec
        reopened = Organizer(doc, context)
        documents = plan.mode in {"merge_documents", "merge_rename"}
        font = plan.mode == "replace_font"
        rows = _complete_documents(reopened, context) if documents else reopened.groups
        views = left.document, doc
        if font:
            rows = reopened.document_rows()
            old, new = (font_scope(org, plan.change["resource_name"], context) for org in (left, reopened))
            if (new.digest != plan.change["replacement_resource_sha256"] or new.used != old.used
                    or new.header != old.header):
                raise OrganizerError("The staged font does not match the approved replacement.")
            views = CheckedView(left.document, old.fonts), CheckedView(doc, new.fonts)
        if ((not documents and not font and reopened.reason) or len(rows) != len(plan.groups) or doc.index.page_count != plan.pages
                or doc.preflight.file_digest != digest.hexdigest()):
            raise OrganizerError("The derived file failed structural or byte verification.")
        samples = {1 + i * (plan.pages - 1) // 11 for i in range(12)}
        if documents or plan.mode == "merge":
            boundary = left.document.index.page_count
            samples.update((boundary, boundary+1))
        graphic = plan.mode in {"replace_overlay", "replace_segment"}
        changed_samples = []
        if font:
            samples.add(plan.change["first_changed_outline_page"])
        if graphic:
            views = CheckedView(left.document), CheckedView(doc)
            actual = reopened.graphics
            if (not actual or actual.digest != right.graphics.digest or actual.pages != left.graphics.pages
                    or actual.kind != plan.mode):
                raise OrganizerError("The replacement definition or affected pages changed.")
            samples.update((min(actual.pages), max(actual.pages)))
        if plan.mode == "replace":
            changed = [i for i, page in enumerate(doc.preflight.pages, 1) if page.medium_map == plan.change["medium_map"]]
            if len(changed) != plan.change["affected_pages"]:
                raise OrganizerError("The affected page count changed.")
            samples.update((changed[0], changed[-1]))
        split = len(left.documents) if documents or font else len(left.groups)
        for n, (src, out) in enumerate(zip(plan.groups, rows, strict=True)):
            source = left if n < split else right
            if src.name != out.name or src.last-src.first != out.last-out.first:
                raise OrganizerError("A group boundary changed.")
            for delta in range(src.last-src.first+1):
                context.check_cancelled()
                number = out.first + delta
                before = source.document.preflight.pages[src.first+delta-1]
                expected = _media(before)
                if source is right and plan.aliases:
                    expected["medium_map"] = plan.aliases.get(before.medium_map, before.medium_map)
                if plan.mode == "replace" and before.medium_map == plan.change["medium_map"]:
                    expected["call_tray_selectors"] = [plan.change["new_selector"]]
                if _media(doc.preflight.pages[number-1]) != expected:
                    raise OrganizerError(f"Unexpected media at output page {number}.")
                if number in samples:
                    context.progress(.5 + .45 * number / plan.pages, "Comparing sample pages")
                    size = (before.requested.page_width_mm, before.requested.page_height_mm)
                    _, comparison = visual_difference(*(views if graphic or font else (source.document, doc)),
                                                      src.first+delta, number,
                                                      size, None, context.check_cancelled)
                    if font:
                        if comparison["changed_pixels"]:
                            changed_samples.append(number)
                    elif graphic and number in actual.pages:
                        if not comparison["changed_pixels"]:
                            raise OrganizerError(f"No visible replacement at output page {number}.")
                        changed_samples.append(number)
                    elif comparison["changed_pixels"]:
                        raise OrganizerError(f"Rendering changed at output page {number}.")
        if font and not changed_samples:
            raise OrganizerError("No visible font change could be verified.")
        for source in sources:
            source.document.check_sources()
        return {"sha256": digest.hexdigest(), "bytes": destination.stat().st_size, "pages": plan.pages,
                ("documents" if documents or font else "groups"): len(plan.groups),
                "plan_sha256": plan.digest, "peer_sha256": right.source_digest,
                "visual_sample_pages": sorted(samples), "verification": "two_sources_ranges_media_and_visual_sample",
                **({"changed_sample_pages": changed_samples} if graphic or font else {}), **plan.change}
    finally:
        store.close(doc.document_id)
