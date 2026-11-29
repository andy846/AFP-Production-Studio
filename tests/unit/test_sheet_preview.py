from hashlib import sha256

import pytest
from afpstudio.services.contracts import SourceSnapshot
from afpstudio.services.documents import DocumentService
from afpstudio.testing import synthetic as sf


def sheet_source(tmp_path, mode, *, exception=None):
    data = sf.bdt() + sf.bfm() + sf.bmm("STOCK") + sf.mdd(210, 297)
    groups = [(1, 1, 1)] if mode == 1 else [(1, 1, 1), (1, 1, 2)]
    if exception == "copies":
        groups[0] = (1, 2, 1)
    data += sf.mcc(groups)
    data += sf.mmc(1, mode, source_selector=3)
    if mode != 1:
        data += sf.mmc(2, mode, source_selector=3)
    if exception == "nup":
        data += sf.structured_field(0xD3A788, b"\x03\xff\xfc\x02")
    position = b"\0" * 6 if exception != "position" else b"\0\0\1" + b"\0" * 3
    if exception != "stray_pgp":
        data += sf.structured_field(0xD3ACAF, position)
    data += sf.emm("STOCK") + sf.efm()
    if exception == "stray_pgp":
        data += sf.structured_field(0xD3ACAF, position)
    data += sf.imm("STOCK")
    for n in range(3):
        if n == 1 and exception == "invoke":
            data += sf.imm("STOCK")
        data += sf.bpg() + sf.pgd(210, 297) + sf.epg()
    data += sf.edt()
    if exception == "truncated":
        data = data[:-1]
    path = tmp_path / "sheets.afp"
    path.write_bytes(data)
    service = DocumentService()
    return service, service.open_source(SourceSnapshot(path, sha256(data).hexdigest()))


@pytest.mark.parametrize(("mode", "first"), [(1, (2, None)), (2, (1, 2)), (3, (1, 2))])
def test_verified_one_up_source_pages(tmp_path, mode, first):
    service, handle = sheet_source(tmp_path, mode)
    result = service.sheet_preview(handle, 2)
    assert result["eligible"], result
    assert (result["front"], result["back"]) == first
    last = service.sheet_preview(handle, 3)
    assert (last["front"], last["back"]) == (3, None)
    assert last["sheet"] == (3 if mode == 1 else 2)


@pytest.mark.parametrize("exception", ["copies", "invoke", "nup", "position", "stray_pgp", "truncated"])
def test_sheet_preview_does_not_guess(tmp_path, exception):
    service, handle = sheet_source(tmp_path, 2, exception=exception)
    result = service.sheet_preview(handle, 1)
    assert not result["eligible"] and "front" not in result
