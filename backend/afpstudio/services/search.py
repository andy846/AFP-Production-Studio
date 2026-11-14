"""The existing preview-text search, usable without HTTP or a job scheduler."""
from __future__ import annotations

from afpstudio.document_model.model import SourceChangedError
from afpstudio.viewer.renderer import RenderError, TextSearchReplay


def search_preview(document, query, codepage, context, *, is_current=lambda: True):
    if not isinstance(query, str) or not query.strip() or len(query) > 256:
        raise ValueError("Enter a search query of at most 256 characters.")
    if codepage not in ("cp037", "cp500"):
        raise ValueError("Select a supported fallback code page.")
    document.check_sources()
    needle = query.strip().casefold()
    total = document.page_count
    indexed = document.index.page_count
    items = []
    scanned = 0
    incomplete = total - indexed
    limited = work_limited = False
    replay = TextSearchReplay(document.path, document.index)
    for page in range(indexed):
        context.check_cancelled()
        context.progress(page / max(1, total), f"Searching page {page + 1} of {total}.")
        if not is_current():
            raise SourceChangedError("The document was closed during search.")
        if not replay.allow_page(page):
            work_limited = True
            break
        try:
            result = document.renderer.text_runs(page, codepage=codepage, replay=replay)
        except RenderError:
            incomplete += 1
            continue
        scanned += 1
        if not result["complete"]:
            incomplete += 1
        for run in result["items"]:
            start = run["text"].casefold().find(needle)
            if start < 0:
                continue
            if len(items) == 200:
                limited = True
                break
            items.append({"page": run["page"], "offset": run["offset"],
                          "text": run["text"][max(0, start - 60):start + len(query) + 60]})
        if limited:
            break
    context.check_cancelled()
    document.check_sources()
    return {"items": items, "scanned_pages": scanned, "total_pages": total,
            "complete": not (incomplete or limited or work_limited or document.index.truncated),
            "incomplete_pages": incomplete, "limited": limited, "work_limited": work_limited,
            "coverage": "preview_text_runs_not_production_verified"}
