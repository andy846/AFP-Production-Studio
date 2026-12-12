"""Native group plans and verified, byte-preserving AFP exports."""
from __future__ import annotations

import hashlib
import json
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass

from afpstudio.comparison import visual_difference
from afpstudio.document_model.model import DocumentStore
from afpstudio.document_model.structure import TLE, build_structure_index
from afpstudio.engineering.documents import DocumentOperationError, document_parts
from afpstudio.preflight.media import KWD_MEDIA_SOURCE_SELECTOR
from afpstudio.services.quick_index import _tag_result
from afpstudio.services.sheet_preview import layout_for_pages
from afpstudio.viewer.index import BDT, BNG, EDT, ENG, IMM, MMC
from afpstudio.viewer.resources import resource_dependencies

MAX_GROUPS = 50_000
WINDOW = 100
_MEDIA_FIELDS = {0xD3A8CD, 0xD3A9CD, 0xD3A8CC, 0xD3A9CC, 0xD3ACAF,
                 0xD3A688, 0xD3AB88, 0xD3ABCD, 0xD3ABCC, 0xD3A288, MMC}
_PAGE_FIELDS = {0xD3A8AF, 0xD3A9AF, 0xD3A6AF, 0xD3A8C9, 0xD3A9C9,
                0xD3A89B, 0xD3A99B, 0xD3A69B, 0xD3EE9B, 0xD3EEEE, TLE}


class OrganizerError(ValueError):
    """A diagnostic safe to display without revealing document contents."""


@dataclass(frozen=True, slots=True)
class Group:
    number: int
    offset: int
    name: str | None
    document: int
    first: int
    last: int
    nested: bool

    def row(self):
        return {"number": self.number, "offset": self.offset, "name": self.name,
                "document": self.document, "first": self.first, "last": self.last,
                "nested": self.nested}


@dataclass(frozen=True, slots=True)
class GroupPlan:
    groups: tuple[Group, ...]
    ranges: tuple[tuple[int, int], ...]
    digest: str
    mode: str

    @property
    def pages(self):
        return sum(group.last - group.first + 1 for group in self.groups)


def resource_inventory(document, context):
    context.check_cancelled()
    observed = resource_dependencies(
        document.index, document.path, inventory=document.resource_inventory,
        check_cancelled=context.check_cancelled,
    )
    rows = [{**item, "role": role} for role, items in (
        ("Definition", observed["definitions"]), ("Reference", observed["references"]),
        ("Finding", observed["warnings"]),
    ) for item in items]
    definitions = _resource_spans(document, observed["definitions"], context)
    by_name = _resource_names(definitions, observed["definitions"])
    for row in rows:
        if row["role"] == "Definition":
            signature = definitions.get(row["offset"])
            candidates = by_name[(row["kind"], row["name"])]
            row["status"] = ("Different bytes under this name" if len(candidates) > 1 else
                             "Bounded embedded definition" if signature else "Embedded scope unverified")
            if signature:
                row["bytes"], row["sha256"] = signature
    from afpstudio.engineering.inline_fonts import _font_name
    index = document.index
    with document.path.open("rb") as stream:
        for i, field in enumerate(index.sf_ids):
            if i % 256 == 0:
                context.check_cancelled()
            if field != 0xD3A892 or index.flags[i] or index.in_page[i]:
                continue
            stream.seek(index.offsets[i]+9)
            payload = stream.read(index.lengths[i]-9)
            if _font_name(payload):
                rows.append({"role": "Definition", "kind": "truetype", "offset": int(index.offsets[i]),
                             "name": payload[:8].decode("cp500").rstrip(" "),
                             "status": "Inline TrueType · Review to check mapping and metrics"})
            if len(rows) >= 10000:
                break
    for definition in document.analysis.medium_map_definitions:
        rows.append({"role": "Definition", "kind": "medium map", "name": definition.name,
                     "offset": definition.offset, "status": ("Definition read" if definition.complete else
                                                               "Partial definition")})
    for form in document.analysis.form_scopes:
        rows.append({"role": "Definition", "kind": "FormDef", "name": form.name, "offset": form.offset,
                     "status": "Definition read" if form.complete else "Partial definition"})
    for invoke in document.analysis.invokes:
        rows.append({"role": "Reference", "kind": "medium map", "name": invoke.name,
                     "offset": invoke.offset, "status": "Use Media for effective FormDef and CALL TRAY"})
    for ordinal, analysis in enumerate(document.external_media.values(), 1):
        for form in analysis.form_scopes:
            rows.append({"role": "External FormDef", "kind": "FormDef", "name": form.name,
                         "offset": form.offset, "source": ordinal,
                         "status": "Definition read" if form.complete else "Partial definition"})
        for definition in analysis.medium_map_definitions:
            rows.append({"role": "External FormDef", "kind": "medium map", "name": definition.name,
                         "offset": definition.offset, "source": ordinal,
                         "status": "Definition read" if definition.complete else "Partial definition"})
    document.check_sources()
    return sorted(rows, key=lambda row: (row.get("source", 0), row.get("offset") or 0)), observed["coverage"]


def _resource_names(spans, definitions):
    names = defaultdict(set)
    for definition in definitions:
        if signature := spans.get(definition["offset"]):
            names[definition["kind"], definition["name"]].add(signature)
    return names


def _resource_spans(document, definitions, context):
    index = document.index
    targets = {item["offset"] for item in definitions}
    if not targets:
        return {}
    spans = {}
    stack = []
    digest_budget = min(index.file_size, 512 * 1024 * 1024)
    with document.path.open("rb") as source:
        for i, field in enumerate(index.sf_ids):
            if i % 256 == 0:
                context.check_cancelled()
            category = field & 0xFFFF00
            offset = int(index.offsets[i])
            if category == 0xD3A800:
                if len(stack) >= 64:
                    break
                stack.append((field, offset, not index.flags[i]))
            elif category == 0xD3A900:
                if not stack or stack[-1][0] != field - 0x100:
                    stack.clear()
                    continue
                _, start, plain = stack.pop()
                if start in targets and plain and not index.flags[i]:
                    size = offset + int(index.lengths[i]) - start
                    if size <= digest_budget:
                        spans[start] = (size, _span(source, start, size, context))
                        digest_budget -= size
    return spans


def _copy_details(definition, mode):
    groups = definition.call_tray_copy_fields[0][1]
    selectors = {mod.identifier: mod.keyword(KWD_MEDIA_SOURCE_SELECTOR)
                 for _, mod, _ in definition.call_tray_modification_fields}
    stride = 1 if mode == "simplex" else 2
    if len(groups) > 32 * stride:
        raise OrganizerError("Review at most 32 copy ranges in one Medium Map.")
    details = []
    for i in range(0, len(groups), stride):
        group = groups[i]
        values = selectors[group.mmc_identifier]
        if stride == 2 and not values:
            values = selectors[groups[i+1].mmc_identifier]
        span = str(group.starting_copy)
        if group.starting_copy != group.ending_copy:
            span += f"–{group.ending_copy}"
        details.append(f"{span} → {values[0] if values else 'not declared'}")
    return groups[-1].ending_copy, ", ".join(details)


class Organizer:
    def __init__(self, document, context, settings_fingerprint=""):
        self.document = document
        self.source_digest = document.preflight.file_digest
        self.settings_fingerprint = settings_fingerprint
        self.codec = document.renderer.codepage or "cp500"
        result = build_structure_index(
            document.path, document.index, max_items=2 * MAX_GROUPS + 1,
            verified_codec=self.codec, include_tags=False, check_cancelled=context.check_cancelled,
        )
        self.complete = result["complete"] and document.parse_complete
        scopes = result["scopes"]
        self.groups = tuple(Group(number, scope.offset, scope.name, scope.document_id,
                                  scope.first_page, scope.last_page, scope.parent.field == BNG)
                            for number, scope in enumerate(scopes.groups, 1)
                            if scope.verified and scope.first_page is not None and scope.parent)
        self.by_number = {group.number: group for group in self.groups}
        self.documents = scopes.documents
        self.mode, self.reason = None, ""
        self._tag_query = None
        try:
            self._check_eligibility(context)
        except OrganizerError as error:
            self.reason = str(error)

    def _check_eligibility(self, context):
        index = self.document.index
        if not self.complete or len(self.documents) != 1 or len(self.groups) > MAX_GROUPS:
            raise OrganizerError("Group export needs one completely indexed AFP Document.")
        if index.input_format != "standard" or self.document.external_media:
            raise OrganizerError("Group export needs standard AFP with its own FormDef.")
        if not self.groups or any(group.nested for group in self.groups):
            raise OrganizerError("Group export needs complete, unnested Page Groups.")
        if index.sf_ids[0] != BDT or index.sf_ids[-1] != EDT or int(index.offsets[0]) != 0:
            raise OrganizerError("Print-file headers or trailers need separate validation.")
        self.group_ranges = self._check_ranges(context)
        self._index_media(context)

    def _index_media(self, context):
        doc = self.document
        analysis, index = doc.analysis, doc.index
        if (not analysis.invokes or analysis.ambiguous_maps or analysis.warnings or analysis.unsupported
                or analysis.documents != 1 or not doc.preflight.parse_complete):
            raise OrganizerError("A complete document with unambiguous, explicit Medium Maps is required.")
        starts = {group.offset: group for group in self.groups}
        runs = []
        for n, entry in enumerate(analysis.invokes):
            context.check_cancelled()
            pos = bisect_left(index.offsets, entry.offset)
            if (entry.malformed or not entry.call_tray_valid or entry.in_page or entry.orientation is not None
                    or entry.medium_map_page_number is not None or index.flags[pos] or index.lengths[pos] != 17):
                raise OrganizerError(f"Unsupported Medium Map invocation at byte {entry.offset}.")
            group = starts.get(entry.offset + 17)
            if not n and entry.offset < self.groups[0].offset:
                group = self.groups[0]
            if group is None or not n and group.first != 1 or runs and runs[-1][0] >= group.first:
                raise OrganizerError("Use one initial Medium Map and switch only immediately before a group.")
            runs.append((group.first, entry))
        self.media = {}
        self.copy_details = {}
        pages = doc.preflight.pages
        for n, (first, entry) in enumerate(runs):
            last = runs[n+1][0] - 1 if n+1 < len(runs) else len(pages)
            mode, reason = layout_for_pages(doc, pages[first-1:last], context, copy_ranges=True)
            if not mode or pages[first-1].medium_map != entry.name:
                raise OrganizerError(reason or "Medium Map scope differs from the observed page state.")
            if mode != "simplex" and last < len(pages) and (last-first+1) % 2:
                raise OrganizerError("A Medium Map switch would split a duplex sheet.")
            self.media[first] = (first, entry, mode)
            if entry.name not in self.copy_details:
                self.copy_details[entry.name] = _copy_details(analysis.definition(entry.name), mode)
        active = None
        for group in self.groups:
            active = self.media.get(group.first, active)
            self.media[group.first] = active
        self.mode = self.media[1][2] if len(runs) == 1 else "mixed"
        self.prefix_end = runs[0][1].offset
        self.initial_end = self.groups[0].offset
        if len(runs) > 1 and self.prefix_end + 17 != self.initial_end:
            raise OrganizerError("The initial map must immediately precede the first group when switching stock.")

    def group_row(self, group):
        row = group.row()
        if not self.reason:
            _, entry, mode = self.media[group.first]
            request = self.document.preflight.pages[group.first-1].requested
            copies, copy_trays = self.copy_details[entry.name]
            row.update(medium_map=entry.name, sides=mode, imm_offset=entry.offset, copies=copies, copy_trays=copy_trays,
                       selectors=", ".join(map(str, request.call_tray_selectors)))
        return row

    def _check_ranges(self, context):
        document = self.document
        index = document.index
        first = bisect_left(index.offsets, self.groups[0].offset)
        self.graphics = None
        if any(field in index.sf_ids for field in (0xD3A8DF, 0xD3A85F)):
            from afpstudio.engineering.native_resources import direct_graphics
            self.graphics = direct_graphics(document, context)
        for i in range(first):
            if self.graphics and self.graphics.first <= i <= self.graphics.last:
                continue
            if i % 256 == 0:
                context.check_cancelled()
            if index.flags[i] or (i and index.sf_ids[i] not in _MEDIA_FIELDS | {0xD3ABCC, 0xD3EEEE}):
                raise OrganizerError(f"Unverified document context at byte {index.offsets[i]}.")
        if index.flags[-1] or index.lengths[0] > 17 or index.lengths[-1] > 17:
            raise OrganizerError("Document brackets contain unsupported flags or triplets.")
        bounds = [bisect_left(index.offsets, group.offset) for group in self.groups]
        ranges = {}
        page = 1
        for group, start, end in zip(self.groups, bounds, bounds[1:] + [index.field_count - 1], strict=True):
            context.check_cancelled()
            if index.sf_ids[end-1] == IMM and end != index.field_count - 1:
                end -= 1
            if group.first != page or index.sf_ids[end - 1] != ENG:
                raise OrganizerError("Ungrouped pages or fields occur between Page Groups.")
            if index.lengths[start] != 17 or index.lengths[end - 1] != 17:
                raise OrganizerError(f"Group {group.number} contains unsupported bracket triplets.")
            for i in range(start, end):
                if i % 256 == 0:
                    context.check_cancelled()
                if self.graphics and index.sf_ids[i] == self.graphics.include:
                    continue
                if index.flags[i] or (start < i < end - 1 and index.sf_ids[i] not in _PAGE_FIELDS):
                    raise OrganizerError(f"Group {group.number} has an unsupported field at byte {index.offsets[i]}.")
            ranges[group.number] = (group.offset, int(index.offsets[end]))
            page = group.last + 1
        if page - 1 != index.page_count:
            raise OrganizerError("Ungrouped pages occur after the last Page Group.")
        # Inline TLEs are preserved only when their scope and triplets are understood.
        if TLE in index.sf_ids:
            tagged = build_structure_index(
                document.path, index, max_items=2 * MAX_GROUPS + 1, verified_codec=self.codec,
                check_cancelled=context.check_cancelled,
            )
            if not tagged["complete"] or any(_tag_result(tag, self.codec)["status"] not in {
                    "decoded_declared", "decoded_unverified"} for tag in tagged["tags"]):
                raise OrganizerError("One or more TLE fields have unsupported references, scope or encoding.")
        return ranges

    def page(self, cursor, query, context):
        if type(cursor) is not int or cursor < 0 or not isinstance(query, str) or len(query) > 256:
            raise OrganizerError("Use a valid Page Group query.")
        matches = None
        tags_complete = True
        unverified = 0
        if query:
            if self._tag_query is None or self._tag_query[0] != query:
                result = build_structure_index(
                    self.document.path, self.document.index, max_items=2 * MAX_GROUPS + 1,
                    verified_codec=self.codec, check_cancelled=context.check_cancelled,
                )
                matches = set()
                for i, tag in enumerate(result["tags"]):
                    if i % 256 == 0:
                        context.check_cancelled()
                    if tag["scope"] and tag["scope"].group:
                        row = _tag_result(tag, self.codec)
                        if row["status"] != "decoded_declared":
                            unverified += 1
                        elif query in (row["label"], row["value"]):
                            matches.add(tag["scope"].group.offset)
                self._tag_query = (query, matches, result["complete"], unverified)
            _, matches, tags_complete, unverified = self._tag_query
        items = []
        total = 0
        for group in self.groups:
            if group.number % 256 == 0:
                context.check_cancelled()
            if matches is not None and group.offset not in matches:
                continue
            if cursor <= total < cursor + WINDOW:
                items.append(self.group_row(group))
            total += 1
        return {"items": items, "total": total, "next_cursor": cursor + WINDOW if cursor + WINDOW < total else None,
                "complete": self.complete and tags_complete and not unverified, "unverified_tags": unverified,
                "reason": self.reason, "mode": self.mode}

    def plan(self, numbers, context):
        context.check_cancelled()
        self.document.check_sources()
        if self.reason:
            raise OrganizerError(self.reason)
        if (not isinstance(numbers, list) or not 0 < len(numbers) <= MAX_GROUPS
                or any(type(number) is not int or number not in self.by_number for number in numbers)
                or len(set(numbers)) != len(numbers)):
            raise OrganizerError("Select distinct Page Groups from this source.")
        groups = tuple(self.by_number[number] for number in numbers)
        ranges = ((0, self.prefix_end), *self.group_parts(groups, context),
                  (int(self.document.index.offsets[-1]), self.document.index.file_size))
        digest = self._plan_digest("groups", numbers)
        return GroupPlan(groups, ranges, digest, self.mode)

    def group_parts(self, groups, context, *, final=True):
        previous = None
        for i, group in enumerate(groups):
            context.check_cancelled()
            first, entry, mode = self.media[group.first]
            if mode != "simplex" and ((group.first-first) % 2 or (
                    (group.last-first+1) % 2 and (
                        not final or group.last != self.document.index.page_count or i != len(groups)-1))):
                raise OrganizerError(f"Group {group.number} would split a duplex sheet or change its starting side.")
            if entry.offset != previous:
                yield entry.offset, entry.offset + 17
                previous = entry.offset
            if not i and self.prefix_end + 17 < self.initial_end:
                yield self.prefix_end + 17, self.initial_end
            yield self.group_ranges[group.number]

    def document_rows(self):
        return tuple(Group(i, scope.offset, scope.name, i, scope.first_page, scope.last_page, False)
                     for i, scope in enumerate(self.documents, 1)
                     if scope.verified and scope.first_page is not None)

    def document_plan(self, numbers, kind, context):
        self.document.check_sources()
        context.check_cancelled()
        if not self.complete:
            raise OrganizerError("This operation needs a complete AFP structure index.")
        rows = self.document_rows()
        if kind == "copy":
            if self.document.index.truncated:
                raise OrganizerError("Copy verification needs a complete AFP stream.")
            selected = rows
            ranges = ((0, self.document.index.file_size),)
        else:
            if self.document.external_media:
                raise OrganizerError("Document extraction requires self-contained media without external FormDefs.")
            by_number = {row.number: row for row in rows}
            if (not isinstance(numbers, list) or not 0 < len(numbers) <= 500
                    or any(type(number) is not int or number not in by_number for number in numbers)
                    or numbers != sorted(set(numbers))):
                raise OrganizerError("Select up to 500 distinct complete Documents in source order.")
            selected = tuple(by_number[number] for number in numbers)
            try:
                parts = document_parts([self.document], numbers, check_cancelled=context.check_cancelled)
            except DocumentOperationError as error:
                raise OrganizerError(str(error)) from error
            ranges = tuple((start, end) for _, start, end in parts)
            self._verify_document_tags(numbers, context)
        digest = self._plan_digest(kind, numbers)
        return GroupPlan(selected, ranges, digest, kind)

    def _verify_document_tags(self, numbers, context):
        if TLE not in self.document.index.sf_ids:
            return
        tagged = build_structure_index(
            self.document.path, self.document.index, max_items=2 * MAX_GROUPS + 1,
            verified_codec=self.codec, check_cancelled=context.check_cancelled,
        )
        if not tagged["complete"]:
            raise OrganizerError("The AFP TLE index is incomplete.")
        documents = set(numbers)
        for entry in tagged["tags"]:
            context.check_cancelled()
            if entry["scope"] is None or entry["scope"].document_id not in documents:
                continue
            # A document-level attribute can travel with the entire bracket.
            if entry["placement"] == "document_level":
                entry = {**entry, "placement": None}
            if _tag_result(entry, self.codec)["status"] not in {"decoded_declared", "decoded_unverified"}:
                raise OrganizerError(f"Document extraction cannot verify the TLE at byte {entry['offset']}.")

    def _plan_digest(self, kind, numbers):
        identity = [self.source_digest, self.settings_fingerprint, self.codec, kind, numbers]
        return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()

    def write_document_plan(self, plan, destination, context):
        from afpstudio.engineering.documents import combine_documents
        from afpstudio.engineering.writer import EditError, write_document

        context.progress(.02, "Copying and checking AFP Documents")
        try:
            if plan.mode == "copy":
                result = write_document(self.document, destination, [], check_cancelled=context.check_cancelled)
                digest = result["output_sha256"]
                if not result["byte_identical"] or digest != self.source_digest:
                    raise OrganizerError("The copy did not match the source snapshot.")
                pages, verified = self.document.index.page_count, "byte_identical_and_reparsed"
            else:
                expected = self._approved_ranges(plan.ranges, context)
                result = combine_documents([self.document], destination,
                                           document_numbers=[item.number for item in plan.groups],
                                           check_cancelled=context.check_cancelled)
                pages, verified = result["pages"], "complete_documents_ranges_and_media"
                with destination.open("rb") as stream:
                    for part in result["provenance"]:
                        source_range = part["source_start"], part["source_end"]
                        if expected.get(source_range) != part["range_sha256"]:
                            raise OrganizerError("A copied Document does not match the approved AFP snapshot.")
                        current = _span(stream, part["output_start"], part["source_end"] - part["source_start"], context)
                        if current != part["range_sha256"]:
                            raise OrganizerError("A derived Document differs from its source byte range.")
                    digest = _span(stream, 0, destination.stat().st_size, context)
                if pages != plan.pages or result["documents"] != len(plan.groups):
                    raise OrganizerError("The derived AFP did not match the approved Document selection.")
                store = DocumentStore()
                reopened = store.open(destination, check_cancelled=context.check_cancelled)
                try:
                    if reopened.preflight.file_digest != digest:
                        raise OrganizerError("The staged AFP changed during verification.")
                    self._verify_media(plan, reopened, context)
                finally:
                    store.close(reopened.document_id)
        except (DocumentOperationError, EditError) as error:
            raise OrganizerError(str(error)) from error
        return {"sha256": digest, "bytes": destination.stat().st_size, "pages": pages,
                "documents": len(plan.groups), "plan_sha256": plan.digest, "verification": verified}

    def write(self, plan, destination, context):
        document = self.document
        expected, output_digest = [], hashlib.sha256()
        context.progress(.02, "Copying selected AFP ranges")
        approved = self._approved_ranges(plan.ranges, context)
        with document.path.open("rb") as source, destination.open("xb") as output:
            for start, end in plan.ranges:
                digest = _span(source, start, end - start, context, output, output_digest)
                if digest != approved[start, end]:
                    raise OrganizerError("A copied Page Group does not match the approved AFP snapshot.")
                expected.append((end - start, digest))
        context.progress(.35, "Reopening staged AFP")
        store = DocumentStore()
        reopened = store.open(destination, check_cancelled=context.check_cancelled)
        try:
            reopened.renderer.codepage = self.codec
            after = Organizer(reopened, context)
            observed = [(group.name, group.last - group.first) for group in after.groups]
            wanted = [(group.name, group.last - group.first) for group in plan.groups]
            if (after.reason or observed != wanted
                    or reopened.index.page_count != plan.pages):
                raise OrganizerError("The staged AFP did not match the approved group structure.")
            with destination.open("rb") as stream:
                offset = 0
                for size, digest in expected:
                    if _span(stream, offset, size, context) != digest:
                        raise OrganizerError("The staged AFP did not preserve the approved byte ranges.")
                    offset += size
            samples = {1 + i * (plan.pages - 1) // 11 for i in range(12)}
            pairs = self._verify_media(plan, reopened, context, samples)
            for n, (source_page, derived_page, dimensions) in enumerate(pairs):
                context.progress(.65 + .3 * n / len(pairs), "Comparing AFP sample pages")
                _, comparison = visual_difference(document, reopened, source_page, derived_page,
                                                  dimensions, None, context.check_cancelled)
                if comparison["changed_pixels"]:
                    raise OrganizerError(f"Rendering changed at output page {derived_page}.")
            document.check_sources()
            digest = output_digest.hexdigest()
            if reopened.preflight.file_digest != digest:
                raise OrganizerError("The staged AFP changed during verification.")
            return {"sha256": digest, "bytes": offset, "pages": plan.pages,
                    "groups": len(plan.groups), "plan_sha256": plan.digest,
                    "visual_sample_pages": sorted(samples), "verification": "structure_ranges_media_and_visual_sample"}
        finally:
            store.close(reopened.document_id)

    def _verify_media(self, plan, reopened, context, samples=()):
        pairs = []
        output_page = 0
        for group in plan.groups:
            for index in range(group.first - 1, group.last):
                context.check_cancelled()
                before = self.document.preflight.pages[index]
                after = reopened.preflight.pages[output_page]
                output_page += 1
                if _media(before) != _media(after):
                    raise OrganizerError(f"Media changed at output page {output_page}.")
                if output_page in samples:
                    pairs.append((index + 1, output_page, (
                        before.requested.page_width_mm, before.requested.page_height_mm,
                    )))
        return pairs

    def _approved_ranges(self, ranges, context):
        """Hash the entire input and each selected range in the same read."""
        digest, expected, cursor = hashlib.sha256(), {}, 0
        with self.document.path.open("rb") as stream:
            for start, end in sorted(set(ranges)):
                if not cursor <= start < end <= self.document.index.file_size:
                    raise OrganizerError("The approved byte ranges overlap or exceed the source.")
                _span(stream, cursor, start - cursor, context, aggregate=digest)
                expected[start, end] = _span(stream, start, end - start, context, aggregate=digest)
                cursor = end
            _span(stream, cursor, self.document.index.file_size - cursor, context, aggregate=digest)
            if stream.read(1) or digest.hexdigest() != self.source_digest:
                raise OrganizerError("The AFP snapshot changed after the plan was reviewed.")
        return expected


def _span(stream, start, size, context, output=None, aggregate=None):
    digest = hashlib.sha256()
    stream.seek(start)
    while size:
        context.check_cancelled()
        block = stream.read(min(size, 1024 * 1024))
        if not block:
            raise OrganizerError("An AFP byte range is no longer available.")
        if aggregate is not None:
            aggregate.update(block)
        if output is not None:
            output.write(block)
        digest.update(block)
        size -= len(block)
    return digest.hexdigest()


def _media(page):
    requested = page.requested.as_dict()
    requested.pop("offset")
    requested.pop("call_tray_evidence")
    return requested
