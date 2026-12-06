"""The unified AFP document model.

One document in Studio is one :class:`DocumentSession`. It owns the
streaming index, the lazy renderer, the media analysis and the preflight
result, and it is the only thing the API layer talks to.

Everything keeps the byte offset it came from, so any row the operator
sees — a structured field, a page, a preflight warning — can be traced
back to a position in the original file.
"""

from __future__ import annotations

import threading
import uuid
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from afpstudio.parser_adapters.contract import compare_with_local
from afpstudio.preflight.engine import PreflightResult, run_preflight
from afpstudio.preflight.media import (
    MediaAnalysis,
    MediumMapDefinition,
    analyse_external_form,
    analyse_media,
)
from afpstudio.printer_profiles.schema import PrinterProfile
from afpstudio.security.paths import PathError, safe_output_path
from afpstudio.viewer.cache import PageCache
from afpstudio.viewer.index import DocumentIndex, build_index
from afpstudio.viewer.renderer import PageRenderer, PageResourceCache
from afpstudio.viewer.resources import preflight_resources
from readafp.parser import SF_NAMES


class SourceChangedError(RuntimeError):
    """A source disappeared or changed after the document was opened."""


def source_signature(path: Path):
    try:
        stat = path.stat()
    except OSError as exc:
        raise SourceChangedError("A source file is unavailable or access was denied. Reopen the document.") from exc
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


class ExplicitPagesRequired(ValueError):
    """Native preview cannot safely enumerate an implicit page layout.

    Preserve the one existing index for read-only structure diagnostics.
    The standalone viewer keeps its original behavior unless explicitly opted in.
    """

    def __init__(self, index, source_signatures):
        super().__init__("Native page previews require explicit page brackets.")
        self.index = index
        self.source_signatures = dict(source_signatures)


def sf_name(sf_id: int) -> str:
    """Human readable name of a structured field."""
    return SF_NAMES.get(sf_id, f"Unknown (0x{sf_id:06X})")


@dataclass
class FieldRow:
    """One structured field, as shown in the Structure tab."""

    index: int
    offset: int
    length: int
    sf_id: int
    name: str
    page: int | None
    token: str | None
    in_page: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "offset": self.offset,
            "length": self.length,
            "sf_id": f"0x{self.sf_id:06X}",
            "name": self.name,
            "page": self.page,
            "token": self.token,
            "in_page": self.in_page,
        }


def field_rows(
    index,
    page: int | None = None,
    limit: int = 5000,
    offset: int = 0,
) -> list[FieldRow]:
    """Return structured field rows, optionally limited to one page."""
    rows: list[FieldRow] = []
    if page is None:
        candidates: Iterable[int] = range(index.field_count)
    else:
        candidates = index.fields_for_page(page)
    for i in candidates[offset:offset + limit]:
        field_ref = index.field(i)
        rows.append(
            FieldRow(
                index=i,
                offset=field_ref.offset,
                length=field_ref.length,
                sf_id=field_ref.sf_id,
                name=sf_name(field_ref.sf_id),
                page=field_ref.page if field_ref.page >= 0 else None,
                token=field_ref.token,
                in_page=field_ref.in_page,
            )
        )
    return rows


@dataclass
class DocumentSession:
    """One open AFP document."""

    document_id: str
    path: Path
    index: DocumentIndex
    renderer: PageRenderer
    analysis: MediaAnalysis
    preflight: PreflightResult
    external_definitions: dict[str, MediumMapDefinition] = field(
        default_factory=dict
    )
    missing_resources: list[dict[str, Any]] = field(default_factory=list)
    parser_disagreements: list[dict[str, Any]] = field(default_factory=list)
    parser_failures: list[dict[str, Any]] = field(default_factory=list)
    parser: str = "studio"
    parse_complete: bool = True
    comparison_status: str = "not_requested"
    source_signatures: dict[Path, tuple] = field(default_factory=dict)
    resource_inventory: list[dict] = field(default_factory=list)
    preflight_snapshot: str = ""
    mailpiece_rule: dict | None = None
    external_media: dict[Path, MediaAnalysis] = field(default_factory=dict)

    def check_sources(self) -> None:
        for path, expected in self.source_signatures.items():
            if source_signature(path) != expected:
                raise SourceChangedError("A source file changed while the document was open. Reopen it before using the results.")

    @property
    def page_count(self) -> int:
        """Pages the viewer can show."""
        return self.renderer.page_count

    @property
    def indexed_page_count(self) -> int:
        """Pages that carry an explicit Begin Page / End Page bracket."""
        return self.index.page_count

    def page_svg(self, page: int, cache: PageCache | None = None, *, resources: PageResourceCache | None = None) -> str:
        """Render one page, using the cache when there is one."""
        self.check_sources()
        variant = "native-preview" if resources is not None and resources.preview_inline_fonts else ""
        if resources is not None and resources.goca_device_dpi is not None:
            variant += f":goca-{resources.goca_device_dpi}"
        if cache is not None:
            cached = cache.get(self.document_id, page, variant=variant)
            if cached is not None:
                return cached
        svg = self.renderer.render(page, resources=resources) if resources is not None else self.renderer.render(page)
        self.check_sources()
        if cache is not None:
            cache.put(self.document_id, page, svg, variant=variant)
        return svg

    def fields(self, page: int | None = None, limit: int = 5000, offset: int = 0) -> list[FieldRow]:
        """Return the same bounded field rows used by native diagnostics."""
        return field_rows(self.index, page=page, limit=limit, offset=offset)

    def page_for_offset(self, offset: int) -> int | None:
        """Map a byte offset back to the page that contains it."""
        return self.index.page_for_offset(offset)

    def search_structure(self, query: str, limit: int = 200) -> list[FieldRow]:
        """Find structured fields by name, id or object name."""
        needle = query.strip().lower()
        if not needle:
            return []
        results: list[FieldRow] = []
        for i in range(self.index.field_count):
            field_ref = self.index.field(i)
            name = sf_name(field_ref.sf_id).lower()
            token = (field_ref.token or "").lower()
            hex_id = f"0x{field_ref.sf_id:06x}"
            if needle in name or needle in token or hex_id == needle:
                results.append(
                    FieldRow(
                        index=i,
                        offset=field_ref.offset,
                        length=field_ref.length,
                        sf_id=field_ref.sf_id,
                        name=sf_name(field_ref.sf_id),
                        page=field_ref.page if field_ref.page >= 0 else None,
                        token=field_ref.token,
                        in_page=field_ref.in_page,
                    )
                )
                if len(results) >= limit:
                    break
        return results

    def search_text(
        self, query: str, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Find a string in the encoded data stream.

        The AFP data stream holds EBCDIC text, so the query is encoded
        and scanned for. This finds the *encoded* bytes, which is what a
        production operator usually wants ("where does this reference
        number appear"), and it is honest about being a byte search
        rather than a glyph search.
        """
        needle = query.strip()
        if not needle:
            return []
        try:
            encoded = needle.encode("cp500")
        except UnicodeEncodeError:
            encoded = needle.encode("latin-1", errors="ignore")
        if not encoded:
            return []

        results: list[dict[str, Any]] = []
        with self.path.open("rb") as handle:
            window = b""
            window_start = 0
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                buffer = window + chunk
                position = buffer.find(encoded)
                while position != -1:
                    absolute = window_start + position
                    results.append(
                        {
                            "offset": absolute,
                            "page": self.index.page_for_offset(absolute),
                            "match": needle,
                        }
                    )
                    if len(results) >= limit:
                        return results
                    position = buffer.find(encoded, position + 1)
                keep = len(encoded) - 1
                window = buffer[-keep:] if keep else b""
                window_start += len(buffer) - len(window)
        return results

    def summary(self) -> dict[str, Any]:
        """A small description used by the API and the header bar."""
        return {
            "document_id": self.document_id,
            "filename": self.path.name,
            "path": str(self.path),
            "file_size": self.path.stat().st_size if self.path.exists() else 0,
            "page_count": self.page_count,
            "indexed_page_count": self.indexed_page_count,
            "documents": self.analysis.documents,
            "page_groups": list(self.index.page_groups),
            "medium_maps": sorted(self.analysis.medium_maps),
            "form_maps": list(self.analysis.form_maps),
            "preflight_status": self.preflight.status,
            "parse_complete": self.parse_complete,
            "parser": self.parser,
            "missing_resources": len(self.missing_resources),
            "parser_disagreements": len(self.parser_disagreements),
            "input_format": self.index.input_format,
            "comparison_status": self.comparison_status,
        }


class DocumentStore:
    """Keeps the open documents and their cached pages."""

    def __init__(self, cache: PageCache | None = None) -> None:
        self.cache = cache or PageCache()
        self._documents: dict[str, DocumentSession] = {}
        self._lock = threading.Lock()
        self._opening = Counter()

    @contextmanager
    def reserve_sources(self, paths):
        """Protect sources throughout indexing, including before registration."""
        paths = tuple(Path(path) for path in paths)
        with self._lock:
            self._opening.update(paths)
        try:
            yield
        finally:
            with self._lock:
                for path in paths:
                    self._opening[path] -= 1
                    if not self._opening[path]:
                        del self._opening[path]

    def publish_output(self, target, roots, action, *, sources=(), expected_document=None):
        """Hold the source registration lock through the final rename."""
        with self._lock:
            if expected_document is not None and self._documents.get(expected_document.document_id) is not expected_document:
                raise SourceChangedError("The source document was closed before publishing.")
            protected = set(sources) | set(self._opening)
            for session in self._documents.values():
                protected.update(session.source_signatures)
            if safe_output_path(target, roots) != target:
                raise PathError("Output location changed before publishing.")
            for path in protected:
                safe_output_path(target, roots, source=path)
            return action()

    def open(self, path, profile=None, form_defs=None, *args, **kwargs):
        form_defs = tuple(form_defs or ())
        with self.reserve_sources((path, *form_defs)):
            return self._open(path, profile, form_defs, *args, **kwargs)

    def _open(
        self,
        path: Path,
        profile: PrinterProfile | None = None,
        form_defs: list[Path] | None = None,
        progress=None,
        adapter_result: Any = None,
        adapter_error: dict[str, Any] | None = None,
        resource_report: list[dict[str, Any]] | None = None,
        incomplete: bool = False,
        parser: str = "studio",
        check_cancelled=None,
        input_format="standard",
        require_explicit_pages=False,
    ) -> DocumentSession:
        """Index, analyse and preflight a document."""
        path = Path(path)
        check = check_cancelled or (lambda: None)
        check()
        sources = {path: source_signature(path)}
        for form_def in form_defs or ():
            form_path = Path(form_def)
            sources[form_path] = source_signature(form_path)
        index = build_index(path, progress=progress, input_format=input_format, check_cancelled=check)
        check()
        renderer = PageRenderer(path, index)
        if require_explicit_pages and (not index.page_count or renderer.has_implicit_text(check)):
            raise ExplicitPagesRequired(index, sources)
        analysis = analyse_media(index, path, check_cancelled=check)
        check()

        external: dict[str, MediumMapDefinition] = {}
        external_media: dict[Path, MediaAnalysis] = {}
        for form_def in form_defs or ():
            check()
            form_path = Path(form_def)
            form_analysis = analyse_external_form(form_path)
            external_media[form_path] = form_analysis
            definitions = form_analysis.medium_maps
            if external.keys() & definitions.keys():
                raise ValueError("External form definitions contain duplicate medium map names.")
            external.update(definitions)

        resources = (
            resource_report
            if resource_report is not None
            else preflight_resources(index, path, inventory=profile.resource_inventory if profile else ())
        )

        disagreements: list[dict[str, Any]] = []
        parser_failures: list[dict[str, Any]] = []
        if adapter_result is not None:
            incomplete = incomplete or not adapter_result.complete
            disagreements = compare_with_local(
                adapter_result,
                index.page_count,
                sorted(analysis.medium_maps),
                index=index,
                analysis=analysis,
            )
        if adapter_error is not None:
            parser_failures.append(dict(adapter_error))

        preflight = run_preflight(
            path,
            index,
            analysis,
            profile=profile,
            external_definitions=external,
            external_media=external_media,
            missing_resources=resources,
            parser_disagreements=disagreements,
            parser_failures=parser_failures,
            incomplete=incomplete,
            implicit_pages=max(0, renderer.page_count - index.page_count),
            parser=parser,
            check_cancelled=check,
            expected_source_digest=adapter_result.input_sha256 if adapter_result else None,
        )
        check()

        for source, signature in sources.items():
            if source_signature(source) != signature:
                raise SourceChangedError("A source file changed during processing. Reopen it and try again.")

        session = DocumentSession(
            document_id=uuid.uuid4().hex,
            path=path,
            index=index,
            renderer=renderer,
            analysis=analysis,
            preflight=preflight,
            external_definitions=external,
            external_media=external_media,
            missing_resources=[item for item in resources if item.get("code", "MISSING_RESOURCE") == "MISSING_RESOURCE"],
            parser_disagreements=disagreements,
            parser_failures=parser_failures,
            parser=parser,
            parse_complete=preflight.parse_complete,
            comparison_status=("failed" if adapter_error or (adapter_result is not None and not adapter_result.complete)
                               else "disagreed" if disagreements else "partial" if adapter_result is not None else "not_requested"),
            source_signatures=sources,
            resource_inventory=[dict(item) for item in profile.resource_inventory] if profile else [],
            mailpiece_rule=dict(profile.mailpiece_rule) if profile and profile.mailpiece_rule else None,
        )
        with self._lock:
            self._documents[session.document_id] = session
        return session

    def get(self, document_id: str) -> DocumentSession | None:
        with self._lock:
            return self._documents.get(document_id)

    def close(self, document_id: str) -> bool:
        """Forget a document and drop its cached pages."""
        with self._lock:
            removed = self._documents.pop(document_id, None)
        if removed is None:
            return False
        self.cache.clear(document_id)
        return True

    def list(self) -> list[DocumentSession]:
        with self._lock:
            return list(self._documents.values())
