from hashlib import sha256

import pytest
from afpstudio.services.contracts import OpenOptions, SourceSnapshot
from afpstudio.services.documents import DocumentService
from afpstudio.testing import synthetic as sf


def open_source(tmp_path, raw, fmt="standard"):
    source = tmp_path / "report.afp"
    source.write_bytes(raw)
    service = DocumentService()
    return service, service.open_source(SourceSnapshot(source, sha256(raw).hexdigest()), OpenOptions(input_format=fmt))


def page():
    return sf.bpg() + sf.pgd(210, 297) + sf.epg()


def rdw(raw):
    wrapped = bytearray()
    while raw:
        length = int.from_bytes(raw[1:3], "big") + 1
        wrapped += (length + 4).to_bytes(2, "big") + b"\0\0" + raw[:length]
        raw = raw[length:]
    return bytes(wrapped)


@pytest.mark.parametrize(("mode", "expected"), [(1, 3), (2, 2)])
def test_rdw_sheet_count_uses_verified_simplex_and_duplex(tmp_path, mode, expected):
    groups = [(1, 1, 1)] if mode == 1 else [(1, 1, 1), (1, 1, 2)]
    definition = (sf.bfm() + sf.bmm("PAPER") + sf.mdd(210, 297)
                  + sf.structured_field(0xD3ACAF, b"\0" * 6) + sf.mcc(groups) + select_media(1, mode)
                  + (select_media(2, mode) if mode == 2 else b"") + sf.mmt(1, "WHITE")
                  + sf.emm("PAPER") + sf.efm())
    raw = sf.bdt() + definition + sf.imm("PAPER") + page() * 3 + sf.edt()
    service, handle = open_source(tmp_path, rdw(raw), "rdw")
    summary = service.batch_summary(handle)
    assert (summary["pages"], summary["sheets"]) == (3, expected)
    assert [(row["media_type"], row["sheets"]) for row in summary["media"]] == [("WHITE", expected)]


@pytest.mark.parametrize(("low", "expected"), [(2, "BLUE"), (3, None)])
def test_explicit_media_type_selector_must_resolve(tmp_path, low, expected):
    modifier = sf.structured_field(0xD3A788, bytes((1, 0xFF, 0xE8, 0, 0xE9, low)))
    definition = (sf.bfm() + sf.bmm("MAP") + sf.mcc([(1, 1, 1)]) + modifier
                  + sf.mmt(1, "WHITE") + sf.mmt(2, "BLUE") + sf.emm("MAP") + sf.efm())
    raw = definition + sf.bdt() + sf.imm("MAP") + page() + sf.edt()
    service, handle = open_source(tmp_path, raw)
    assert service.batch_summary(handle)["media"][0]["media_type"] == expected


def select_media(identifier, duplex):
    return sf.structured_field(0xD3A788, bytes((identifier, 0xFF, 0xF4, duplex, 0xE8, 0, 0xE9, 1)))


def first_map(name, media):
    return sf.MediumMapSpec(name, media_type=media).build().replace(sf.mmc(1, 1), select_media(1, 1))


def test_single_unselected_media_mapping_stays_undetermined(tmp_path):
    definition = sf.MediumMapSpec("MAP", media_type="WHITE", source_selector=3).build()
    service, handle = open_source(tmp_path, sf.bfm() + definition + sf.efm() + sf.bdt()
                                  + sf.imm("MAP") + page() + sf.edt())
    summary = service.batch_summary(handle)
    assert summary["media"][0]["media_type"] is None


def test_closed_pages_are_reported_when_group_name_disagrees(tmp_path):
    raw = sf.bdt() + sf.bng("FIRST") + page() + sf.eng("OTHER") + sf.edt()
    service, handle = open_source(tmp_path, raw)
    summary = service.batch_summary(handle)
    assert (summary["pages"], summary["groups"], summary["status"]) == (1, None, "Partial")
    assert summary["media"][0]["pages"] == 1


def test_groups_by_scope_and_media_types_by_page(tmp_path):
    content = (sf.bfm() + first_map("MAPA", "WHITE") + first_map("MAPB", "BLUE")
               + first_map("MAPC", "WHITE") + sf.efm() + sf.bdt() + sf.imm("MAPA")
               + sf.bng("SAME") + page() + sf.bng("INNER") + page() + sf.eng("INNER") + sf.eng("SAME")
               + sf.imm("MAPB") + sf.bng("SAME") + page() + sf.eng("SAME")
               + sf.imm("MAPC") + page() + sf.imm("MISSING") + page() + sf.edt())
    service, handle = open_source(tmp_path, content)
    batch = service.batch_summary(handle)
    assert (batch["pages"], batch["groups"], batch["nested"], batch["ungrouped"]) == (5, 2, 1, 2)
    assert batch["sheets"] is None
    assert {row["media_type"]: row["pages"] for row in batch["media"]} == {"WHITE": 3, "BLUE": 1, None: 1}
    assert all(row["sheets"] is None for row in batch["media"])


@pytest.mark.parametrize("truncate", [False, True])
def test_verified_zero_and_unknown_are_distinct(tmp_path, truncate):
    raw = sf.bdt() + page() + sf.edt()
    service, handle = open_source(tmp_path, raw[:-1] if truncate else raw)
    summary = service.batch_summary(handle)
    assert summary["groups"] == (None if truncate else 0)
    assert summary["pages"] == (None if truncate else 1)
