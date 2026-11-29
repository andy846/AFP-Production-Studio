"""Read-only native search over confirmed page groups and inline AFP tags."""
from collections import defaultdict
from heapq import merge
from itertools import chain
from operator import itemgetter

from afpstudio.document_model.index_scope import UNSUPPORTED_CODEC, declared_codec
from afpstudio.document_model.structure import build_structure_index
from afpstudio.viewer.index import BDT, BNG, BPG, HEADER_BYTES


INDEX_RESULT_LIMIT = 100
DETAIL_RESULT_LIMIT = 64
_RAW_CHUNK_SIZE = 252
_DECLARED = "decoded_declared"
_UNVERIFIED = "decoded_unverified"
_DECODED = (_DECLARED, _UNVERIFIED)
_COVERAGE = "named_page_groups_and_inline_tle"
_NULL_GROUP = {"group": None, "first_page": None, "last_page": None}
_NULL_LOCATION = {"document_id": None, "page": None, **_NULL_GROUP}


def _group_info(scope):
    return {"group": scope.name, "first_page": scope.first_page, "last_page": scope.last_page}


def _result_group(scope):
    valid = scope.verified
    metadata = _group_info(scope) if valid else {**_NULL_GROUP, "group": scope.name}
    if not valid:
        status = "invalid_scope"
    elif scope.first_page is None:
        status = "empty_group"
    elif scope.name is None:
        status = "unnamed_group"
    else:
        status = "confirmed_group"
    return {"kind": "group", "offset": scope.offset, "document_id": scope.document_id if valid else None,
            "label": scope.name, "value": None, "page": scope.first_page if valid else None,
            "status": status, **metadata}


def _tag_text(entry, fallback):
    """Return a conservative interpretation of one TLE, keeping raw evidence."""
    if entry["status"] != "raw_encoding_unknown":
        return None, None, entry["status"]
    triplets = entry["triplets"]
    if any(kind == 0x02 and data[:1] in (b"\x0d", b"\x87", b"\x83") for _, kind, data in triplets):
        return None, None, "explicit_reference"
    if entry["placement"] is not None:
        return None, None, entry["placement"]
    scope = entry["scope"]
    if scope is None or not scope.verified:
        return None, None, "invalid_scope"
    if scope.aeg_start is not None and entry["offset"] < scope.aeg_start:
        return None, None, "unsupported_placement"

    codec = scope.codec
    text = {}
    fallback_used = False
    seen = set()
    for _, kind, data in triplets:
        if len(data) > 252:
            return None, None, "malformed"
        if kind == 0x01:
            codec = declared_codec(data)
            if codec == UNSUPPORTED_CODEC:
                return None, None, "unsupported_encoding"
            continue
        role = (kind, data[:1]) if kind == 0x02 else (kind, None)
        if role in seen:
            return None, None, "duplicate_triplets"
        seen.add(role)
        if kind == 0x80 and len(data) == 8 and data[0] < 0x80 and data[4] < 0x80:
            # Attribute Qualifier carries sequence and level, not a target.
            continue
        if kind == 0x02 and data[:2] == b"\x0c\x00" and len(data) > 2:
            # Optional process-element name is separate from the attribute name.
            continue
        if kind not in (0x02, 0x36):
            return None, None, "unsupported_triplet"
        expected = b"\x0b\x00" if kind == 0x02 else b"\x00\x00"
        if len(data) < 2 or data[:2] != expected:
            return None, None, "unsupported_attribute_format"
        if codec == UNSUPPORTED_CODEC:
            return None, None, "unsupported_encoding"
        value = data[2:].decode(codec or fallback)
        if (value and not value.isprintable()) or (kind == 0x02 and not value.strip(" ")):
            return None, None, "undecodable"
        text[kind] = value or None
        fallback_used |= bool(value) and codec is None
    if len(text) != 2:
        return None, None, "unsupported_attribute_format"
    return text[0x02], text[0x36], _UNVERIFIED if fallback_used else _DECLARED


def _tag_result(entry, fallback):
    label, value, status = _tag_text(entry, fallback)
    metadata = _NULL_LOCATION
    scope = entry["scope"]
    if status in _DECODED:
        group = scope.group
        page = scope.page if scope.field == BPG else scope.first_page
        metadata = {"document_id": scope.document_id, "page": page,
                    **(_group_info(group) if group else _NULL_GROUP)}
    elif status == "document_level" and scope.verified:
        metadata = {**_NULL_LOCATION, "document_id": scope.document_id}
    return {"kind": "tag", "offset": entry["offset"], "label": label, "value": value,
            "status": status, **metadata}


class QuickIndex:
    def __init__(self, document, fallback, context):
        structure = build_structure_index(
            document.path, document.index, max_items=50000, verified_codec=fallback,
            check_cancelled=context.check_cancelled,
        )
        self._complete = structure["complete"]
        self._limited = structure["limited"]
        scopes = structure["scopes"]
        self._groups = tuple(_result_group(scope) for scope in scopes.groups)
        self._has_group = any(row["label"] and row["status"] != "invalid_scope" for row in self._groups)
        self._pages = scopes.pages
        self._scopes = scopes
        self._navigation = None
        self._tags = {entry["offset"]: entry for entry in structure["tags"]}
        self._tag_rows = {}
        self._rows_for_codec(fallback, context)

    def _rows_for_codec(self, codec, context):
        if codec not in self._tag_rows:
            rows = []
            unsupported, unverified = 0, 0
            for i, entry in enumerate(self._tags.values()):
                if i % 256 == 0:
                    context.check_cancelled()
                row = _tag_result(entry, codec)
                status = row["status"]
                unsupported += status not in _DECODED
                unverified += status == _UNVERIFIED
                rows.append(row)
            context.check_cancelled()
            self._tag_rows[codec] = (rows, unsupported, unverified)
        return self._tag_rows[codec]

    def search(self, query, kind, codec, cursor, context, *, tag_name='', tag_value=''):
        tags, unsupported, unverified = self._rows_for_codec(codec, context)
        if tag_name or tag_value:
            rows = tags
        elif kind == "groups" or (kind == "all" and query == ""):
            rows = self._groups
        elif kind == "tags":
            rows = tags
        else:
            rows = merge(self._groups, tags, key=itemgetter("offset"))
        needle = query.casefold()
        name = tag_name.casefold()
        total = 0
        items = []
        for i, row in enumerate(rows):
            if i % 256 == 0:
                context.check_cancelled()
            if needle and not any(needle in (row[key] or "").casefold() for key in ("label", "value")):
                continue
            if name and name != (row['label'] or '').casefold():
                continue
            if tag_value and tag_value != row['value']:
                continue
            if cursor <= total < cursor + INDEX_RESULT_LIMIT:
                items.append(dict(row))
            total += 1
        end = cursor + len(items)
        return {"items": items, "total": total, "next_cursor": end if end < total else None,
                "complete": self._complete and unsupported == 0, "coverage": _COVERAGE,
                "has_index": self._has_group or len(tags) > unsupported, "limited": self._limited,
                "unsupported_tags": unsupported, "unverified_tags": unverified,
                "group_total": len(self._groups), "tag_total": len(tags), "codec": codec}

    def _navigation_index(self, context):
        if self._navigation is None:
            children = defaultdict(list)
            scopes = chain(self._scopes.documents, self._scopes.groups, self._pages.values())
            for number, scope in enumerate(scopes):
                if number % 256 == 0:
                    context.check_cancelled()
                if not scope.verified:
                    continue
                parent = scope.parent.offset if scope.field != BDT else None
                kind = {BDT: "document", BNG: "group", BPG: "page"}[scope.field]
                first = scope.page if scope.field == BPG else scope.first_page
                last = scope.page if scope.field == BPG else scope.last_page
                children[parent].append({"offset": scope.offset, "kind": kind, "label": scope.name,
                                         "document_id": scope.document_id, "page": first, "last_page": last})
            positions = {}
            for parent, entries in children.items():
                context.check_cancelled()
                entries.sort(key=itemgetter("offset"))
                for position, row in enumerate(entries):
                    positions[row["offset"]] = parent, position
            self._navigation = children, positions
        return self._navigation

    def navigate(self, parent, cursor, page, context):
        children, positions = self._navigation_index(context)
        path, windows = [], []
        if page is not None:
            scope = self._pages.get(page)
            offset = scope.offset if scope is not None and scope.offset in positions else None
            while offset is not None:
                ancestor, position = positions[offset]
                path.append(offset)
                windows.append({"parent": ancestor, "cursor": position // INDEX_RESULT_LIMIT * INDEX_RESULT_LIMIT})
                offset = ancestor
            path.reverse()
            windows.reverse()
        elif parent is not None and parent not in positions:
            raise ValueError("Select an indexed group or document.")
        entries = children.get(parent, ()) if page is None else ()
        end = cursor + INDEX_RESULT_LIMIT
        return {"items": [{**row, "has_children": row["offset"] in children} for row in entries[cursor:end]],
                "parent": parent, "cursor": cursor, "next_cursor": end if end < len(entries) else None,
                "path": path, "windows": windows, "page": page,
                "complete": self._complete, "limited": self._limited}

    def tag_details(self, offset, cursor):
        entry = self._tags.get(offset)
        if entry is None:
            raise ValueError("Select an indexed TLE offset.")
        triplets = entry["triplets"]
        payload = entry["payload"]
        start = 0
        if triplets:
            pos, _, data = triplets[-1]
            start = pos + 2 + len(data)
        chunks = range(start, len(payload), _RAW_CHUNK_SIZE)
        total = len(triplets) + len(chunks)
        end = min(total, cursor + DETAIL_RESULT_LIMIT)
        payload_offset = offset + HEADER_BYTES
        items = [{"id": kind, "offset": payload_offset + pos, "raw_hex": data.hex()}
                 for pos, kind, data in triplets[cursor:end]]
        for pos in chunks[max(0, cursor - len(triplets)):max(0, end - len(triplets))]:
            items.append({"id": None, "offset": payload_offset + pos,
                          "raw_hex": payload[pos:pos + _RAW_CHUNK_SIZE].hex()})
        return {"items": items, "total": total, "offset": offset, "cursor": cursor,
                "next_cursor": end if end < total else None,
                "complete": entry["status"] == "raw_encoding_unknown", "coverage": "raw_tle_triplets",
                "status": entry["status"]}

    def verifies_single_document(self, page_count):
        docs = self._scopes.documents
        return (self._complete and len(docs) == 1 and docs[0].verified
                and (docs[0].first_page, docs[0].last_page) == (1, page_count))

    def page_group(self, page):
        scope = self._pages.get(page)
        if scope is None or not scope.verified:
            return {"document_id": None, **_NULL_GROUP}
        group = scope.group
        return {"document_id": scope.document_id, **(_group_info(group) if group else _NULL_GROUP)}
