"""AFP CALL TRAY evidence stays separate from production disposition."""
from __future__ import annotations

import csv
import hashlib
import io

import pytest
from openpyxl import load_workbook

from afpstudio.services.contracts import OpenOptions, SourceSnapshot
from afpstudio.services.documents import DocumentService
from afpstudio.testing import synthetic as sf


def _map(name, *controls):
    return sf.bmm(name) + b"".join(controls) + sf.emm(name)


def _form(name, *maps):
    return sf.bfm(name) + b"".join(maps) + sf.efm(name)


def _selector_control(identifier, value, extension):
    payload = bytes([identifier, 0xFF, 0xE1, value, 0xF4, sf.DUPLEX_SIMPLEX])
    return sf.structured_field(sf.MMC, payload + bytes.fromhex(extension))


def _selector_map(name, value, extension=""):
    return _map(name, sf.mcc([(1, 1, 1)]), _selector_control(1, value, extension))


def _document(*fields):
    return sf.bdt() + b"".join(fields) + sf.edt()


def _page(*fields):
    return sf.bpg() + b"".join(fields) + sf.epg()


def _open(tmp_path, data, form_defs=()):
    path = (tmp_path / "test.afp").resolve()
    path.write_bytes(data)
    service = DocumentService()
    handle = service.open_source(
        SourceSnapshot(path=path, sha256=hashlib.sha256(data).hexdigest()),
        OpenOptions(form_defs=form_defs),
    )
    return service, handle


def test_default_from_single_unnamed_inline_form_and_definition_paging(tmp_path):
    form = _form("", _selector_map("FIRST", 3), _selector_map("SECOND", 1))
    service, handle = _open(tmp_path, form + _document(_page(), _page()))

    pages = service.preflight(handle)["pages"]
    assert [page["requested"].get("call_tray_selectors") for page in pages] == [[3], [3]]
    assert all(page["requested"]["call_tray_status"] == "declared" for page in pages)
    assert "embedded" in pages[0]["requested"]["call_tray_evidence"]
    assert "BFM @0" in pages[0]["requested"]["call_tray_evidence"]
    assert all(page["medium_map"] is None and page["status"] == "unresolved" for page in pages)
    first = service.call_tray_definitions(handle, limit=1)
    assert first["items"][0]["selectors"] == [3]
    assert first["next_cursor"] == 1
    second = service.call_tray_definitions(handle, cursor=1, limit=1)
    assert second["items"][0]["selectors"] == [1]
    assert second["next_cursor"] is None


def test_explicit_and_carried_imm_yield_to_document_default_at_boundary(tmp_path):
    form = _form("FORM", _selector_map("FIRST", 3), _selector_map("SECOND", 1))
    first_doc = _document(sf.imm("SECOND"), _page(), _page(), _page(sf.imm("MISSING")), _page())
    service, handle = _open(tmp_path, form + first_doc + _document(_page()))

    rows = [page["requested"] for page in service.preflight(handle)["pages"]]
    assert [row.get("call_tray_selectors") for row in rows] == [[1], [1], [], [], [3]]
    assert "IMM @" in rows[0]["call_tray_evidence"]
    assert "carried" in rows[1]["call_tray_evidence"]
    assert rows[2]["call_tray_status"] == rows[3]["call_tray_status"] == "unresolved"
    assert "MISSING" in rows[3]["call_tray_evidence"]


def test_late_inline_form_stays_at_definition_level(tmp_path):
    form = _form("LATE", _selector_map("MAP", 3))
    service, handle = _open(tmp_path, _document(_page()) + form + _document(_page()))
    pages = service.preflight(handle)["pages"]
    assert [page["requested"].get("call_tray_status") for page in pages] == [
        "unresolved", "unresolved",
    ]
    definitions = service.call_tray_definitions(handle)["items"]
    assert definitions[0]["selectors"] == [3]


def test_multiple_unnamed_inline_forms_do_not_pick_a_default(tmp_path):
    first = _form("", _selector_map("FIRST", 3))
    second = _form("", _selector_map("SECOND", 1))
    service, handle = _open(tmp_path, first + second + _document(_page()))
    requested = service.preflight(handle)["pages"][0]["requested"]
    assert requested.get("call_tray_status") == "unresolved"
    assert requested["call_tray_selectors"] == []
    assert [row["selectors"] for row in service.call_tray_definitions(handle)["items"]] == [[3], [1]]


def test_external_form_evidence_uses_external_offsets(tmp_path):
    path = (tmp_path / "form.afp").resolve()
    path.write_bytes(_form("", _selector_map("EXT", 0)))
    service, handle = _open(tmp_path, _document(_page()), (path,))
    requested = service.preflight(handle)["pages"][0]["requested"]
    assert requested.get("call_tray_selectors") == [0]
    assert requested["call_tray_status"] == "unresolved"
    assert "external" in requested["call_tray_evidence"]
    assert "BFM @0" in requested["call_tray_evidence"]


def test_duplex_copy_groups_include_front_and_back_provenance(tmp_path):
    medium = _map(
        "DUPLEX",
        sf.mcc([(1, 2, 1), (1, 2, 2), (3, 3, 3), (3, 3, 4)]),
        sf.mmc(1, sf.DUPLEX_LONG_EDGE, 3),
        sf.mmc(2, sf.DUPLEX_LONG_EDGE, 3),
        sf.mmc(3, sf.DUPLEX_LONG_EDGE, 1),
        sf.mmc(4, sf.DUPLEX_LONG_EDGE, 1),
        sf.mmc(5, sf.DUPLEX_LONG_EDGE, 9),
    )
    service, handle = _open(tmp_path, _form("FORM", medium) + _document(_page()))
    requested = service.preflight(handle)["pages"][0]["requested"]
    assert requested.get("call_tray_selectors") == [3, 1]
    assert requested["call_tray_status"] == "declared"
    evidence = requested["call_tray_evidence"]
    assert "MCC @" in evidence and "copies 1-2 front" in evidence
    assert "copies 1-2 back" in evidence and "copy 3 front" in evidence and "copy 3 back" in evidence
    assert "MMC @" in evidence
    assert service.call_tray_definitions(handle)["items"][0]["selectors"] == [3, 1, 9]


def test_output_destination_alone_does_not_declare_call_tray(tmp_path):
    medium = _map(
        "OUTPUT", sf.mcc([(1, 1, 1)]), sf.mmc(1, sf.DUPLEX_SIMPLEX), sf.mmd(1, "OUT1"),
    )
    service, handle = _open(tmp_path, _form("FORM", medium) + _document(sf.imm("OUTPUT"), _page()))
    requested = service.preflight(handle)["pages"][0]["requested"]
    assert requested.get("call_tray_status") == "not_declared"
    assert requested["call_tray_selectors"] == []
    assert requested["media_destination"] == "OUT1"


@pytest.mark.parametrize("fmt", ["csv", "xlsx"])
def test_report_appends_call_tray_columns(tmp_path, fmt):
    form = _form("FORM", _selector_map("MAP", 255, "E0 02"))
    service, handle = _open(tmp_path, form + _document(_page()))
    target = tmp_path / f"report.{fmt}"
    service.export_report(handle, target, fmt)
    if fmt == "csv":
        rows = list(csv.reader(io.StringIO(target.read_text(encoding="utf-8-sig"))))
        start = next(i for i, row in enumerate(rows) if row[:2] == ["Page", "Document ID"])
        heading, result = rows[start:start + 2]
    else:
        workbook = load_workbook(target, read_only=True)
        heading, result, *_ = list(workbook["Pages"].values)
        workbook.close()
    assert list(heading[-3:]) == ["CALL TRAY status", "CALL TRAY selectors", "CALL TRAY evidence"]
    assert list(result[-3:-1]) == ["declared", "255"]
    assert "BMM @" in result[-1]

def test_conflicting_selectors_on_same_mmc_remain_raw_evidence(tmp_path):
    conflicting_mmc = sf.structured_field(sf.MMC, bytes.fromhex("01 FF E1 03 E1 01 F4 01"))
    medium = _map("MAP", sf.mcc([(1, 1, 1)]), conflicting_mmc)
    service, handle = _open(tmp_path, _form("FORM", medium) + _document(_page()))
    requested = service.preflight(handle)["pages"][0]["requested"]
    assert requested.get("call_tray_status") == "conflict"
    assert requested["call_tray_selectors"] == [3, 1]


def test_distinct_selectors_for_the_two_sides_of_one_sheet_conflict(tmp_path):
    medium = _map(
        "MAP", sf.mcc([(1, 1, 1), (1, 1, 2)]),
        sf.mmc(1, sf.DUPLEX_LONG_EDGE, 1), sf.mmc(2, sf.DUPLEX_LONG_EDGE, 3),
    )
    service, handle = _open(tmp_path, _form("FORM", medium) + _document(_page()))
    requested = service.preflight(handle)["pages"][0]["requested"]
    assert requested.get("call_tray_status") == "conflict"
    assert requested["call_tray_selectors"] == [1, 3]


def test_unknown_mmc_reference_keeps_unattached_declaration_out_of_page_plan(tmp_path):
    medium = _map("MAP", sf.mcc([(1, 1, 2)]), sf.mmc(1, sf.DUPLEX_SIMPLEX, 3))
    service, handle = _open(tmp_path, _form("FORM", medium) + _document(sf.imm("MAP"), _page()))
    requested = service.preflight(handle)["pages"][0]["requested"]
    assert requested.get("call_tray_status") == "unresolved"
    assert requested["call_tray_selectors"] == []
    assert service.call_tray_definitions(handle)["items"][0]["selectors"] == [3]


def test_explicit_invalid_imm_never_uses_default(tmp_path):
    form = _form("FORM", _selector_map("MAP", 3))
    service, handle = _open(tmp_path, form + _document(sf.imm(""), _page(), _page()))
    rows = [page["requested"] for page in service.preflight(handle)["pages"]]
    assert [row.get("call_tray_status") for row in rows] == ["unresolved", "unresolved"]
    assert [row["call_tray_selectors"] for row in rows] == [[], []]


def test_explicit_imm_is_ambiguous_across_eligible_inline_forms(tmp_path):
    first = _form("", _selector_map("MAP", 3))
    second = _form("", _selector_map("MAP", 1))
    service, handle = _open(tmp_path, first + second + _document(sf.imm("MAP"), _page()))
    requested = service.preflight(handle)["pages"][0]["requested"]
    assert requested.get("call_tray_status") == "conflict"
    assert requested["call_tray_selectors"] == []


def test_truncated_named_imm_triplet_does_not_activate_its_map(tmp_path):
    form = _form("FORM", _selector_map("MAP", 3))
    invalid = sf.structured_field(sf.IMM, sf.encode_name("MAP") + bytes.fromhex("06 56 00"))
    service, handle = _open(tmp_path, form + _document(invalid, _page()))
    requested = service.preflight(handle)["pages"][0]["requested"]
    assert requested["call_tray_status"] == "unresolved"
    assert requested["call_tray_selectors"] == []
    assert "IMM @" in requested["call_tray_evidence"]


def test_unclosed_resource_wrapper_cannot_make_form_default(tmp_path):
    resource_group = sf.structured_field(0xD3A8C6)
    resource = sf.structured_field(0xD3A8CE)
    form = _form("FORM", _selector_map("MAP", 3))
    service, handle = _open(tmp_path, resource_group + resource + form + _document(_page()))
    requested = service.preflight(handle)["pages"][0]["requested"]
    assert requested["call_tray_status"] == "unresolved"
    assert requested["call_tray_selectors"] == []
    assert service.call_tray_definitions(handle)["items"][0]["selectors"] == [3]


def test_native_call_tray_evidence_is_bounded_after_json_ascii_escaping(tmp_path):
    import json

    name = "\u00e9" * 8
    forms = _form(name, _selector_map(name, 1)) * 160
    service, handle = _open(tmp_path, forms + _document(sf.imm(name), _page() * 100))
    result = service.preflight(handle)
    for page in result["pages"]:
        evidence = page["requested"]["call_tray_evidence"]
        assert evidence.endswith("\u2026")
        assert len(json.dumps(evidence, ensure_ascii=True)) <= 4096
    assert len(json.dumps(result, ensure_ascii=True)) <= 1024 * 1024


def test_excel_marks_truncated_call_tray_evidence(tmp_path):
    groups = [(copy, copy, 1) for copy in range(1, 901)]
    medium = _map("MAP", sf.mcc(groups), sf.mmc(1, sf.DUPLEX_SIMPLEX, 1))
    service, handle = _open(tmp_path, _form("FORM", medium) + _document(_page()))
    target = tmp_path / "report.xlsx"
    service.export_report(handle, target, "xlsx")
    workbook = load_workbook(target, read_only=True)
    _, row = list(workbook["Pages"].values)
    workbook.close()

    assert len(row[-1]) <= 32767
    assert row[-1].endswith("\u2026")


def test_internal_medium_map_requires_its_immediately_following_imm(tmp_path):
    form = _form("FORM", _selector_map("DEFAULT", 1))
    local = _selector_map("LOCAL", 3)
    first = _document(local, _page(), sf.imm("LOCAL"), _page())
    second = _document(local, sf.imm("LOCAL"), _page(), _page())
    service, handle = _open(tmp_path, form + first + second)
    rows = [page["requested"] for page in service.preflight(handle)["pages"]]
    assert [row["call_tray_selectors"] for row in rows] == [[1], [], [3], [3]]
    assert rows[1]["call_tray_status"] == "unresolved"


def test_missing_duplex_back_selector_is_visible_as_absent(tmp_path):
    medium = _map(
        "MAP", sf.mcc([(1, 1, 1), (1, 1, 2)]),
        sf.mmc(1, sf.DUPLEX_LONG_EDGE, 3), sf.mmc(2, sf.DUPLEX_LONG_EDGE),
    )
    service, handle = _open(tmp_path, _form("FORM", medium) + _document(_page()))
    requested = service.preflight(handle)["pages"][0]["requested"]
    assert requested["call_tray_status"] == "declared"
    assert requested["call_tray_selectors"] == [3]
    assert "copy 1 back" in requested["call_tray_evidence"]
    assert "ID 2 no E1" in requested["call_tray_evidence"]


@pytest.mark.parametrize(("extension", "value", "status"), [
    ("", 255, "unresolved"),
    ("E0 02", 255, "declared"),
    ("E0 02", 0, "unresolved"),
    ("E0 03", 1, "unresolved"),
    ("E0 01 E0 02", 1, "conflict"),
])
def test_raw_selector_status_respects_mmc_format(tmp_path, extension, value, status):
    mmc = _selector_control(1, value, extension)
    medium = _map("MAP", sf.mcc([(1, 1, 1)]), mmc)
    service, handle = _open(tmp_path, _form("FORM", medium) + _document(_page()))
    requested = service.preflight(handle)["pages"][0]["requested"]
    assert requested["call_tray_status"] == status
    assert requested["call_tray_selectors"] == [value]
    assert "E0 format" in requested["call_tray_evidence"]
    assert service.call_tray_definitions(handle)["items"][0]["selectors"] == [value]


def test_media_type_control_keeps_raw_e1_and_flags_selection_as_uncertain(tmp_path):
    mmc = _selector_control(1, 3, "E8 00 E9 01")
    medium = _map("MAP", sf.mcc([(1, 1, 1)]), mmc, sf.mmt(1, "STOCK"))
    service, handle = _open(tmp_path, _form("FORM", medium) + _document(_page()))
    requested = service.preflight(handle)["pages"][0]["requested"]
    assert requested["call_tray_status"] == "unresolved"
    assert requested["call_tray_selectors"] == [3]
    assert "E8/E9 media type ID 1" in requested["call_tray_evidence"]


@pytest.mark.parametrize(("begin_payload", "end_payload", "boundary"), [
    (b"", b"", True),
    (b"\x40", b"", False),
    (b"", b"\x40", False),
    (sf.encode_name("FORM") + b"\x05\x02", b"", False),
    (b"", b"\x05" + sf.encode_name("") + b"\x04", False),
    (sf.encode_name("FORM"), sf.encode_name("OTHER"), False),
    (b"", sf.encode_name("") + sf.triplet(0x01), False),
])
def test_invalid_form_brackets_expose_only_raw_call_tray_definitions(
    tmp_path, begin_payload, end_payload, boundary,
):
    begin = sf.structured_field(sf.BFM, begin_payload)
    end = sf.structured_field(sf.EFM, end_payload)
    definition = _selector_map("MAP", 3)
    if boundary:
        data = begin + definition + sf.bdt() + end + _page() + sf.edt()
    else:
        data = begin + definition + end + _document(_page())
    service, handle = _open(tmp_path, data)

    requested = service.preflight(handle)["pages"][0]["requested"]
    assert requested["call_tray_status"] == "unresolved"
    assert requested["call_tray_selectors"] == []
    assert service.call_tray_definitions(handle)["items"][0]["selectors"] == [3]


def test_zero_payload_form_brackets_can_enclose_an_unnamed_form(tmp_path):
    form = sf.structured_field(sf.BFM) + _selector_map("MAP", 3) + sf.structured_field(sf.EFM)
    service, handle = _open(tmp_path, form + _document(_page()))
    requested = service.preflight(handle)["pages"][0]["requested"]
    assert requested["call_tray_status"] == "declared"
    assert requested["call_tray_selectors"] == [3]


def test_end_form_map_wildcard_matches_a_named_begin(tmp_path):
    end_name = bytes.fromhex("FFFF") + sf.encode_name("OTHER", length=6)
    form = sf.bfm("FORM") + _selector_map("MAP", 3) + sf.structured_field(sf.EFM, end_name)
    service, handle = _open(tmp_path, form + _document(_page()))
    requested = service.preflight(handle)["pages"][0]["requested"]
    assert requested["call_tray_status"] == "declared"
    assert requested["call_tray_selectors"] == [3]
