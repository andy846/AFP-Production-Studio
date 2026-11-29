"""Verify original inline glyphs and PTOCA placement in the strict exporter."""
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace
from xml.etree.ElementTree import fromstring

import pymupdf
import pytest
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
from PIL import Image

from afpstudio.document_model.model import DocumentStore
from afpstudio.engineering import pdf_export
from afpstudio.services.contracts import RenderRequest, SourceSnapshot
from afpstudio.services.documents import DocumentService
from afpstudio.services.production_pdf import render_pdf
from afpstudio.testing import synthetic as sf

FACE = "Fixture Regular"
CONTEXT = SimpleNamespace(check_cancelled=lambda: None, progress=lambda *_: None)


def inline_font():
    def glyph(polygon):
        pen = TTGlyphPen(None)
        if polygon:
            pen.moveTo(polygon[0])
            for point in polygon[1:]:
                pen.lineTo(point)
            pen.closePath()
        return pen.glyph()

    font = FontBuilder(1000, isTTF=True)
    font.setupGlyphOrder([".notdef", "square"])
    font.setupCharacterMap({0x4e2d: "square"})
    font.setupGlyf({".notdef": glyph([]), "square": glyph([(0, 0), (400, 0), (400, 500), (0, 500)])})
    font.setupHorizontalMetrics({".notdef": (500, 0), "square": (600, 0)})
    font.setupHorizontalHeader(ascent=800, descent=-200)
    font.setupNameTable({"familyName": "Fixture", "styleName": "Regular", "fullName": FACE,
                         "psName": "Fixture-Regular"})
    font.setupOS2()
    font.setupPost()
    buffer = BytesIO()
    font.save(buffer)
    return buffer.getvalue()


def triplet(tag, payload):
    return bytes([len(payload) + 2, tag]) + payload


def source(path, pages, *, duplicate=False, text_width=1440, include_font=True):
    token = sf.encode_name("FONT0001")
    classification = triplet(0x10, bytes.fromhex("00410000a80006072b12000401013300000000000000"))
    def fqn(kind):
        return triplet(0x02, bytes([kind, 0]) + FACE.encode("utf-16-be"))
    resource = (sf.structured_field(0xd3a892, token + classification + fqn(1))
                + sf.structured_field(0xd3ee92, inline_font()) + sf.structured_field(0xd3a992, token))
    descriptor = triplet(0x8b, bytes.fromhex("002000a000c80000000300010000"))
    group = descriptor + fqn(0xde) + triplet(0x02, b"\xbe\0\1")
    mapping = sf.structured_field(0xd3abc3, (len(group) + 2).to_bytes(2, "big") + group)
    text_size = bytes.fromhex("000038403840") + text_width.to_bytes(2, "big") + bytes.fromhex("08700000")
    text_descriptor = sf.structured_field(0xD3A69B, text_size)
    begin_text = sf.structured_field(0xD3A89B, sf.encode_name("PTX"))
    end_text = sf.structured_field(0xD3A99B, sf.encode_name("PTX"))

    def encoded(text, rotated):
        start = b"\x2b\xd3"
        if rotated:
            start += bytes.fromhex("06f72d005a00")
        start += bytes.fromhex("04c700c8 04d30320 03f101")
        data = text.encode("utf-16-be")
        return start + bytes([len(data) + 2, 0xda]) + data
    path.write_bytes(
        sf.bdt() + (resource * (2 if duplicate else 1) if include_font else b"")
        + b"".join(sf.bpg() + sf.pgd(25.4, 38.1, units_per_base=14400) + mapping
                   + text_descriptor + begin_text + sf.structured_field(0xd3ee9b, encoded(text, rotated))
                   + end_text + sf.epg()
                   for text, rotated in pages)
        + sf.edt()
    )


def test_pdf_renders_original_outline_advance_scale_and_rotation(tmp_path, monkeypatch):
    path = tmp_path / "original.afp"
    source(path, [("中中", False), ("中中", True)])
    output = tmp_path / "out.pdf"
    svgs = []
    rasterize = pdf_export.resvg_py.svg_to_bytes

    def capture(**kwargs):
        svgs.append(fromstring(kwargs["svg_string"]))
        return rasterize(**kwargs)

    monkeypatch.setattr(pdf_export.resvg_py, "svg_to_bytes", capture)
    assert render_pdf(DocumentStore().open(path), output, None, 2_000_000_000, CONTEXT)["page_count"] == 2
    for svg, origin in zip(svgs, ("translate(200 800)", "translate(640 200) rotate(90)"), strict=True):
        ns = {"s": "http://www.w3.org/2000/svg"}
        assert not svg.findall(".//s:text", ns)
        run, = [g for g in svg.findall(".//s:g", ns) if g.findall("s:use", ns)]
        assert run.get("transform") == origin
        glyphs = run.findall("s:use", ns)
        assert [g.get("transform") for g in glyphs] == ["translate(0 0) scale(0.2 -0.16)",
                                                        "translate(120 0) scale(0.2 -0.16)"]
        assert glyphs[0].get("href") == glyphs[1].get("href")
    with pymupdf.open(output) as pdf:
        for page, ink, gap in ((pdf[0], (50, 160), (62, 160)), (pdf[1], (140, 50), (140, 62))):
            raster = pymupdf.Pixmap(pdf, page.get_images()[0][0])
            assert (raster.width, raster.height) == (300, 450)
            assert raster.pixel(*ink) == (0, 0, 0)
            assert raster.pixel(*gap) == (255, 255, 255)


@pytest.mark.parametrize(
    ("text", "duplicate", "text_width"),
    [("中文", False, 1440), ("中", True, 1440), ("中", False, 1200)],
    ids=["missing-glyph", "duplicate-name", "different-text-geometry"],
)
def test_unverified_inline_font_blocks_atomic_output(tmp_path, text, duplicate, text_width):
    path = tmp_path / "original.afp"
    target = tmp_path / "out.pdf"
    source(path, [(text, True)], duplicate=duplicate, text_width=text_width)
    with pytest.raises(pdf_export.PdfExportError) as result:
        render_pdf(DocumentStore().open(path), target, None, 2_000_000_000, CONTEXT)
    assert result.value.details["font_page_ranges"] == "1"
    assert not target.exists()
    assert not list(tmp_path.glob("*.part"))


def test_pdf_only_does_not_substitute_a_missing_truetype_for_ascii(tmp_path):
    path = tmp_path / "external.afp"
    source(path, [("ABC", False)], include_font=False)
    target = tmp_path / "out.pdf"
    with pytest.raises(pdf_export.PdfExportError) as result:
        render_pdf(DocumentStore().open(path), target, None, 2_000_000_000, CONTEXT)
    assert result.value.details["issues"][0]["code"] == "TRUETYPE_FONT_NOT_VERIFIED"
    assert result.value.details["font_page_ranges"] == "1"
    assert not target.exists()


def test_native_preview_shares_outline_positions_and_retains_search(tmp_path, monkeypatch):
    from afpstudio.engineering.inline_fonts import InlineFonts

    path = tmp_path / "original.afp"
    source(path, [("中中", False), ("中中", True)])
    service = DocumentService()
    handle = service.open_source(SourceSnapshot(path, sha256(path.read_bytes()).hexdigest()))
    document = service._state(handle).document
    # An older SVG in the shared cache must not bypass the outline renderer.
    old_svg = document.page_svg(0, service.store.cache)
    font_loads = []
    load = InlineFonts.__init__

    def counted_load(self, *args, **kwargs):
        font_loads.append(1)
        load(self, *args, **kwargs)

    monkeypatch.setattr(InlineFonts, "__init__", counted_load)
    for page, ink, gap in ((0, (50, 160), (62, 160)), (1, (140, 50), (140, 62))):
        artifact = service.render_page(handle, page, RenderRequest(300))
        assert not artifact.issues
        with Image.open(BytesIO(artifact.png)) as image:
            rgb = image.convert("RGB")
            assert rgb.size == (300, 450)
            assert rgb.getpixel(ink) == (0, 0, 0)
            assert rgb.getpixel(gap) == (255, 255, 255)
    smaller = service.render_page(handle, 0, RenderRequest(96))
    assert (smaller.width, smaller.height) == (96, 144)
    assert font_loads == [1]
    assert document.page_svg(0, service.store.cache) == old_svg
    assert {item["page"] for item in service.search(handle, "中")["items"]} == {1, 2}
    service.close(handle)
    assert service.store.cache.stats()["entries"] == 0


def test_native_preview_displays_fallback_and_marks_missing_font(tmp_path):
    path = tmp_path / "external.afp"
    source(path, [("ABC", False)], include_font=False)
    service = DocumentService()
    handle = service.open_source(SourceSnapshot(path, sha256(path.read_bytes()).hexdigest()))
    artifact = service.render_page(handle, 0, RenderRequest(96))
    assert artifact.preview_status == "approximate"
    issue, = [item for item in artifact.issues if item["code"] == "TRUETYPE_PREVIEW_APPROXIMATION"]
    assert issue["impact"] == "approximation"
    assert "substitute" in issue["message"].lower()
    with Image.open(BytesIO(artifact.png)) as image:
        assert image.convert("L").getextrema()[0] < 255
    service.close(handle)
