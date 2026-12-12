"""Conservative one-up page pairing for read-only sheet inspection."""
from afpstudio.preflight.media import (
    DUPLEX_CONTROL_NAMES,
    KWD_DUPLEX_CONTROL,
    KWD_MEDIA_DESTINATION_SELECTOR_HIGH,
    KWD_MEDIA_DESTINATION_SELECTOR_LOW,
    KWD_MEDIA_SOURCE_SELECTOR,
    KWD_MEDIA_SOURCE_SELECTOR_FORMAT,
    KWD_MEDIA_TYPE_LOCAL_ID_HIGH,
    KWD_MEDIA_TYPE_LOCAL_ID_LOW,
)


def layout_for(document, context):
    """Return (sides, failure reason) from observed source media, not estimates."""
    analysis = document.analysis
    report = document.preflight
    if (not report.parse_complete or document.index.truncated or analysis.documents != 1
            or analysis.warnings or analysis.unsupported):
        return None, "Sheet Preview needs a complete single AFP document."
    if len(analysis.invokes) > 1 or any(
        entry.malformed or not entry.call_tray_valid or entry.in_page or entry.orientation is not None
        or entry.medium_map_page_number is not None or entry.offset >= report.pages[0].offset
        for entry in analysis.invokes
    ):
        return None, "Medium Map is repeated, switched or uses unsupported placement."
    return layout_for_pages(document, report.pages, context)


def layout_for_pages(document, pages, context, *, copy_ranges=False):
    """Validate one run whose boundaries and IMM placement were checked by the caller."""
    analysis = document.analysis
    first = pages[0]
    request = first.requested
    name = first.medium_map
    definition = None
    position_source = analysis
    if request.definition_source == "document" and name:
        definition = analysis.definition(name)
    elif request.definition_source == "external_form_def" and name:
        matches = [(source, source.definition(name)) for source in document.external_media.values()]
        matches = [(source, item) for source, item in matches if item is not None]
        if len(matches) == 1:
            position_source, definition = matches[0]
    if (definition is None or not definition.complete or not definition.simple_begin
            or (definition.form_scope and not definition.form_scope.complete)):
        return None, "The effective FormDef or Medium Map could not be verified."
    positions = definition.default_positions
    if (analysis.has_special_sheet_controls or position_source.has_special_sheet_controls
            or positions != [True]):
        return None, "The page placement is outside the supported default 1-up layout."
    mode = _copy_mode(definition, copy_ranges=copy_ranges)
    if mode is None and copy_ranges:
        return None, "Check copy ranges, paired sides and medium controls. Only consecutive, uniform copies are supported."
    if mode is None:
        return None, "Copy subgroups or special medium controls cannot be verified for one copy."
    dimensions = request.medium_width_mm, request.medium_height_mm
    for index, sheet_page in enumerate(pages):
        if index % 256 == 0:
            context.check_cancelled()
        current = sheet_page.requested
        resolved = sheet_page.resolved
        width, height = current.page_width_mm, current.page_height_mm
        paper = resolved.paper_size
        if (sheet_page.medium_map != name or current.definition_source != request.definition_source
                or (current.medium_width_mm, current.medium_height_mm) != dimensions
                or current.duplex != mode or current.call_tray_status in {"unresolved", "conflict"}
                or (resolved.duplex and resolved.duplex not in (mode, "unknown"))):
            return None, "Paper source or duplex settings change or conflict."
        if (None in (*dimensions, width, height)
                or width > dimensions[0] + 1 or height > dimensions[1] + 1
                or (paper and (abs(paper.width_mm - dimensions[0]) > 1 or abs(paper.height_mm - dimensions[1]) > 1))):
            return None, "Physical paper and page dimensions could not be reconciled."
    return mode, None


def _copy_mode(definition, *, copy_ranges=False):
    count_fields = definition.call_tray_copy_fields
    if len(count_fields) != 1 or not count_fields[0][2]:
        return None
    groups = count_fields[0][1]
    if not groups or (not copy_ranges and any(
            (group.starting_copy, group.ending_copy) != (1, 1) for group in groups)):
        return None
    permitted = {KWD_DUPLEX_CONTROL, KWD_MEDIA_SOURCE_SELECTOR, KWD_MEDIA_SOURCE_SELECTOR_FORMAT,
                 KWD_MEDIA_TYPE_LOCAL_ID_HIGH, KWD_MEDIA_TYPE_LOCAL_ID_LOW, KWD_MEDIA_DESTINATION_SELECTOR_HIGH,
                 KWD_MEDIA_DESTINATION_SELECTOR_LOW}
    modifications = {}
    for _, modification, plain in definition.call_tray_modification_fields:
        if (not plain or modification is None or modification.identifier in modifications
                or modification.constant_data != 0xFF or modification.keywords.keys() - permitted
                or any(len(values) != 1 for values in modification.keywords.values())):
            return None
        modifications[modification.identifier] = modification
    modes = []
    for group in groups:
        modification = modifications.get(group.mmc_identifier)
        if modification is None:
            return None
        control = modification.duplex_control
        modes.append(DUPLEX_CONTROL_NAMES.get(1 if control is None else control))
    mode = modes[0]
    if mode not in ("simplex", "duplex-long-edge", "duplex-short-edge") or len(set(modes)) != 1:
        return None
    stride = 1 if mode == "simplex" else 2
    if len(groups) % stride:
        return None
    next_copy = 1
    for pos in range(0, len(groups), stride):
        front = groups[pos]
        if front.starting_copy != next_copy or front.ending_copy < next_copy:
            return None
        if stride == 2:
            back = groups[pos + 1]
            if (back.starting_copy, back.ending_copy) != (next_copy, front.ending_copy):
                return None
        next_copy = front.ending_copy + 1
    return mode
