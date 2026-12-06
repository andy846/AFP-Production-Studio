from readafp.parser import StructuredField
from readafp.ptoca import ImageRef, Page, Rule, _include_overlay, extract_pages
from readafp.render import page_to_svg


def _name(value):
    return value.ljust(8).encode('cp500')


def _page(*contents):
    return [_field(0xD3A8A8), _field(0xD3A8AF), *contents,
            _field(0xD3A9AF), _field(0xD3A9A8)]


def _field(code, data=b''):
    return StructuredField(0, code, 0, 0, data)


def _text():
    return _field(0xD3EE9B, bytes.fromhex('2bd3 04c70870 04d30728 03f101 04dac1c2'))


def test_ipo_bitmap_preserves_the_paint_order_of_page_rules():
    page = Page()
    overlay = Page(images=[ImageRef(0, 0, 500, 500, 'image/png', b'overlay')])
    page.rules.append(Rule(0, 100, 500, 10, 'I', src=100))
    _include_overlay(page, {'COPY': overlay}, {}, _name('COPY') + bytes(6), {}, {})
    page.rules.append(Rule(0, 200, 500, 10, 'I', src=200))
    svg = page_to_svg(page)
    assert svg.index('data-src="100"') < svg.index('<image ') < svg.index('data-src="200"')


def test_mcf2_coded_font_uses_declared_dimensions_even_when_glyphs_are_unavailable():
    triplets = bytes.fromhex('04240501 0c028e00') + _name('XZTEST')
    triplets += bytes.fromhex('091f0000017c000000 045d017c')
    mcf = _field(0xD3AB8A, (len(triplets) + 2).to_bytes(2, 'big') + triplets)
    page, = extract_pages(_page(mcf, _text()))
    run, = page.texts
    assert run.font_size == 380
    assert run.x == 2160
    assert run.y == 1832
    assert not run.fit
    assert any('XZTEST' in note.msg for note in run.notes)


def test_mcf2_applies_utf16_and_horizontal_scale_to_the_positioned_run():
    triplets = bytes.fromhex('04240501 0c028e00') + _name('XZTEST')
    triplets += bytes.fromhex('091f0000017c000000 045d00be 065082007200')
    mcf = _field(0xD3AB8A, (len(triplets) + 2).to_bytes(2, 'big') + triplets)
    ptx = _field(0xD3EE9B, bytes.fromhex('2bd3 04c70870 04d30728 03f101 06da4e2d6587'))
    page, = extract_pages(_page(mcf, ptx))
    run, = page.texts
    assert run.text == '\u4e2d\u6587'
    assert run.horizontal_ratio == 0.5
    assert 'translate(2160 1832) scale(0.5 1) translate(-2160 -1832)' in page_to_svg(page)
    assert not page.render_issues


def test_wrapped_overlay_resolves_external_and_unambiguous_inner_names():
    overlay = [_field(0xD3A8CE, _name('O1PUBLIC')), _field(0xD3A8DF, _name('INNER')),
               _text(), _field(0xD3A9DF), _field(0xD3A9CE)]
    page, = extract_pages(overlay + _page(*[
        _field(0xD3AFD8, _name(name) + bytes(6)) for name in ('O1PUBLIC', 'INNER')
    ]))
    assert len(page.texts) == 2
    assert not page.render_issues


def test_duplicate_inner_name_cannot_substitute_the_wrong_overlay():
    resources = []
    for name in ('O1FIRST', 'O1SECOND'):
        resources.extend([_field(0xD3A8CE, _name(name)), _field(0xD3A8DF, _name('INNER')),
                          _text(), _field(0xD3A9DF), _field(0xD3A9CE)])
    page, = extract_pages(resources + _page(_field(0xD3AFD8, _name('INNER') + bytes(6))))
    assert not page.texts
    assert [issue['code'] for issue in page.render_issues] == ['MISSING_OVERLAY']


def test_overlay_can_include_a_segment_defined_after_the_overlay():
    overlay = [_field(0xD3A8DF, _name('FORM')),
               _field(0xD3AF5F, _name('SEGMENT') + bytes.fromhex('00000a 000000')),
               _text(), _field(0xD3A9DF)]
    segment = [_field(0xD3A85F, _name('SEGMENT')), _text(), _field(0xD3A95F)]
    page, = extract_pages(overlay + segment + _page(_field(0xD3AFD8, _name('FORM') + bytes(6))))
    assert [run.x for run in page.texts] == [2170, 2160]
    assert not page.render_issues


def test_only_canonical_legacy_ctc_constant_is_ignored():
    constant = bytes.fromhex('00000000000000002d00')

    def issues(value):
        page, = extract_pages(_page(_field(0xD3A8C9), _field(0xD3A79B, value),
                                    _field(0xD3A9C9), _text()))
        return [issue['code'] for issue in page.render_issues]

    assert issues(constant) == []
    assert issues(constant[:-1]) == ['UNKNOWN_STRUCTURED_FIELD']
    page, = extract_pages(_page(_field(0xD3A79B, constant), _text()))
    assert [issue['code'] for issue in page.render_issues] == ['UNKNOWN_STRUCTURED_FIELD']


def test_mgo_scale_to_fit_is_recognized_only_inside_a_graphic():
    mgo = _field(0xD3ABBB, bytes.fromhex('0005030420'))
    page, = extract_pages(_page(_field(0xD3A8BB), mgo, _field(0xD3A9BB)))
    assert 'UNKNOWN_STRUCTURED_FIELD' not in [issue['code'] for issue in page.render_issues]
    page, = extract_pages(_page(mgo, _text()))
    assert page.render_issues


def test_position_and_trim_keeps_native_viewport_and_requires_known_device_resolution():
    orders = bytes.fromhex('210400000009 9106000000080008') + bytes.fromhex('9201a0') * 8
    orders += bytes.fromhex('9300')
    gad = b'\x70\x0cIMAG\x00\x00' + len(orders).to_bytes(2, 'big') + b'IMAG' + orders
    fields = _page(
        _field(0xD3A8BB),
        _field(0xD3A66B, bytes.fromhex('034301 084b00000bb80bb8 094c02000008000008')),
        _field(0xD3AC6B, bytes.fromhex('0117 000000000000 00002d000000000000000000002d0000')),
        _field(0xD3ABBB, bytes.fromhex('0005030410')),
        _field(0xD3A6BB, bytes.fromhex('f612000000000bb80bb80000000000080000000a')),
        _field(0xD3EEBB, gad),
        _field(0xD3A9BB),
    )
    pending, = extract_pages(fields)
    assert any('resolution' in issue['message'].lower() for issue in pending.render_issues)
    page, = extract_pages(fields, goca_device_dpi=300)
    assert not page.render_issues
    assert page.graphics[0].view_box == (0, 0, 8, 8)
    assert 'viewBox="0 0 8 8" preserveAspectRatio="none" overflow="hidden"' in page_to_svg(page)


def test_ioca_object_environment_can_paint_without_picture_data():
    fields = [
        _field(0xD3A8FB),
        _field(0xD3A66B, bytes.fromhex('034301 084b00000bb80bb8 094c02000334000025 '
                                      '0f4e00010000000008080800d9d9d9')),
        _field(0xD3AC6B, bytes.fromhex('0117001b5b0033f000002d000000000000000000002d0000')),
        _field(0xD3ABFB, bytes.fromhex('0005030410')),
        _field(0xD3A6FB, bytes.fromhex('000bb80bb803340025')),
    ]
    page, = extract_pages(_page(*fields, _field(0xD3A9FB)))
    assert not page.render_issues
    assert 'fill="#d9d9d9"' in page_to_svg(page)
    page, = extract_pages(_page(*fields, _field(0xD3EEFB, b'\x00'), _field(0xD3A9FB)))
    assert [issue['code'] for issue in page.render_issues] == ['IMAGE_NOT_RENDERED']


def test_legacy_im_raster_fields_are_decoded_in_order():
    origin = bytes.fromhex('00000a 000014 00002d00 0000000000000000 03e803e8 ffff')
    dimensions = bytes.fromhex('0000096009600000000000000000 0bb80bb800080002 000000002d00 000000000001ff07')
    image = _field(0xD3A87B), _field(0xD3A77B, origin), _field(0xD3A67B, dimensions)
    first = _field(0xD3EE7B, b'\x83')
    second = _field(0xD3EE7B, b'\xef')
    end = _field(0xD3A97B)
    page, = extract_pages(_page(*image, first, second, end))
    assert not page.render_issues
    assert len(page.images) == 1 and page.images[0].crisp
    page, = extract_pages(_page(*image, first, end))
    assert not page.images
    assert [issue['code'] for issue in page.render_issues] == ['IMAGE_NOT_RENDERED']
