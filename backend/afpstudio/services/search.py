"""The existing preview-text search, usable without HTTP or a job scheduler."""
from __future__ import annotations

from readafp.ptoca import MAX_RUNS_PER_PAGE

from afpstudio.document_model.model import SourceChangedError
from afpstudio.viewer.renderer import RenderError, TextSearchReplay

# Text search combines the page's text runs and its decoded text layer. Pack
# the source page and next run into a monotonic cursor shared with native UI.
CURSOR_STRIDE = 2 * MAX_RUNS_PER_PAGE + 1
RESULT_LIMIT = 200


def search_preview(document, query, codepage, context, *, is_current=lambda: True, cursor=None, limit=RESULT_LIMIT):
    if not isinstance(query, str) or not query.strip() or len(query) > 256:
        raise ValueError("Enter a search query of at most 256 characters.")
    if codepage not in ("cp037", "cp500"):
        raise ValueError("Select a supported fallback code page.")
    document.check_sources()
    needle = query.strip().casefold()
    total = document.page_count
    indexed = document.index.page_count
    paginated = cursor is not None
    if paginated and (type(cursor) is not int or cursor < 0 or (cursor and cursor >= indexed * CURSOR_STRIDE)):
        raise ValueError("Invalid AFP text search cursor.")
    if type(limit) is not int or not 1 <= limit <= RESULT_LIMIT:
        raise ValueError("Invalid AFP text search result limit.")
    first_page, first_run = divmod(cursor or 0, CURSOR_STRIDE)
    through = first_page
    next_cursor = None
    items = []
    scanned = 0
    incomplete = total - indexed
    limited = work_limited = False
    replay = TextSearchReplay(document.path, document.index)
    for page in range(first_page, indexed):
        context.check_cancelled()
        context.progress(page / max(1, total), f"Searching page {page + 1} of {total}.")
        if not is_current():
            raise SourceChangedError("The document was closed during search.")
        if not replay.allow_page(page):
            work_limited = True
            if paginated and page == first_page:
                # A page too expensive even in its own request cannot be retried forever.
                incomplete += 1
                through = page + 1
                continue
            if paginated:
                next_cursor = page * CURSOR_STRIDE
            break
        through = page + 1
        try:
            result = document.renderer.text_runs(page, codepage=codepage, replay=replay)
        except RenderError:
            incomplete += 1
            continue
        scanned += 1
        if not result["complete"]:
            incomplete += 1
        for ordinal, run in enumerate(result["items"]):
            if page == first_page and ordinal < first_run:
                continue
            start = run["text"].casefold().find(needle)
            if start < 0:
                continue
            if len(items) == limit:
                limited = True
                if paginated:
                    next_cursor = page * CURSOR_STRIDE + ordinal
                break
            items.append({"page": run["page"], "offset": run["offset"],
                          "text": run["text"][max(0, start - 60):start + len(query) + 60]})
        if limited:
            break
    context.check_cancelled()
    document.check_sources()
    result = {"items": items, "scanned_pages": scanned, "total_pages": total,
              "complete": not (incomplete or limited or work_limited or document.index.truncated),
              "incomplete_pages": incomplete, "limited": limited, "work_limited": work_limited,
              "coverage": "preview_text_runs_not_production_verified"}
    if paginated:
        result.update(first_page=first_page + 1, through_page=through, next_cursor=next_cursor)
    return result
