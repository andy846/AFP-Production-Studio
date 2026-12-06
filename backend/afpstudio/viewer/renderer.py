"""Lazy, single page rendering.

readAFP's renderer builds its page model by walking the whole document
once, because fonts, code pages, overlays and named images are declared
before the pages that use them. Rendering all pages up front is fine for
a letter and hopeless for a 20 000 page print job, so this module
replays only the state a single page actually depends on:

* every field inside a replay scope (resource group, page segment,
  overlay, object container, active environment group),
* every document level field, and
* the fields of the page being rendered.

Documents also differ in how they bracket pages. Most use Begin Page and
End Page; some older generators put presentation text straight into the
data stream, and readAFP paginates that content itself. Both shapes are
supported: bracketed pages are rendered on demand, and unbracketed
content is paginated once and cached.

The result is compared against the upstream whole-document render by the
differential test, which is what keeps the two paths honest.
"""

from __future__ import annotations

from bisect import bisect_left
from pathlib import Path

from readafp.parser import StructuredField
from readafp.ptoca import extract_pages
from readafp.render import page_to_svg

from .index import ALWAYS_INCLUDE, BMO, BPS, EMO, EPG, EPS, PTX, DocumentIndex


class RenderError(Exception):
    """Raised when a page cannot be rendered."""


def select_global_fields(index: DocumentIndex) -> list[int]:
    """Return the fields that contribute document-wide state."""
    return [
        i
        for i in range(index.field_count)
        if index.scopes[i]
        or not index.in_page[i]
        or index.sf_ids[i] in ALWAYS_INCLUDE
    ]


def select_replay_fields(index: DocumentIndex, page: int) -> list[int]:
    """Return the field indexes needed to render ``page``."""
    selected: list[int] = []
    for i in range(index.field_count):
        if index.scopes[i] or not index.in_page[i]:
            # State scope, or document level (outside every page bracket).
            selected.append(i)
        elif index.pages[i] == page:
            selected.append(i)
        elif index.sf_ids[i] in ALWAYS_INCLUDE:
            selected.append(i)
    return selected


def _read_fields(
    handle, index: DocumentIndex, selection: list[int], cached=None,
) -> list[StructuredField]:
    """Read the selected fields, one seek per contiguous run."""
    fields: list[StructuredField] = []
    if sum(index.lengths[i] for i in selection) > 128 * 1024 * 1024:
        raise RenderError("Page replay exceeds the 128 MiB input limit. This page cannot be previewed safely.")
    if cached:
        missing = [i for i in selection if i not in cached]
        loaded = iter(_read_fields(handle, index, missing))
        return [cached[i] if i in cached else next(loaded) for i in selection]
    i = 0
    total = len(selection)
    while i < total:
        j = i
        while (
            j + 1 < total
            and index.offsets[selection[j + 1]]
            == index.offsets[selection[j]] + index.lengths[selection[j]]
        ):
            j += 1

        first = selection[i]
        last = selection[j]
        start = index.offsets[first]
        end = index.offsets[last] + index.lengths[last]
        handle.seek(start)
        chunk = handle.read(end - start)
        for k in range(i, j + 1):
            fi = selection[k]
            offset = index.offsets[fi]
            length = index.lengths[fi]
            payload = chunk[offset - start : offset - start + length]
            fields.append(
                StructuredField(
                    offset=offset,
                    sf_id=index.sf_ids[fi],
                    flags=index.flags[fi],
                    sequence=index.sequences[fi],
                    data=payload[9:],
                )
            )
        i = j + 1
    return fields


class PageResourceCache:
    """Bounded shared resources for one scan or export of a source snapshot."""

    def __init__(self, path, index, *, inline_fonts=None, preview_inline_fonts=False, goca_device_dpi=None):
        self.index = index
        self.shared = select_global_fields(index)
        self.inline_fonts = inline_fonts.faces if inline_fonts else None
        self.preview_inline_fonts = preview_inline_fonts
        self.goca_device_dpi = goca_device_dpi
        if inline_fonts and inline_fonts.container_fields:
            self.shared = [i for i in self.shared if i not in inline_fonts.container_fields]
        self.shared_bytes = sum(index.lengths[i] for i in self.shared)
        self.cached = {}
        self.fonts = {}
        if self.shared_bytes <= 16 * 1024 * 1024 and len(self.shared) <= 100_000:
            with path.open("rb") as handle:
                self.cached = dict(zip(self.shared, _read_fields(handle, index, self.shared), strict=True))


class TextSearchReplay(PageResourceCache):
    """One search's cumulative replay budget."""

    def __init__(self, path, index):
        super().__init__(path, index)
        self.bytes_left = 512 * 1024 * 1024
        self.fields_left = 2_000_000

    def allow_page(self, page):
        bounds = self.index.fields_for_page(page)
        self.bytes_left -= self.shared_bytes + sum(self.index.lengths[i] for i in bounds)
        self.fields_left -= len(self.shared) + len(bounds)
        return self.bytes_left >= 0 and self.fields_left >= 0


class PageRenderer:
    """Renders single pages on demand from an indexed document."""

    def __init__(
        self,
        path: Path,
        index: DocumentIndex,
        codepage: str = "cp500",
        embed_small_fonts: bool = False,
    ) -> None:
        self.path = Path(path)
        self.index = index
        self.codepage = codepage
        self.embed_small_fonts = embed_small_fonts
        self._extra: list[str] | None = None
        self._shared_fields: list[int] | None = None
        self._implicit_text: bool | None = None

    def replay_fields(self, page: int, *, shared=None) -> list[int]:
        """Merge document state with one page without rescanning every page."""
        if shared is None:
            if self._shared_fields is None:
                self._shared_fields = select_global_fields(self.index)
            shared = self._shared_fields
        bounds = self.index.fields_for_page(page)
        low = bisect_left(shared, bounds.start)
        high = bisect_left(shared, bounds.stop, lo=low)
        selection = shared[:low]
        selection.extend(i for i in bounds if self.index.pages[i] == page
                         or self.index.scopes[i] or not self.index.in_page[i]
                         or self.index.sf_ids[i] in ALWAYS_INCLUDE)
        selection.extend(shared[high:])
        return selection

    # -- page inventory --------------------------------------------------

    def has_implicit_text(self, check_cancelled=None) -> bool:
        """Find loose document text, excluding text painted onto resource captures."""
        if self._implicit_text is not None:
            return self._implicit_text
        # Follow readAFP's overlay/page-segment capture boundaries. The broad
        # replay-scope flag also covers print files and environment groups, so
        # it cannot tell us whether unbracketed PTX becomes a standalone page.
        capture_ends = {BMO: EMO, BPS: EPS}
        captures = []
        for position, sf_id in enumerate(self.index.sf_ids):
            if check_cancelled is not None and position % 256 == 0:
                check_cancelled()
            if sf_id in capture_ends:
                captures.append(capture_ends[sf_id])
            elif sf_id == EPG:
                captures.clear()
            elif captures and sf_id == captures[-1]:
                captures.pop()
            elif sf_id == PTX and not captures and not self.index.in_page[position]:
                self._implicit_text = True
                return True
        self._implicit_text = False
        return False

    def _extra_pages(self) -> list[str]:
        """Pages that are not bracketed by Begin Page / End Page."""
        if self._extra is not None:
            return self._extra
        if self.index.page_count > 0 and not self.has_implicit_text():
            self._extra = []
            return self._extra
        selection = select_global_fields(self.index)
        with self.path.open("rb") as handle:
            fields = _read_fields(handle, self.index, selection)
        pages = extract_pages(fields, self.codepage, self.embed_small_fonts)
        self._extra = [page_to_svg(p) for p in pages]
        return self._extra

    @property
    def page_count(self) -> int:
        """Total number of pages the viewer will show."""
        return self.index.page_count + len(self._extra_pages())

    # -- rendering -------------------------------------------------------

    def text_runs(self, page: int, *, codepage: str, global_fields: list[int] | None = None,
                  replay: TextSearchReplay | None = None):
        """Positioned preview text; offsets identify PTX fields, not glyph bytes."""
        if codepage not in ("cp037", "cp500"):
            raise ValueError("Select a supported fallback code page explicitly.")
        if page < 0 or page >= self.index.page_count:
            raise RenderError("Text extraction currently requires an explicitly bracketed page.")
        if replay is not None:
            global_fields = replay.shared
        if global_fields is None:
            selection = self.replay_fields(page)
        else:
            # The document search computes shared fields once. Merge only the
            # selected page's bracket while retaining the physical field order.
            bounds = self.index.fields_for_page(page)
            low = bisect_left(global_fields, bounds.start)
            high = bisect_left(global_fields, bounds.stop, lo=low)
            selection = global_fields[:low]
            selection.extend(i for i in bounds if self.index.pages[i] == page
                             or self.index.scopes[i] or not self.index.in_page[i]
                             or self.index.sf_ids[i] in ALWAYS_INCLUDE)
            selection.extend(global_fields[high:])
        with self.path.open("rb") as handle:
            fields = _read_fields(handle, self.index, selection, replay.cached if replay else None)
        pages = extract_pages(fields, codepage, self.embed_small_fonts,
                              font_resource_cache=replay.fonts if replay else None)
        if not pages:
            raise RenderError("No page text model was produced.")
        model = pages[0]
        runs = [run for run in model.texts + model.text_layer if not run.preview_only]
        items = [{"text": run.text, "x": run.x, "y": run.y, "font_id": run.font_id,
            "font_family": run.font_family, "font_size": run.font_size, "orientation": run.orientation,
            "page": page + 1, "offset": run.src, "offset_kind": "structured_field"} for run in runs]
        warnings = (["Some embedded glyphs have no reliable Unicode text. "
                     "See the page preview for their visible shapes or missing glyph markers."]
                    if model.coded_text_incomplete else [])
        return {"items": items, "basis": "readAFP_preview", "fallback_codepage": codepage,
                "codepage_basis": "embedded_mapping_or_operator_fallback",
                "units": "page_logical_units", "units_per_inch": model.units_per_inch,
                "complete": not (model.truncated or self.index.truncated or model.coded_text_incomplete),
                "warnings": len(warnings), "warning_details": warnings,
                "coverage": "preview_text_runs_not_production_verified"}

    def render(self, page: int, *, resources: PageResourceCache | None = None) -> str:
        """Return the SVG for the given zero based page number."""
        if page < 0:
            raise RenderError(f"Page {page} is outside the document.")
        if page < self.index.page_count:
            if resources is not None and resources.index is not self.index:
                raise RenderError("Page resources belong to a different AFP index.")
            selection = self.replay_fields(page, shared=resources.shared if resources is not None else None)
            cache = resources if resources is not None and resources.cached else None
            with self.path.open("rb") as handle:
                fields = _read_fields(handle, self.index, selection, cache.cached if cache else None)
            pages = extract_pages(fields, self.codepage, self.embed_small_fonts,
                                  font_resource_cache=resources.fonts if resources is not None else None,
                                  inline_fonts=resources.inline_fonts if resources is not None else None,
                                  preview_inline_fonts=resources is not None and resources.preview_inline_fonts,
                                  goca_device_dpi=resources.goca_device_dpi if resources is not None else None)
            if not pages:
                raise RenderError("No renderable page was produced.")
            # Only the requested page bracket survives the replay, so the
            # bracketed page is the first entry.
            return page_to_svg(pages[0])

        extra = self._extra_pages()
        offset = page - self.index.page_count
        if offset >= len(extra):
            raise RenderError(f"Page {page} is outside the document.")
        return extra[offset]

    def render_all_eager(self, limit: int | None = None) -> list[str]:
        """Render every page the way readAFP does, for comparison only."""
        with self.path.open("rb") as handle:
            fields = _read_fields(
                handle, self.index, list(range(self.index.field_count))
            )
        pages = extract_pages(fields, self.codepage, self.embed_small_fonts)
        if limit is not None:
            pages = pages[:limit]
        return [page_to_svg(p) for p in pages]
