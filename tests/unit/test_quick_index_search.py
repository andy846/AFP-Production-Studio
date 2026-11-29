"""Native quick index contract over synthetic AFP streams."""
from hashlib import sha256
from pathlib import Path

import pytest
from afpstudio.services.contracts import OpenOptions, ServiceContext, SourceSnapshot
from afpstudio.services.documents import DocumentService
from afpstudio.testing import synthetic as sf
from afpstudio.viewer.jobs import JobCancelled


TLE = 0xD3A090


def tag(value="0012", label="Account", prefix=b"", suffix=b"", codec="cp500", flags=0):
    return sf.structured_field(TLE,
        prefix + sf.triplet(2, b"\x0b\x00" + label.encode(codec))
        + sf.triplet(0x36, b"\x00\x00" + value.encode(codec)) + suffix, flags=flags)


def page(*fields):
    return sf.bpg() + sf.pgd(210, 297) + b"".join(fields) + sf.epg()


def open_job(tmp_path, fields, *, fmt="standard", codec="cp500"):
    raw = b"".join(fields if fmt == "standard" else
                   [(len(data) + 4).to_bytes(2, "big") + b"\0\0" + data for data in fields])
    path = tmp_path / "synthetic.afp"
    path.write_bytes(raw)
    service = DocumentService()
    return service, service.open_source(SourceSnapshot(path, sha256(raw).hexdigest()),
                                        OpenOptions(input_format=fmt, codepage=codec))


@pytest.mark.parametrize("fmt", ["standard", "rdw"])
def test_literal_tag_results_preserve_duplicates_and_physical_offsets(tmp_path, fmt):
    fields = [sf.bdt(), sf.bng("SET001"), tag(), sf.bpg(), sf.pgd(210, 297), tag(), tag(),
              sf.epg(), sf.bpg(), sf.epg(), sf.eng("SET001"), sf.edt()]
    service, handle = open_job(tmp_path, fields, fmt=fmt)
    result = service.search_index(handle)
    group, = result["items"]
    assert (group["kind"], group["group"], group["document_id"]) == ("group", "SET001", 1)
    assert (group["page"], group["first_page"], group["last_page"]) == (1, 1, 2)
    assert result["complete"] and result["next_cursor"] is None
    hits = service.search_index(handle, "aCcOuNt")["items"]
    assert [(item["label"], item["value"], item["page"]) for item in hits] == [
        ("Account", "0012", 1), ("Account", "0012", 1), ("Account", "0012", 1),
    ]
    assert [(item["first_page"], item["last_page"]) for item in hits] == [(1, 2), (1, 2), (1, 2)]
    assert len(service.search_index(handle, "0012", kind="tags")["items"]) == 3
    assert not service.search_index(handle, "[0-9]", kind="tags")["items"]
    assert not service.search_index(handle, " 0012 ", kind="tags")["items"]
    raw = (tmp_path / "synthetic.afp").read_bytes()
    for item in hits:
        off = item["offset"]
        assert raw[off:off + len(tag())] == tag()
        details = service.index_tag_details(handle, off)
        assert [triplet["id"] for triplet in details["items"]] == [2, 0x36]
        assert details["items"][0]["offset"] == off + 9
        assert bytes.fromhex(details["items"][0]["raw_hex"]) == b"\x0b\x00" + "Account".encode("cp500")


def test_document_index_overlay_late_group_and_explicit_reference_are_raw(tmp_path):
    service, handle = open_job(tmp_path, [
        sf.bdt(), tag("document"), sf.bng("FIRST"), sf.structured_field(0xD3A8A7),
        tag("external"), sf.structured_field(0xD3A9A7), tag("reference", suffix=sf.fqn_triplet(0x87, "PAGE")),
        page(sf.structured_field(0xD3A8DF), tag("overlay"), sf.structured_field(0xD3A9DF),
             sf.structured_field(0xD3A8C9), tag("inner AEG"), sf.structured_field(0xD3A9C9), tag("inline")),
        tag("late"), sf.eng("FIRST"), sf.edt(), tag("trailing"),
    ])
    rows = service.search_index(handle, kind="tags")["items"]
    assert len(rows) == 8
    assert [row["page"] for row in rows] == [None, None, None, None, None, 1, None, None]
    assert [row["value"] for row in rows if row["value"] is not None] == ["inline"]
    assert rows[2]["status"] == "explicit_reference"
    assert not service.search_index(handle, "external", kind="tags")["items"]


@pytest.mark.parametrize("boundary", ["unclosed_page", "nested_page", "crossed_group", "wrong_end_name", "crossed_document"])
def test_malformed_scope_never_reparents_inner_tle(tmp_path, boundary):
    cases = {
        "unclosed_page": [sf.bpg(), tag(), sf.eng("INNER"), sf.eng("OUTER"), sf.edt()],
        "nested_page": [sf.bpg(), sf.bpg(), tag(), sf.epg(), sf.epg(), sf.eng("INNER"), sf.eng("OUTER"), sf.edt()],
        "crossed_group": [sf.bpg(), sf.eng("INNER"), tag(), sf.epg(), sf.eng("OUTER"), sf.edt()],
        "wrong_end_name": [tag(), page(), sf.eng("OUTER"), sf.edt()],
        "crossed_document": [tag(), page(), sf.edt(), sf.eng("INNER"), sf.eng("OUTER")],
    }
    service, handle = open_job(tmp_path, [
        sf.bdt(), sf.bng("OUTER"), sf.bng("INNER"), *cases[boundary],
        sf.bdt(), sf.bng("AFTER"), tag("later"), page(), sf.eng("AFTER"), sf.edt(),
    ])
    report = service.search_index(handle, kind="tags")
    unsafe, later = report["items"]
    assert (unsafe["page"], unsafe["group"], unsafe["first_page"], unsafe["last_page"]) == (None, None, None, None)
    assert (later["page"], later["group"], later["document_id"]) == (handle.indexed_page_count, "AFTER", 2)
    assert not report["complete"]
    assert all(row["page"] is None for row in service.search_index(handle, kind="groups")["items"][:2])


def test_valid_nested_scopes_and_ungrouped_text_hits(tmp_path):
    service, handle = open_job(tmp_path, [
        sf.bdt(), sf.bng("OUTER"), page(), sf.bng("INNER"), page(sf.ptx_text([("A match", 240)])),
        sf.eng("INNER"), page(), sf.eng("OUTER"), page(sf.ptx_text([("A match", 240)])), sf.edt(),
    ])
    outer, inner = service.search_index(handle, kind="groups")["items"]
    assert [(item["page"], item["last_page"]) for item in (outer, inner)] == [(1, 3), (2, 2)]
    with_groups = service.search(handle, "match", include_groups=True)["items"]
    assert [(item["group"], item["first_page"], item["last_page"], item["document_id"]) for item in with_groups] == [
        ("INNER", 2, 2, 1), (None, None, None, 1),
    ]
    legacy = service.search(handle, "match")["items"]
    assert [set(item) for item in legacy] == [{"page", "offset", "text"}] * 2


def test_declared_encoding_overrides_default_and_unknown_tags_remain_raw(tmp_path):
    declare = lambda n: sf.triplet(1, b"\x00\x00" + n.to_bytes(2, "big"))
    service, handle = open_job(tmp_path, [sf.bdt(), sf.bng("GROUP"),
        tag("[X]", prefix=declare(37), codec="cp037"), tag("[Y]", codec="cp037"),
        tag("[Z]", prefix=declare(1200)), tag("anything", suffix=sf.triplet(0x36, b"\x00\x00OTHER")),
        tag("bad\0value"), tag("escaped", flags=1), tag("fragment", suffix=b"\x0c\x36"),
        page(), sf.eng("GROUP"), sf.edt(),
    ], codec="cp500")
    result = service.search_index(handle, kind="tags")
    assert [(row["value"], row["status"]) for row in result["items"]] == [
        ("[X]", "decoded_declared"), ("¬Y|", "decoded_unverified"),
        (None, "unsupported_encoding"), (None, "duplicate_triplets"),
        (None, "undecodable"), (None, "unsupported_flags"), (None, "malformed"),
    ]
    assert not result["complete"]
    assert service.search_index(handle, "[Y]", kind="tags", codec="cp037")["total"] == 1
    assert service.search_index(handle, "[X]", kind="tags", codec="cp037")["total"] == 1
    for row in result["items"][2:]:
        assert row["page"] is None
        assert service.index_tag_details(handle, row["offset"])["items"]


def test_canceled_lazy_build_is_retried_and_reused_without_payload_reads(tmp_path, monkeypatch):
    service, handle = open_job(tmp_path, [sf.bdt(), sf.bng("GROUP"), *[tag("0001")] * 520,
                                        page(), sf.eng("GROUP"), sf.edt()])
    calls = 0

    def cancel():
        nonlocal calls
        calls += 1
        if calls == 4:
            raise JobCancelled()

    with pytest.raises(JobCancelled):
        service.search_index(handle, kind="tags", context=ServiceContext(check_cancelled=cancel))
    result = service.search_index(handle, "0001")
    assert result["total"] == 520
    assert 0 < result["next_cursor"] < 520
    assert len(result["items"]) == result["next_cursor"]

    def forbid(*_, **__):
        raise AssertionError("Cached index queries must not open the source")

    monkeypatch.setattr(Path, "open", forbid)
    more = service.search_index(handle, "0001", cursor=result["next_cursor"], codec="cp037")
    assert more["total"] == 520
    assert more["items"][0]["offset"] > result["items"][-1]["offset"]
    assert service.index_tag_details(handle, more["items"][0]["offset"])["total"] == 2


def test_no_tag_and_missing_metadata_remain_distinct(tmp_path):
    service, handle = open_job(tmp_path, [sf.bdt(), sf.bng("EMPTY"), sf.eng("EMPTY"), page(), sf.edt()])
    group, = service.search_index(handle)["items"]
    assert (group["page"], group["first_page"], group["last_page"], group["value"]) == (None, None, None, None)
    assert service.search_index(handle, kind="tags")["items"] == []
    assert service.search_index(handle, "missing")["total"] == 0
    with pytest.raises(ValueError):
        service.index_tag_details(handle, group["offset"])
    for kwargs in ({"kind": "tag"}, {"codec": "utf-8"}, {"cursor": True}, {"query": 1}, {"query": "x" * 257}):
        with pytest.raises(ValueError):
            service.search_index(handle, **kwargs)


def test_raw_and_triplet_caps_keep_verified_group_spans(tmp_path):
    payload = sf.triplet(0x65, b"A" * 250) * 250
    oversized = sf.structured_field(TLE, payload, flags=1)
    service, handle = open_job(tmp_path, [
        sf.bdt(), sf.bng("LARGE"), tag("known"), *[oversized] * 80,
        page(), sf.eng("LARGE"), sf.edt(),
    ])
    report = service.search_index(handle, "known", kind="tags")
    assert report["limited"] and not report["complete"]
    hit, = report["items"]
    assert (hit["page"], hit["first_page"], hit["last_page"]) == (1, 1, 1)
    group, = service.search_index(handle)["items"]
    assert group["group"] == "LARGE" and group["page"] == 1


def test_triplet_details_are_paginated_and_preserve_null_value(tmp_path):
    qualifiers = sf.triplet(0x80, b"\0" * 8) * 161
    service, handle = open_job(tmp_path, [
        sf.bdt(), sf.bng("GROUP"), tag(suffix=qualifiers), tag(value=""),
        tag(value=" 0012 "), page(), sf.eng("GROUP"), sf.edt(),
    ])
    rows = service.search_index(handle, kind="tags")["items"]
    assert rows[0]["status"] == "duplicate_triplets"
    assert rows[1]["label"] == "Account" and rows[1]["value"] is None
    assert rows[2]["value"] == " 0012 "
    assert service.search_index(handle, " 0012 ", kind="tags")["total"] == 1

    offset = rows[0]["offset"]
    detail = service.index_tag_details(handle, offset)
    assert detail["total"] == 163
    assert detail["next_cursor"] is not None
    items = detail["items"]
    while detail["next_cursor"] is not None:
        detail = service.index_tag_details(handle, offset, cursor=detail["next_cursor"])
        items.extend(detail["items"])
    assert len(items) == 163
    assert [item["offset"] for item in items] == sorted({item["offset"] for item in items})


def test_inherited_and_positional_codecs_apply_to_inline_tle(tmp_path):
    declare = lambda n: sf.triplet(1, b"\0\0" + n.to_bytes(2, "big"))
    bdt = sf.structured_field(sf.BDT, sf.encode_name("DOC") + b"\0\0" + declare(37))
    name = sf.triplet(0x02, b"\x0b\x00" + "[Label]".encode("cp037"))
    value = sf.triplet(0x36, b"\0\0" + "[Value]".encode("cp500"))
    process_name = sf.triplet(0x02, b"\x0c\x00" + "ID".encode("cp500"))
    mixed_tag = sf.structured_field(TLE, name + declare(500) + process_name + value)
    service, handle = open_job(tmp_path, [bdt, sf.bng("GROUP"), mixed_tag,
        tag("[Inherited]", codec="cp037"), page(), sf.eng("GROUP"), sf.edt()])
    rows = service.search_index(handle, kind="tags")["items"]
    assert [(row["label"], row["value"], row["status"]) for row in rows] == [
        ("[Label]", "[Value]", "decoded_declared"),
        ("Account", "[Inherited]", "decoded_declared"),
    ]


def test_page_tag_preceding_explicit_aeg_is_raw(tmp_path):
    service, handle = open_job(tmp_path, [sf.bdt(), sf.bpg(), tag("before"),
        sf.structured_field(0xD3A8C9), sf.pgd(210, 297), sf.structured_field(0xD3A9C9),
        tag("after"), sf.epg(), sf.edt()])
    early, valid = service.search_index(handle, kind="tags")["items"]
    assert early["page"] is None and early["value"] is None
    assert valid["page"] == 1 and valid["value"] == "after"
    assert valid["first_page"] is None and valid["last_page"] is None


def test_diagnostic_only_handle_keeps_index_queries_unavailable(tmp_path):
    service, handle = open_job(tmp_path, [sf.bdt(), tag(), sf.ptx_text([("Implicit", 240)]), sf.edt()])
    assert handle.diagnostic_only
    with pytest.raises(ValueError, match="explicit"):
        service.search_index(handle)
    with pytest.raises(ValueError, match="explicit"):
        service.index_tag_details(handle, len(sf.bdt()))
    assert service.inspect_fields(handle)["total"] == 4


@pytest.mark.parametrize("crossed", [False, True])
def test_replacement_fqn_names_control_group_bracket_matching(tmp_path, crossed):
    def group(field, effective):
        return sf.structured_field(field, sf.encode_name("TOKEN") + sf.fqn_triplet(0x01, effective))

    inner_end, outer_end = ("OUTER", "INNER") if crossed else ("INNER", "OUTER")
    service, handle = open_job(tmp_path, [
        sf.bdt(), group(sf.BNG, "OUTER"), tag("outer"), group(sf.BNG, "INNER"), tag("inner"),
        page(), group(sf.ENG, inner_end), group(sf.ENG, outer_end), sf.edt(),
    ])
    result = service.search_index(handle, kind="groups")
    assert [row["label"].strip() for row in result["items"]] == ["OUTER", "INNER"]
    assert [row["page"] for row in result["items"]] == ([None, None] if crossed else [1, 1])
    assert result["complete"] is (not crossed)
    assert [row["page"] for row in service.search_index(handle, kind="tags")["items"]] == (
        [None, None] if crossed else [1, 1]
    )


@pytest.mark.parametrize("nested", [False, True])
def test_print_file_wrapper_cannot_hide_nested_document(tmp_path, nested):
    bpf, epf = sf.structured_field(0xD3A8A5), sf.structured_field(0xD3A9A5)
    document = [sf.bdt(), sf.bng("GROUP"), tag(), page(), sf.eng("GROUP"), sf.edt()]
    wrapped = [bpf, *document, epf]
    service, handle = open_job(tmp_path, [sf.bdt(), *wrapped, sf.edt()] if nested else wrapped)
    group, = service.search_index(handle)["items"]
    raw_tag, = service.search_index(handle, kind="tags")["items"]
    assert group["page"] == raw_tag["page"] == (None if nested else 1)
    assert service.search_index(handle)["complete"] is (not nested)

@pytest.mark.parametrize("fmt", ["standard", "rdw"])
def test_exact_tag_filters_and_lazy_group_navigation(tmp_path, fmt):
    service, handle = open_job(tmp_path, [
        sf.bdt(), sf.bng("SAME"), tag(), sf.bpg(), sf.epg(), sf.bng("SAME"), sf.bpg(), tag(), sf.epg(),
        sf.eng("SAME"), sf.bpg(), tag("12"), sf.epg(), sf.eng("SAME"), sf.bpg(), sf.epg(), sf.edt(),
    ], fmt=fmt)
    exact = service.search_index(handle, tag_name="account", tag_value="0012")
    assert [row["page"] for row in exact["items"]] == [1, 2]
    assert [row["page"] for row in service.search_index(handle, tag_value="12")["items"]] == [3]
    root, = service.navigate_index(handle)["items"]
    outer, ungrouped = service.navigate_index(handle, parent=root["offset"])["items"]
    assert ungrouped["page"] == 4
    children = service.navigate_index(handle, parent=outer["offset"])["items"]
    assert [row["kind"] for row in children] == ["page", "group", "page"]
    inner = children[1]
    assert outer["offset"] != inner["offset"] and inner["label"] == outer["label"]
    assert service.navigate_index(handle, page=2)["path"] == [root["offset"], outer["offset"], inner["offset"], service.navigate_index(handle, parent=inner["offset"])["items"][0]["offset"]]
