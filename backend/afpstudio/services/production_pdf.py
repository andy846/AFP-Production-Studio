"""Verified one-up AFP page planning for an offline production proof."""
from math import isfinite

from afpstudio.engineering.inline_fonts import InlineFonts
from afpstudio.engineering.pdf_export import (
    STANDALONE_PDF_DPI,
    PdfExportError,
    export_pdf,
)
from afpstudio.preflight.media import (
    IMM,
    KWD_MEDIA_DESTINATION_SELECTOR_HIGH,
    KWD_MEDIA_DESTINATION_SELECTOR_LOW,
)
from afpstudio.services.batch_summary import _media_type
from afpstudio.services.sheet_preview import _copy_mode
from afpstudio.viewer.renderer import PageResourceCache


def _block(reason, page=None):
    raise PdfExportError(reason, code="production_layout", details={"page": page})


def plan_pdf(document, page_group, context):
    analysis = document.analysis
    pages = document.preflight.pages
    if not pages or len(pages) != document.page_count or not document.parse_complete or document.index.truncated:
        _block("A complete AFP document with explicit pages is required.")
    definitions = {}
    for source in (analysis, *document.external_media.values()):
        if source.has_special_sheet_controls or source.has_unscoped_page_position or source.warnings or source.unsupported:
            _block("Unsupported positioning, imposition, or malformed media controls were found.")
        definitions.update((id(item), (item, _copy_mode(item), _media_type(item))) for item in source.medium_map_definitions)
    index = document.index
    invokes = {item.offset: item for item in analysis.invokes}
    for index0, (identifier, length) in enumerate(zip(index.sf_ids, index.lengths, strict=True)):
        if index0 % 1024 == 0:
            context.check_cancelled()
        if identifier == IMM and length != 17:
            _block("Use a named IMM without extended controls or positioning.")
    if any(i.malformed or not i.call_tray_valid or i.in_page or i.offset >= pages[-1].offset for i in invokes.values()):
        _block("An IMM lies outside the supported page boundary locations.")

    rows, source_pages = [], []
    mode, previous, sheet, orientation = None, None, 0, None
    open_front = None

    def pad(reason):
        nonlocal open_front
        rows.append({**open_front, "source_page": None, "side": "Back", "reason": reason})
        open_front = None

    for page in pages:
        context.check_cancelled()
        number = page.page_number
        requested = page.requested
        if id(page.applicable_medium) not in definitions:
            _block("No uniquely applicable FormDef and Medium Map.", number)
        medium, duplex, media_type = definitions[id(page.applicable_medium)]
        if (not medium.complete or not medium.simple_begin or medium.default_positions != [True]
                or (medium.form_scope is not None and not medium.form_scope.complete)
                or medium.descriptor is None or medium.descriptor.flag or medium.media_destinations
                or not medium.media_types_valid or (medium.media_types and media_type is None)):
            _block("The selected Medium Map is outside the verified 1-up layout.", number)
        if duplex is None or (mode is not None and duplex != mode):
            _block("Whole-file single-sided or one duplex mode is required, with one copy.", number)
        if any(mod.keyword(control) for _, mod, _ in medium.call_tray_modification_fields
               for control in (KWD_MEDIA_DESTINATION_SELECTOR_HIGH, KWD_MEDIA_DESTINATION_SELECTOR_LOW)):
            _block("Output tray destination controls are unsupported.", number)
        mode = duplex
        selectors = requested.call_tray_selectors
        if (requested.call_tray_status in {"unresolved", "conflict"}
                or len(selectors) > 1 or (not selectors and not media_type)):
            _block("The applicable CALL TRAY or Media Type could not be verified.", number)
        if requested.offset != previous:
            invocation = invokes.pop(requested.offset, None)
            if invocation is None or invocation.name != medium.name or invocation.offset >= page.offset:
                _block("The sheet boundary at a Medium Map change is unknown.", number)
            if open_front is not None:
                pad("AFP medium map eject")
        elif open_front is not None and open_front["medium_offset"] != medium.offset:
            _block("The paper source changes within a physical sheet.", number)
        previous = requested.offset
        width, height = requested.page_width_mm, requested.page_height_mm
        stock_size = medium.descriptor.width_mm, medium.descriptor.height_mm
        if any(value is None or not isfinite(value) or value <= 0 for value in (width, height, *stock_size)):
            _block("Page or paper dimensions are missing.", number)
        if any(abs(a - b) > .25 for a, b in zip((width, height), stock_size, strict=True)):
            _block("The page dimensions do not match the physical paper and supported placement.", number)
        landscape = width > height
        controls = medium.descriptor_controls
        if len(controls) != 1 or not controls[0][0] or controls[0][1] not in (None, int(landscape)):
            _block("Medium orientation or descriptor controls do not match the supported page placement.", number)
        if mode != "simplex" and orientation is not None and landscape != orientation:
            _block("Duplex printing needs a consistent page orientation.", number)
        orientation = landscape
        if open_front is None:
            sheet += 1
        row = {"source_page": number, "source_offset": page.offset, "group_first_page": page_group(number)["first_page"],
               "sheet": sheet, "side": "Back" if open_front is not None else "Front",
               "form_def": medium.form_map or "", "medium_map": medium.name, "medium_offset": medium.offset,
               "imm_offset": requested.offset, "call_tray": selectors[0] if selectors else None,
               "media_type": media_type or "", "width_mm": width, "height_mm": height, "reason": ""}
        rows.append(row)
        source_pages.append(number)
        open_front = row if mode != "simplex" and open_front is None else None
    if invokes:
        _block("An IMM has no uniquely verifiable effect on a source page.")
    if source_pages != list(range(1, document.page_count + 1)):
        _block("Source page order could not be reconciled.")
    if open_front is not None:
        pad("AFP end of document")
    return {"mode": mode, "landscape": bool(orientation), "source_pages": document.page_count, "pages": rows}


def render_pdf(document, target, plan, max_bytes, context):
    pages = plan["pages"] if plan is not None else ()
    blanks_after = [pages[index - 1]["source_page"] for index, row in enumerate(pages) if row["source_page"] is None]
    resources = None

    def render_page(page):
        nonlocal resources
        if resources is None:
            document.check_sources()
            inline_fonts = InlineFonts(document.path, document.index, context.check_cancelled)
            resources = PageResourceCache(document.path, document.index, inline_fonts=inline_fonts,
                                          goca_device_dpi=STANDALONE_PDF_DPI)
            context.check_cancelled()
        return document.page_svg(page, resources=resources)

    return export_pdf(
        document, target, dpi=STANDALONE_PDF_DPI, check_cancelled=context.check_cancelled,
        progress=lambda fraction: context.progress(fraction, f"Rendering PDF · {round(fraction * document.page_count):,} / "
                                                   f"{document.page_count:,} source pages"),
        strict=True, blanks_after=blanks_after, max_bytes=max_bytes, standalone=plan is None,
        render_page=render_page if plan is None else None,
        diagnostic_progress=lambda fraction: context.progress(
            fraction, f"Checking font findings · {round(fraction * document.page_count):,} / "
                      f"{document.page_count:,} source pages"),
    )
