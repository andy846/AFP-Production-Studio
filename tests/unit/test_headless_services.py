"""Native-client contracts over the existing AFP engine, with real synthetic data."""
import hashlib
import io
import os
import subprocess
import sys
from dataclasses import replace

import pytest
from afpstudio.document_model.model import SourceChangedError
from afpstudio.services.contracts import OpenOptions, RenderRequest, ServiceContext, SourceSnapshot
from afpstudio.services.documents import DocumentService
from afpstudio.testing import synthetic as sf
from afpstudio.viewer.index import build_index
from afpstudio.viewer.jobs import JobCancelled
from PIL import Image


def snapshot(path, data=None):
    if data is not None:
        path.write_bytes(data)
    return SourceSnapshot(path=path.resolve(), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def test_import_is_headless_and_does_not_create_application_data(tmp_path):
    data = tmp_path / "never-created"
    result = subprocess.run([sys.executable, "-c", '''
import sys
from afpstudio.services.documents import DocumentService
blocked = [m for m in sys.modules if m.split('.')[0] in {'flask', 'webview', 'PyQt6', 'fitz', 'pymupdf'} or m == 'afpstudio.app']
assert not blocked, blocked
'''], env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path), "AFP_STUDIO_DATA_DIR": str(data)}, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert not data.exists()


@pytest.mark.parametrize("fmt", ["standard", "rdw"])
def test_open_reuses_one_native_index_and_preserves_physical_offsets(tmp_path, monkeypatch, fmt):
    import afpstudio.document_model.model as model
    raw = sf.simplex_document(3)
    if fmt == "rdw":
        fields = []
        position = 0
        while position < len(raw):
            length = int.from_bytes(raw[position + 1:position + 3], "big") + 1
            field = raw[position:position + length]
            fields.append((len(field) + 4).to_bytes(2, "big") + b"\0\0" + field)
            position += length
        raw = b"".join(fields)
    source = snapshot(tmp_path / "job.afp", raw)
    original = model.build_index
    calls = []

    def count(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(model, "build_index", count)
    service = DocumentService()
    handle = service.open_source(source, OpenOptions(input_format=fmt))
    assert handle.source_sha256 == source.sha256
    assert handle.page_count == handle.indexed_page_count == 3
    assert not handle.diagnostic_only
    fields = service.inspect_fields(handle, cursor=0, limit=2)
    assert len(fields["items"]) == 2 and fields["total"] > 2
    assert fields["next_cursor"] == 2
    assert fields["items"][0]["offset"] == (4 if fmt == "rdw" else 0)
    service.preflight(handle)
    service.statistics(handle)
    assert len(calls) == 1
    assert service.close(handle)
    with pytest.raises(ValueError, match="closed|unknown|current"):
        service.inspect_fields(handle)


def test_hash_mismatch_does_not_retain_a_document(tmp_path):
    source = snapshot(tmp_path / "job.afp", sf.simplex_document(2))
    service = DocumentService()
    with pytest.raises(SourceChangedError):
        service.open_source(replace(source, sha256="0" * 64))
    assert service.list_documents() == []
    assert service.store.list() == []


def test_stale_and_forged_handles_are_rejected(tmp_path):
    source = snapshot(tmp_path / "job.afp", sf.simplex_document(2))
    service = DocumentService()
    handle = service.open_source(source)
    with pytest.raises(ValueError, match="current|identity|handle"):
        service.inspect_fields(replace(handle, source_sha256="0" * 64))
    source.path.write_bytes(sf.simplex_document(3))
    with pytest.raises(SourceChangedError):
        service.inspect_fields(handle)


def test_open_cancellation_leaves_no_registered_session(tmp_path):
    source = snapshot(tmp_path / "job.afp", sf.simplex_document(2))
    service = DocumentService()

    def cancel():
        raise JobCancelled()

    with pytest.raises(JobCancelled):
        service.open_source(source, context=ServiceContext(check_cancelled=cancel))
    assert service.list_documents() == []


def test_index_cancels_within_bounded_field_checkpoints(tmp_path):
    path = tmp_path / "many.afp"
    path.write_bytes(sf.bdt() + (sf.bpg() + sf.pgd(210, 297) + sf.epg()) * 2000 + sf.edt())
    checks = []

    def cancel():
        checks.append(True)
        if len(checks) == 3:
            raise JobCancelled()

    with pytest.raises(JobCancelled):
        build_index(path, check_cancelled=cancel)
    assert len(checks) == 3
    path.unlink()  # The cancelled mmap and file handle must already be closed.


def test_unbracketed_text_is_diagnostic_without_eager_svg(tmp_path, monkeypatch):
    import afpstudio.document_model.model as model
    from afpstudio.viewer.renderer import PageRenderer
    source = snapshot(tmp_path / "implicit.afp", sf.bdt() + sf.ptx_text([("Implicit text", 240)]) + sf.edt())
    original = model.build_index
    calls = []

    def count(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    def eager_is_forbidden(*args, **kwargs):
        raise AssertionError("Native diagnostic mode must not render implicit pages")

    monkeypatch.setattr(model, "build_index", count)
    monkeypatch.setattr(PageRenderer, "_extra_pages", eager_is_forbidden)
    service = DocumentService()
    handle = service.open_source(source)
    assert handle.diagnostic_only and handle.page_count is None
    assert service.inspect_fields(handle)["total"] == 3
    assert service.preflight(handle)["status"] == "not_checked"
    with pytest.raises(ValueError, match="explicit|diagnostic|implicit"):
        service.render_page(handle, 0)
    assert len(calls) == 1


def test_missing_quantities_are_not_zero_or_authorization(tmp_path):
    source = snapshot(tmp_path / "job.afp", sf.simplex_document(3))
    service = DocumentService()
    handle = service.open_source(source)
    stats = service.statistics(handle)
    assert stats["total_pages"]["value"] == 3
    assert stats["mailpieces"]["value"] is None
    assert stats["dispatched"]["value"] is None
    assert "production_authorized" not in stats
    assert service.preflight(handle)["status"] in ("pass", "warning", "unresolved", "fail")


@pytest.mark.parametrize("limit,cursor", [(0, 0), (501, 0), (True, 0), (10, -1), (10, True)])
def test_inspection_is_strictly_bounded(tmp_path, limit, cursor):
    source = snapshot(tmp_path / "job.afp", sf.simplex_document(1))
    service = DocumentService()
    handle = service.open_source(source)
    with pytest.raises(ValueError):
        service.inspect_fields(handle, limit=limit, cursor=cursor)


def test_render_uses_real_resvg_and_retains_preview_status(tmp_path):
    source = snapshot(tmp_path / "job.afp", sf.bdt() + sf.bpg() + sf.pgd(25.4, 25.4) + sf.epg() + sf.edt())
    service = DocumentService()
    handle = service.open_source(source)
    rendered = service.render_page(handle, 0, RenderRequest(dpi=150))
    assert rendered.fidelity == "preview_not_production_validated"
    assert rendered.preview_status != "passed"
    with Image.open(io.BytesIO(rendered.png)) as image:
        assert image.size == (150, 150)
    assert rendered.page_index0 == 0


def test_profile_recheck_reuses_index_and_has_current_snapshot(tmp_path, monkeypatch, permissive_profile):
    import afpstudio.document_model.model as model
    source = snapshot(tmp_path / "job.afp", sf.simplex_document(3))
    service = DocumentService()
    handle = service.open_source(source)

    def forbidden(*args, **kwargs):
        raise AssertionError("Profile changes must reuse the existing index")

    before = service.preflight(handle)["snapshot"]
    monkeypatch.setattr(model, "build_index", forbidden)
    result = service.set_profile(handle, permissive_profile)
    assert result["profile_name"] == permissive_profile.name
    assert result["snapshot"] != before
    assert service.inspect_fields(handle)["total"] > 0


@pytest.mark.parametrize("fmt", ["csv", "xlsx"])
def test_report_is_atomic_and_source_protected(tmp_path, fmt):
    source = snapshot(tmp_path / "source.afp", sf.simplex_document(2))
    service = DocumentService()
    handle = service.open_source(source)
    output = tmp_path / ("report." + fmt)
    result = service.export_report(handle, output, fmt)
    assert result["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert not list(tmp_path.glob("*.part"))
    with pytest.raises(ValueError, match="exists|replacement"):
        service.export_report(handle, output, fmt)
    protected = tmp_path / ("protected." + fmt)
    os.link(source.path, protected)
    with pytest.raises(ValueError):
        service.export_report(handle, protected, fmt, overwrite=True)
    assert source.path.read_bytes() == sf.simplex_document(2)


def test_export_cancel_preserves_old_output(tmp_path):
    source = snapshot(tmp_path / "job.afp", sf.simplex_document(2))
    service = DocumentService()
    handle = service.open_source(source)
    output = tmp_path / "report.csv"
    output.write_bytes(b"KEEP")

    def cancel():
        raise JobCancelled()

    with pytest.raises(JobCancelled):
        service.export_report(handle, output, "csv", overwrite=True, context=ServiceContext(check_cancelled=cancel))
    assert output.read_bytes() == b"KEEP"
    assert not list(tmp_path.glob("*.part"))


def test_preview_search_uses_the_existing_text_replay(tmp_path):
    source = snapshot(tmp_path / "text.afp", sf.demo_job())
    service = DocumentService()
    handle = service.open_source(source)
    result = service.search(handle, "AFP Production Studio", codepage="cp500")
    assert result["items"]
    assert result["coverage"] == "preview_text_runs_not_production_verified"
    assert result["scanned_pages"] == handle.indexed_page_count
    with pytest.raises(ValueError):
        service.search(handle, "", codepage="cp500")
    with pytest.raises(ValueError):
        service.search(handle, "text", codepage="invalid")


def test_active_svg_is_rejected_before_native_rasterization(tmp_path, monkeypatch):
    import resvg_py
    from afpstudio.viewer.renderer import PageRenderer
    source = snapshot(tmp_path / "job.afp", sf.simplex_document(1))
    service = DocumentService()
    handle = service.open_source(source)
    def unsafe_svg(self, page, *, resources=None):
        return '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'

    monkeypatch.setattr(PageRenderer, "render", unsafe_svg)

    def forbidden(**kwargs):
        raise AssertionError("Unsafe SVG reached native rendering")

    monkeypatch.setattr(resvg_py, "svg_to_bytes", forbidden)
    with pytest.raises(ValueError, match="Active SVG"):
        service.render_page(handle, 0)


@pytest.mark.parametrize("dpi", [True, 0, 71, 301, 150.5])
def test_native_render_resolution_is_bounded(dpi):
    with pytest.raises(ValueError):
        RenderRequest(dpi=dpi)


def test_profile_snapshot_covers_unused_settings(tmp_path, permissive_profile):
    import copy
    source = snapshot(tmp_path / "settings.afp", sf.simplex_document(2))
    service = DocumentService()
    handle = service.open_source(source, OpenOptions(profile=permissive_profile))
    before = service.preflight(handle)
    changed = copy.deepcopy(permissive_profile)
    changed.media_maps["UNUSED"] = copy.deepcopy(changed.media_maps["MAP01"])
    after = service.set_profile(handle, changed)
    assert after["pages"] == before["pages"]
    assert after["settings_fingerprint"] != before["settings_fingerprint"]
    assert after["snapshot"] != before["snapshot"]


@pytest.mark.parametrize("kind", ["diagnostic", "original"])
def test_late_open_protects_every_session_source(tmp_path, monkeypatch, kind):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import afpstudio.services.documents as module

    service = DocumentService()
    handle = service.open_source(snapshot(tmp_path / "first.afp", sf.simplex_document(1)))
    target = tmp_path / "protected.csv"
    original = (sf.bdt() + sf.ptx_text([("Implicit", 240)]) + sf.edt()
                if kind == "diagnostic" else sf.simplex_document(2))
    target.write_bytes(original)
    ready, release = Event(), Event()
    export = module.export_csv

    def paused(*args, **kwargs):
        data = export(*args, **kwargs)
        ready.set()
        assert release.wait(5)
        return data

    monkeypatch.setattr(module, "export_csv", paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(service.export_report, handle, target, "csv", overwrite=True)
        try:
            assert ready.wait(5)
            if kind == "diagnostic":
                other = snapshot(target)
            else:
                other = replace(snapshot(tmp_path / "snapshot.afp", original), original_path=target)
            service.open_source(other)
        finally:
            release.set()
        with pytest.raises(ValueError):
            result.result(timeout=5)
    assert target.read_bytes() == original
    assert not list(tmp_path.glob("*.part"))


@pytest.mark.parametrize("cause", ["cancel", "source_changed"])
def test_publication_wait_rechecks_cancel_and_source(tmp_path, monkeypatch, cause):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    service = DocumentService()
    source = snapshot(tmp_path / "source.afp", sf.simplex_document(1))
    handle = service.open_source(source)
    output = tmp_path / "report.csv"
    output.write_bytes(b"KEEP")
    reached, cancelled = Event(), Event()
    publish = service.store.publish_output

    def waiting(*args, **kwargs):
        reached.set()
        return publish(*args, **kwargs)

    def check():
        if cancelled.is_set():
            raise JobCancelled()

    monkeypatch.setattr(service.store, "publish_output", waiting)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with service.store._lock:
            future = pool.submit(service.export_report, handle, output, "csv", overwrite=True,
                                 context=ServiceContext(check_cancelled=check))
            assert reached.wait(5)
            if cause == "cancel":
                cancelled.set()
            else:
                source.path.write_bytes(sf.simplex_document(2))
        with pytest.raises(JobCancelled if cause == "cancel" else SourceChangedError):
            future.result(timeout=5)
    assert output.read_bytes() == b"KEEP"
    assert not list(tmp_path.glob("*.part"))


def test_job_context_marks_report_publication_committed(tmp_path):
    from threading import Event

    from afpstudio.viewer.jobs import Job, JobContext
    service = DocumentService()
    handle = service.open_source(snapshot(tmp_path / "source.afp", sf.simplex_document(1)))
    cancel = Event()
    job = Job("id", "report", "Report")
    context = JobContext(job, cancel)
    output = tmp_path / "report.csv"
    service.export_report(handle, output, "csv", context=context)
    assert job.committed, "Published output must not subsequently become a cancelled job"
    cancel.set()
    context.check_cancelled()
    assert output.exists()


def test_preflight_bounds_nested_findings(tmp_path):
    import json

    from afpstudio.preflight.engine import Finding
    service = DocumentService()
    handle = service.open_source(snapshot(tmp_path / "source.afp", sf.simplex_document(1)))
    document = service.store.get(handle.document_id)
    findings = [Finding("MANY", "warning", "x" * 512, page=1) for _ in range(5000)]
    document.preflight.pages[0].findings = findings
    document.preflight.findings.extend(findings)
    response = service.preflight(handle, limit=1)
    assert len(json.dumps(response).encode()) < 16384
    assert response["pages"][0]["finding_count"] == 5000
    assert "findings" not in response["pages"][0]
    assert len(response["findings"]) == 1
    assert response["finding_total"] >= 5000


@pytest.mark.parametrize("dpi", [96, 150, 192])
def test_a4_preview_uses_exact_viewport_without_resvg_aspect_rounding(tmp_path, dpi):
    source = snapshot(tmp_path / "a4.afp", sf.simplex_document(1))
    service = DocumentService()
    handle = service.open_source(source)
    from afpstudio.engineering.pdf_export import _geometry
    expected = _geometry(service._state(handle).document, 0, dpi)[:2]
    result = service.render_page(handle, 0, RenderRequest(dpi))
    with Image.open(io.BytesIO(result.png)) as image:
        assert image.size == expected
    service.close(handle)

@pytest.mark.parametrize("begin, end", [(0xD3A8DF, 0xD3A9DF), (0xD3A85F, 0xD3A95F)], ids=["overlay", "page-segment"])
def test_embedded_resource_text_does_not_hide_explicit_preview_or_media(tmp_path, monkeypatch, begin, end):
    from afpstudio.viewer import renderer

    resource = (sf.structured_field(0xD3A8C6) + sf.structured_field(begin, sf.encode_name("RESOURCE"))
                + sf.ptx_text([("Synthetic resource", 240)]) + sf.structured_field(end)
                + sf.structured_field(0xD3A9C6))
    source = snapshot(tmp_path / "resource.afp", resource + sf.simplex_document(2))
    extracted = []
    real_extract = renderer.extract_pages

    def count_replay(fields, *args, **kwargs):
        extracted.append(sum(field.sf_id == 0xD3A8AF for field in fields))
        return real_extract(fields, *args, **kwargs)

    monkeypatch.setattr(renderer, "extract_pages", count_replay)
    service = DocumentService()
    handle = service.open_source(source)
    try:
        assert not handle.diagnostic_only
        assert handle.page_count == handle.indexed_page_count == 2
        assert extracted == [], "Opening an indexed AFP must not render resource or page SVGs"
        assert len(service.preflight(handle)["pages"]) == 2
        png = service.render_page(handle, 1)
        assert png.png.startswith(b"\x89PNG")
        assert extracted == [1]
    finally:
        service.close(handle)


def test_loose_text_after_overlay_still_requires_diagnostics(tmp_path):
    resource = (sf.structured_field(0xD3A8DF, sf.encode_name("OVERLAY"))
                + sf.ptx_text([("Overlay text", 240)]) + sf.structured_field(0xD3A9DF))
    source = snapshot(tmp_path / "mixed.afp", resource + sf.simplex_document(2)
                      + sf.ptx_text([("Genuine loose text", 240)]))
    service = DocumentService()
    handle = service.open_source(source)
    try:
        assert handle.diagnostic_only
        assert handle.indexed_page_count == 2
    finally:
        service.close(handle)
