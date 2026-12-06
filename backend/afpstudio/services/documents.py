"""Read-only native services using the original index, renderer and preflight."""
from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import uuid
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Lock

from afpstudio.document_model.model import (
    DocumentStore,
    ExplicitPagesRequired,
    SourceChangedError,
    field_rows,
    source_signature,
)
from afpstudio.engineering.inline_fonts import InlineFontLimitError, InlineFonts
from afpstudio.preflight.engine import _digest, run_preflight
from afpstudio.reports.exports import export_csv, export_excel
from afpstudio.reports.statistics import build_statistics
from afpstudio.security.paths import publish_temporary, safe_output_path
from afpstudio.services.contracts import (
    AfpDocumentHandle,
    OpenOptions,
    RenderArtifact,
    RenderRequest,
    ServiceContext,
    SourceSnapshot,
)
from afpstudio.services.preflight import preflight_snapshot
from afpstudio.viewer.renderer import PageResourceCache
from afpstudio.viewer.resources import preflight_resources


@dataclass
class _Diagnostic:
    path: Path
    index: object
    source_signatures: dict
    document_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def check_sources(self):
        if any(source_signature(p) != signature for p, signature in self.source_signatures.items()):
            raise SourceChangedError("The source changed. Reopen it before inspection.")

    def fields(self, page=None, limit=5000, offset=0):
        return field_rows(self.index, page=page, limit=limit, offset=offset)


@dataclass
class _Opened:
    handle: AfpDocumentHandle
    snapshot: SourceSnapshot
    document: object
    options: OpenOptions
    statistics: object = None
    settings_fingerprint: str = ""
    reservation: object = None
    quick_index: object = None
    preview_resources: PageResourceCache | None = None
    sheet_layout: tuple | None = None
    quick_index_lock: object = field(default_factory=Lock)


class DocumentService:
    """One client-owned store, with bounded DTOs and no application globals."""

    def __init__(self, store=None):
        self.store = store if store is not None else DocumentStore()
        self._opened: dict[str, _Opened] = {}

    @staticmethod
    def _page(cursor, limit):
        if type(cursor) is not int or cursor < 0 or type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Use a nonnegative cursor and a page limit from 1 to 500.")

    def _state(self, handle, *, check=True):
        if not isinstance(handle, AfpDocumentHandle):
            raise ValueError("Use a current document handle.")
        state = self._opened.get(handle.document_id)
        if state is None or state.handle != handle:
            raise ValueError("Document handle is closed, unknown or has a different identity.")
        if check:
            state.document.check_sources()
        return state

    @staticmethod
    def _settings_fingerprint(options):
        data = {"input_format": options.input_format, "codepage": options.codepage,
                "profile": options.profile.as_dict() if options.profile else None,
                "form_defs": [str(path) for path in options.form_defs]}
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def open_source(self, snapshot, options=None, context=None):
        if not isinstance(snapshot, SourceSnapshot):
            raise ValueError("Open an identified source snapshot.")
        options = options or OpenOptions()
        context = context or ServiceContext()
        context.check_cancelled()
        if snapshot.path.is_symlink():
            raise ValueError("Use a regular immutable snapshot, not a symbolic link.")
        # Keep every source reference protected for the entire native session,
        # including diagnostic sessions not registered in DocumentStore.
        sources = (snapshot.path, *options.form_defs)
        if snapshot.original_path is not None:
            sources += (snapshot.original_path,)
        reservation = self.store.reserve_sources(sources)
        reservation.__enter__()
        document = None
        try:
            try:
                document = self.store.open(
                    snapshot.path, profile=options.profile, form_defs=options.form_defs,
                    input_format=options.input_format, require_explicit_pages=True,
                    progress=lambda ratio: context.progress(ratio * .7, "Indexing AFP"),
                    check_cancelled=context.check_cancelled,
                )
            except ExplicitPagesRequired as error:
                document = _Diagnostic(snapshot.path, error.index, error.source_signatures)
            diagnostic = isinstance(document, _Diagnostic)
            document.check_sources()
            digest = _digest(snapshot.path, context.check_cancelled) if diagnostic else document.preflight.file_digest
            if digest != snapshot.sha256:
                raise SourceChangedError("The opened source does not match its snapshot SHA-256.")
            context.check_cancelled()
            document.check_sources()
            if not diagnostic:
                document.renderer.codepage = options.codepage
            handle = AfpDocumentHandle(
                document_id=document.document_id, source_sha256=digest,
                filename=(snapshot.original_path or snapshot.path).name,
                page_count=None if diagnostic else document.page_count,
                indexed_page_count=document.index.page_count,
                input_format=options.input_format, diagnostic_only=diagnostic,
            )
            self._opened[handle.document_id] = _Opened(handle, snapshot, document, options,
                settings_fingerprint=self._settings_fingerprint(options), reservation=reservation)
            context.progress(1.0, "AFP structure ready" if diagnostic else "AFP ready")
            return handle
        except BaseException:
            if document is not None:
                self._opened.pop(document.document_id, None)
                self.store.close(document.document_id)
            reservation.__exit__(None, None, None)
            raise

    def list_documents(self):
        return [state.handle for state in self._opened.values()]

    def close(self, handle):
        state = self._state(handle, check=False)
        self.store.close(handle.document_id)
        del self._opened[handle.document_id]
        state.reservation.__exit__(None, None, None)
        return True

    def inspect_fields(self, handle, cursor=0, limit=100, page_index0=None):
        self._page(cursor, limit)
        state = self._state(handle)
        document = state.document
        if page_index0 is not None and (type(page_index0) is not int or not 0 <= page_index0 < document.index.page_count):
            raise ValueError("Select an explicitly indexed page.")
        total = document.index.field_count if page_index0 is None else len(document.index.fields_for_page(page_index0))
        items = [row.as_dict() for row in document.fields(page=page_index0, offset=cursor, limit=limit)]
        document.check_sources()
        return {"items": items, "total": total,
                "next_cursor": cursor + len(items) if cursor + len(items) < total else None,
                "offset_kind": "source_physical_byte", "page_index_base": 0}

    def render_page(self, handle, page_index0, request=None, context=None):
        request = request or RenderRequest()
        context = context or ServiceContext()
        context.check_cancelled()
        state = self._state(handle)
        if handle.diagnostic_only:
            raise ValueError("Implicit page layouts support diagnostic inspection only.")
        if type(page_index0) is not int or not 0 <= page_index0 < handle.page_count:
            raise ValueError("Select a page within the document.")
        # Reuse the exporter's validated source geometry and bounded diagnostics.
        import resvg_py
        from PIL import Image

        from afpstudio.engineering.conversion import validate_svg
        from afpstudio.engineering.pdf_export import (
            STANDALONE_PDF_DPI,
            _diagnostics,
            _geometry,
        )

        document = state.document
        width, height, _, _ = _geometry(document, page_index0, request.dpi)
        if state.preview_resources is None:
            try:
                fonts = InlineFonts(document.path, document.index, context.check_cancelled)
            except InlineFontLimitError:
                fonts = None
            resources = PageResourceCache(document.path, document.index, inline_fonts=fonts,
                                          preview_inline_fonts=True,
                                          goca_device_dpi=STANDALONE_PDF_DPI)
            context.check_cancelled()
            document.check_sources()
            state.preview_resources = resources
        svg = document.page_svg(page_index0, self.store.cache, resources=state.preview_resources)
        root = validate_svg(svg)
        issues = tuple(_diagnostics(root))
        context.check_cancelled()
        # Map the original viewBox to the same rounded physical raster as PDF
        # export. Implicit aspect-ratio fitting can shift marks by a pixel.
        from xml.etree.ElementTree import tostring
        if "viewBox" not in root.attrib:
            raise ValueError("Preview SVG lacks an explicit source viewBox.")
        root.set("width", str(width))
        root.set("height", str(height))
        root.set("preserveAspectRatio", "none")
        png = resvg_py.svg_to_bytes(svg_string=tostring(root, encoding="unicode"),
                                   background="#ffffff", log_information=False)
        with Image.open(io.BytesIO(png)) as image:
            if image.size != (width, height):
                raise ValueError("Preview raster dimensions do not match the source geometry.")
            image.verify()
        context.check_cancelled()
        document.check_sources()
        status = root.attrib.get("data-preview-status", "not_verified")
        if status not in ("incomplete", "approximate", "not_verified"):
            status = "not_verified"
        if issues and any(issue.get("impact") == "omission" for issue in issues):
            status = "incomplete"
        descriptor = document.analysis.page_descriptors[page_index0]
        return RenderArtifact(png, width, height, page_index0, issues, status,
                              page_size_mm=(descriptor.width_mm, descriptor.height_mm))

    @staticmethod
    def _bounded(value, depth=0):
        """Bound native DTO details; complete engine reports stay unchanged."""
        if isinstance(value, str):
            return value[:512]
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if depth >= 3:
            return "Details available in the full report"
        if isinstance(value, dict):
            return {str(key)[:128]: DocumentService._bounded(item, depth + 1)
                    for key, item in list(value.items())[:32]}
        if isinstance(value, (list, tuple)):
            return [DocumentService._bounded(item, depth + 1) for item in value[:32]]
        return str(value)[:512]

    @classmethod
    def _page_summary(cls, page):
        # Do not call PageMedia.as_dict(): it serializes all nested findings.
        requested = cls._bounded(page.requested.as_dict())
        requested["call_tray_selectors"] = list(page.requested.call_tray_selectors)
        requested["call_tray_evidence"] = cls._call_tray_evidence(page.requested.call_tray_evidence)
        return {"page_number": page.page_number, "page_index": page.page_index,
                "document_id": cls._bounded(page.document_id), "offset": page.offset,
                "medium_map": cls._bounded(page.medium_map), "status": page.status,
                "requested": requested,
                "resolved": cls._bounded(page.resolved.as_dict()),
                "finding_count": len(page.findings),
                "findings_scope": "separate_paginated_collection"}

    @classmethod
    def _finding_summary(cls, finding):
        return {"code": cls._bounded(finding.code), "status": finding.status,
                "message": cls._bounded(finding.message), "page": finding.page,
                "offset": finding.offset, "sf_id": finding.sf_id,
                "source": cls._bounded(finding.source),
                "details_available": bool(finding.detail)}

    def preflight(self, handle, cursor=0, limit=100):
        self._page(cursor, limit)
        state = self._state(handle)
        if handle.diagnostic_only:
            return {"status": "not_checked", "snapshot": None, "profile_name": None,
                    "pages": [], "findings": [], "page_total": None, "finding_total": None,
                    "limitation": "Implicit pages are available for structure diagnosis only."}
        report = state.document.preflight
        snapshot = hashlib.sha256((preflight_snapshot(state.document) + state.settings_fingerprint).encode()).hexdigest()
        return {"status": report.status, "snapshot": snapshot,
                "settings_fingerprint": state.settings_fingerprint,
                "profile_name": report.profile_name, "parse_complete": report.parse_complete,
                "pages": [self._page_summary(page) for page in report.pages[cursor:cursor + limit]],
                "findings": [self._finding_summary(finding) for finding in report.findings[cursor:cursor + limit]],
                "page_total": len(report.pages), "finding_total": len(report.findings),
                "finding_counts": dict(Counter(item.status for item in report.findings))}

    @staticmethod
    def _call_tray_evidence(value):
        # Keep up to 100 page proofs within the host's ASCII JSONL frame budget.
        budget = 4096
        if len(value) <= budget and len(json.dumps(value, ensure_ascii=True)) <= budget:
            return value

        suffix = "\u2026"
        low, high = 0, min(len(value), budget)
        while low < high:
            midpoint = (low + high + 1) // 2
            candidate = value[:midpoint] + suffix
            if len(json.dumps(candidate, ensure_ascii=True)) <= budget:
                low = midpoint
            else:
                high = midpoint - 1
        return value[:low] + suffix

    def call_tray_definitions(self, handle, cursor=0, limit=100):
        # Raw selector declarations are independent of effective page coverage.
        self._page(cursor, limit)
        state = self._state(handle)
        definitions = () if handle.diagnostic_only else state.document.preflight.call_tray_definitions
        items = [{
            "medium_map": item["medium_map"],
            "selectors": list(item["selectors"]),
            "evidence": self._call_tray_evidence(item["evidence"]),
        } for item in definitions[cursor:cursor + limit]]
        state.document.check_sources()
        next_cursor = cursor + len(items)
        return {"items": items, "total": len(definitions),
                "next_cursor": next_cursor if next_cursor < len(definitions) else None}

    def set_profile(self, handle, profile, context=None):
        context = context or ServiceContext()
        context.check_cancelled()
        state = self._state(handle)
        if handle.diagnostic_only:
            raise ValueError("Media preflight needs an explicitly paginated document.")
        document = state.document
        resources = preflight_resources(document.index, document.path,
                                         inventory=profile.resource_inventory if profile else ())
        report = run_preflight(
            document.path, document.index, document.analysis, profile=profile,
            external_definitions=document.external_definitions,
            external_media=document.external_media, missing_resources=resources,
            parser_disagreements=document.parser_disagreements, parser_failures=document.parser_failures,
            incomplete=not document.parse_complete, parser=document.parser,
            check_cancelled=context.check_cancelled, expected_source_digest=handle.source_sha256,
        )
        context.check_cancelled()
        document.check_sources()
        document.preflight = report
        document.preflight_snapshot = ""
        document.resource_inventory = [dict(item) for item in profile.resource_inventory] if profile else []
        document.missing_resources = [item for item in resources if item.get("code", "MISSING_RESOURCE") == "MISSING_RESOURCE"]
        document.mailpiece_rule = dict(profile.mailpiece_rule) if profile and profile.mailpiece_rule else None
        state.options = replace(state.options, profile=profile)
        state.settings_fingerprint = self._settings_fingerprint(state.options)
        state.statistics = None
        state.sheet_layout = None
        return self.preflight(handle)

    def _statistics(self, state):
        if state.handle.diagnostic_only:
            raise ValueError("Production summaries need an explicitly paginated document.")
        if state.statistics is None:
            document = state.document
            state.statistics = build_statistics(document.preflight,
                missing_resources=document.missing_resources, parsing_warnings=document.index.warnings)
            if state.snapshot.original_path is not None:
                # Logical report identity is separate from the immutable parser path.
                state.statistics = replace(state.statistics,
                    filename=state.snapshot.original_path.name,
                    file_path=str(state.snapshot.original_path))
        return state.statistics

    def statistics(self, handle):
        state = self._state(handle)
        report = self._statistics(state)
        statistics = {key: self._bounded(getattr(report, key)) for key in
                      ("filename", "file_path", "file_size", "file_digest",
                       "preflight_status", "unresolved_pages")}
        for key in ("total_pages", "total_documents", "total_page_groups",
                    "estimated_sheets", "mailpieces", "dispatched"):
            statistics[key] = self._bounded(getattr(report, key).as_dict())
        for key in ("medium_map_usage", "transitions", "missing_resources",
                    "parsing_warnings", "preflight_failures"):
            rows = getattr(report, key)
            statistics[key + "_count"] = len(rows)
            statistics[key] = [self._bounded(row.as_dict() if hasattr(row, "as_dict") else row)
                               for row in rows[:100]]
        statistics["units"] = {"total_pages": "pages", "estimated_sheets": "physical_sheets",
                               "mailpieces": "mailpieces", "dispatched": "mailpieces"}
        return statistics

    def _quick_index(self, state, context):
        if state.handle.diagnostic_only:
            raise ValueError("AFP quick indexing needs explicit page brackets.")
        if state.quick_index is None:
            while not state.quick_index_lock.acquire(timeout=.05):
                context.check_cancelled()
            try:
                if state.quick_index is None:
                    from afpstudio.services.quick_index import QuickIndex

                    context.check_cancelled()
                    context.progress(0.0, "Indexing page groups and tags")
                    index = QuickIndex(state.document, state.options.codepage, context)
                    context.progress(1.0, "AFP quick index ready")
                    context.check_cancelled()
                    self._state(state.handle)
                    state.quick_index = index
            finally:
                state.quick_index_lock.release()
        return state.quick_index

    def batch_summary(self, handle, *, context=None):
        from afpstudio.services.batch_summary import summarize

        context = context or ServiceContext()
        state = self._state(handle)
        result = summarize(state.document, state.options.codepage, handle.diagnostic_only, context)
        context.check_cancelled()
        self._state(handle)
        return result

    def production_pdf_plan(self, handle, context):
        from afpstudio.engineering.pdf_export import PdfExportError
        from afpstudio.services.production_pdf import plan_pdf

        state = self._state(handle)
        if handle.diagnostic_only:
            raise PdfExportError("Explicit AFP pages are required.", code="production_layout")
        index = self._quick_index(state, context)
        if not index.verifies_single_document(handle.page_count):
            raise PdfExportError("One complete and verified AFP document is required.", code="production_layout")
        context.progress(0.0, "Checking AFP page layout and media")
        result = plan_pdf(state.document, index.page_group, context)
        self._state(handle)
        return result

    def production_pdf_render(self, handle, target, plan, max_bytes, context):
        from afpstudio.engineering.pdf_export import PdfExportError
        from afpstudio.services.production_pdf import render_pdf

        state = self._state(handle)
        if handle.diagnostic_only or state.document.index.page_count != state.document.page_count:
            raise PdfExportError("Complete, explicitly bracketed AFP pages are required.", code="production_layout")
        result = render_pdf(state.document, target, plan, max_bytes, context)
        self._state(handle)
        return result

    def sheet_preview(self, handle, page, *, context=None):
        if handle.diagnostic_only:
            return {"eligible": False, "reason": "Sheet Preview needs explicit AFP pages."}
        if type(page) is not int or not 1 <= page <= handle.page_count:
            raise ValueError("Select a source page within the document.")
        from afpstudio.services.sheet_preview import layout_for

        context = context or ServiceContext()
        state = self._state(handle)
        if state.sheet_layout is None:
            index = self._quick_index(state, context)
            if not index.verifies_single_document(handle.page_count):
                result = None, "Sheet Preview needs one complete, verified document scope."
            else:
                result = layout_for(state.document, context)
            context.check_cancelled()
            self._state(handle)
            state.sheet_layout = result
        mode, reason = state.sheet_layout
        if reason:
            return {"eligible": False, "reason": reason, "page": page}
        front = page if mode == "simplex" or page % 2 else page - 1
        back = front + 1 if mode != "simplex" and front < handle.page_count else None
        pages = state.document.preflight.pages
        return {"eligible": True, "page": page, "mode": mode, "front": front, "back": back,
                "sheet": front if mode == "simplex" else (front + 1) // 2,
                "front_media": self._page_summary(pages[front - 1]),
                "back_media": self._page_summary(pages[back - 1]) if back is not None else None}

    def resource_details(self, handle, *, page=None, cursor=0, context=None):
        self._page(cursor, 100)
        if page is not None and (type(page) is not int or not 1 <= page <= handle.page_count):
            raise ValueError("Select a source page within the document.")
        context = context or ServiceContext()
        state = self._state(handle)
        if handle.diagnostic_only:
            raise ValueError("Resource details require explicit AFP pages.")
        report = state.document.preflight
        evidence = {
            "MISSING_RESOURCE": "external_unverified",
            "RESOURCE_SCOPE_UNVERIFIED": "definition_present_scope_unverified",
            "EXTERNAL_RESOURCE_ATTESTED": "inventory_attested_available",
        }
        rows = []
        count = 0
        partial = not report.parse_complete
        for position, finding in enumerate(report.findings):
            if position % 256 == 0:
                context.check_cancelled()
            detail = finding.detail
            kind = detail.get("kind")
            if finding.code not in evidence and kind != "coverage":
                continue
            partial |= kind == "coverage"
            if page is not None and finding.page not in (None, page):
                continue
            if cursor <= count < cursor + 100:
                rows.append({**self._finding_summary(finding), "kind": self._bounded(kind),
                             "name": self._bounded(detail.get("name")),
                             "basis": self._bounded(detail.get("edge_basis")),
                             "definition_offsets": self._bounded(detail.get("definition_offsets", [])),
                             "evidence": evidence.get(finding.code, "partial_coverage")})
            count += 1
        context.check_cancelled()
        self._state(handle)
        end = cursor + len(rows)
        return {"items": rows, "total": count, "cursor": cursor, "page": page,
                "complete": not partial, "next_cursor": end if end < count else None}

    def search_index(self, handle, query="", *, kind="all", codec=None, cursor=0,
                     tag_name="", tag_value="", context=None):
        if not all(isinstance(value, str) and len(value) <= 256 for value in (query, tag_name, tag_value)):
            raise ValueError("Enter search fields of at most 256 characters.")
        if kind not in ("all", "groups", "tags"):
            raise ValueError("Select all, groups or tags.")
        if codec not in (None, "cp037", "cp500"):
            raise ValueError("Select a supported fallback code page.")
        self._page(cursor, 100)
        context = context or ServiceContext()
        context.check_cancelled()
        state = self._state(handle)
        index = self._quick_index(state, context)
        result = index.search(query, kind, codec or state.options.codepage, cursor, context,
                              tag_name=tag_name, tag_value=tag_value)
        context.check_cancelled()
        self._state(handle)
        return result

    def navigate_index(self, handle, *, parent=None, cursor=0, page=None, context=None):
        self._page(cursor, 100)
        if parent is not None and (type(parent) is not int or parent < 0):
            raise ValueError("Select a valid source byte offset.")
        if page is not None and (type(page) is not int or not 1 <= page <= handle.page_count):
            raise ValueError("Select a source page within the document.")
        context = context or ServiceContext()
        state = self._state(handle)
        result = self._quick_index(state, context).navigate(parent, cursor, page, context)
        context.check_cancelled()
        self._state(handle)
        return result

    def index_page_group(self, handle, page, *, context=None):
        if type(page) is not int or not 1 <= page <= handle.page_count:
            raise ValueError("Select a source page within the document.")
        context = context or ServiceContext()
        state = self._state(handle)
        result = self._quick_index(state, context).page_group(page)
        context.check_cancelled()
        self._state(handle)
        return result

    def index_tag_details(self, handle, offset, *, cursor=0, context=None):
        if type(offset) is not int or offset < 0:
            raise ValueError("Select a nonnegative source byte offset.")
        self._page(cursor, 100)
        context = context or ServiceContext()
        context.check_cancelled()
        state = self._state(handle)
        result = self._quick_index(state, context).tag_details(offset, cursor)
        context.check_cancelled()
        self._state(handle)
        return result

    def search(self, handle, query, codepage=None, context=None, *, include_groups=False, cursor=None, limit=None):
        from afpstudio.services.search import RESULT_LIMIT, search_preview
        context = context or ServiceContext()
        context.check_cancelled()
        state = self._state(handle)
        if handle.diagnostic_only:
            raise ValueError("Preview text search needs explicit page brackets.")
        result = search_preview(state.document, query, codepage or state.options.codepage, context, cursor=cursor,
                                limit=RESULT_LIMIT if limit is None else limit,
                                is_current=lambda: handle.document_id in self._opened)
        if include_groups and result["items"]:
            index = self._quick_index(state, context)
            for item in result["items"]:
                item.update(index.page_group(item["page"]))
            context.check_cancelled()
            self._state(handle)
        return result

    def export_report(self, handle, target, fmt, *, overwrite=False, context=None):
        context = context or ServiceContext()
        context.check_cancelled()
        if fmt not in ("csv", "xlsx") or type(overwrite) is not bool:
            raise ValueError("Select CSV or XLSX and explicit boolean replacement confirmation.")
        state = self._state(handle, check=False)
        target = Path(target).with_suffix("." + fmt)
        roots = [target.parent.resolve()]
        protected = set(state.document.source_signatures)
        if state.snapshot.original_path is not None:
            protected.add(state.snapshot.original_path)
        target = safe_output_path(target, roots)
        for source in protected:
            safe_output_path(target, roots, source=source)
        state.document.check_sources()
        if target.exists() and not overwrite:
            raise ValueError("Report exists; explicit replacement confirmation is required.")
        statistics = self._statistics(state)
        payload = (export_csv if fmt == "csv" else export_excel)(statistics, state.document.preflight.pages)
        context.check_cancelled()
        temporary = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix=".afp-report-", suffix=".part", dir=target.parent)
            temporary = Path(name)
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            context.check_cancelled()
            state.document.check_sources()
            def commit():
                # Recheck after waiting for the store lock, immediately before rename.
                context.check_cancelled()
                state.document.check_sources()
                publish_temporary(temporary, target, overwrite=overwrite)

            def publish():
                self.store.publish_output(target, roots, commit,
                    sources=protected, expected_document=state.document)

            # Keep the existing JobContext lock ordering: job, then store.
            publisher = getattr(context, "publish", None)
            if publisher is None:
                publish()
            else:
                publisher(publish)
            return {"path": str(target), "format": fmt, "bytes": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(), "source_sha256": handle.source_sha256}
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
