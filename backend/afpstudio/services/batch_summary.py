"""File-level counts from existing verified page scopes and resolved media evidence."""
from collections import Counter

from afpstudio.document_model.structure import build_structure_index
from afpstudio.preflight.media import KWD_MEDIA_TYPE_LOCAL_ID_HIGH, KWD_MEDIA_TYPE_LOCAL_ID_LOW
from afpstudio.services.sheet_preview import layout_for
from afpstudio.viewer.index import BNG


def _media_type(definition):
    if (definition is None or not definition.complete or not definition.media_types_valid
            or not definition.media_types or (definition.form_scope and not definition.form_scope.complete)):
        return None
    copy_fields = definition.call_tray_copy_fields
    if len(copy_fields) != 1 or not copy_fields[0][2]:
        return None
    modifications = {}
    for _, modification, valid in definition.call_tray_modification_fields:
        if not valid or modification is None or modification.identifier in modifications:
            return None
        modifications[modification.identifier] = modification
    chosen = set()
    for group in copy_fields[0][1]:
        if not 1 <= group.starting_copy <= group.ending_copy:
            return None
        modification = modifications.get(group.mmc_identifier)
        if group.mmc_identifier and modification is None:
            return None
        high = modification.keyword(KWD_MEDIA_TYPE_LOCAL_ID_HIGH) if modification else []
        low = modification.keyword(KWD_MEDIA_TYPE_LOCAL_ID_LOW) if modification else []
        if high or low:
            if len(high) != 1 or len(low) != 1:
                return None
            chosen.add(definition.media_types.get(modification.media_type_local_id))
        else:
            return None
    return next(iter(chosen)) if len(chosen) == 1 else None


def summarize(document, codec, diagnostic, context):
    empty = {"pages": None, "groups": None, "nested": None, "ungrouped": None, "sheets": None, "media": []}
    if diagnostic:
        return {**empty, "status": "Partial", "note": "No verified explicit document pages."}
    report = document.preflight
    index = document.index
    page_count = index.page_count
    if (index.truncated or not report.parse_complete or len(report.pages) != page_count
            or any(index.scopes[start] for start in index.page_field_starts) or 0xD3AFAF in index.sf_ids):
        return {**empty, "status": "Partial", "note": "Source page framing is incomplete or unsupported."}
    structure = build_structure_index(document.path, document.index, max_items=150_000, verified_codec=codec,
                                      include_tags=False, check_cancelled=context.check_cancelled)
    scopes = structure["scopes"]
    groups_verified = (structure["complete"] and len(scopes.pages) == page_count
                       and all(scope.verified for scope in scopes.pages.values())
                       and all(scope.verified for scope in scopes.groups))
    top = nested = ungrouped = None
    if groups_verified:
        top = nested = 0
        for group in scopes.groups:
            if group.first_page is not None:
                if group.parent.field == BNG:
                    nested += 1
                else:
                    top += 1
        ungrouped = sum(scope.group is None for scope in scopes.pages.values())
    media = Counter()
    type_by_definition = {}
    for index, page in enumerate(report.pages):
        if index % 256 == 0:
            context.check_cancelled()
        definition = page.applicable_medium
        key = id(definition)
        if key not in type_by_definition:
            type_by_definition[key] = _media_type(definition)
        name = type_by_definition[key] if page.requested.call_tray_status != "conflict" else None
        media[name] += 1
    sheets = None
    reason = "Sheet layout needs one verified AFP document."
    if groups_verified and page_count and len(scopes.documents) == 1:
        mode, reason = layout_for(document, context)
        if mode is not None:
            sheets = page_count if mode == "simplex" else (page_count + 1) // 2
    notes = []
    if not groups_verified:
        notes.append("Group boundaries could not be verified.")
    elif not top:
        notes.append("No top-level page groups.")
    elif ungrouped:
        notes.append("Some pages do not belong to a top-level group.")
    if None in media:
        notes.append("Some pages have an undetermined Media Type.")
    if sheets is None:
        notes.append(reason)
    rows = [{"media_type": name, "pages": count, "sheets": sheets if name is not None and len(media) == 1 else None,
             "status": "Identified" if name is not None else "Undetermined",
             "note": (reason or "") if name is not None else "Applicable Media Type unavailable or conflicting."}
            for name, count in sorted(media.items(), key=lambda item: (item[0] is None, item[0] or ""))]
    status = "Partial" if not groups_verified else ("Attention" if notes else "Complete")
    return {"pages": page_count, "groups": top, "nested": nested, "ungrouped": ungrouped,
            "sheets": sheets, "media": rows, "status": status, "note": " ".join(notes)}
