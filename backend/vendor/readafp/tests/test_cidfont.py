import pytest

from readafp.cidfont import CidFont
from readafp.parser import StructuredField
from readafp.ptoca import extract_pages
from readafp.render import page_to_svg

_CID_SYSTEM = b"/Registry (Test) def\n/Ordering (Unit) def\n/Supplement 0 def\n"


def _object(kind, descriptor, data):
    name = b'\0\x06test'
    desc = (len(descriptor) + 3).to_bytes(2, 'big') + bytes([kind]) + descriptor
    size = (8 + len(name) + len(desc) + len(data)).to_bytes(4, 'big')
    check = bytes(sum(data[i::4]) % 256 for i in range(4))
    return size + check + name + desc + data


def _fng(cmap_system=_CID_SYSTEM):
    # A square with a declared advance of 500 design units.
    glyph = bytes([139, 248, 136, 13, 139, 139, 21, 239, 6, 239, 7, 39, 6, 9, 14])
    data = bytes([6, 6, 6 + len(glyph), 0, 0, 0]) + glyph
    header = b'''%!PS-Adobe-3.0 Resource-CIDFont
/CIDFontType 0 def
/CIDMapOffset 0 def
/FDBytes 0 def
/GDBytes 1 def
/CIDCount 2 def
/FDArray 1 array
/FontMatrix [0.001 0 0 0.001 0 0] def
/lenIV -1 def
'''
    program = header + _CID_SYSTEM + f'(Binary) {len(data)} StartData '.encode('ascii') + data
    cmap = b'''%!PS-Adobe-3.0 Resource-CMap
begincmap
''' + cmap_system + b'''
/WMode 0 def
1 begincodespacerange
<0000> <FFFF>
endcodespacerange
1 begincidrange
<0041> <0041> 1
endcidrange
endcmap
'''
    return _object(5, bytes(5), program) + _object(1, bytes(7), cmap)


def test_wrapped_cid_outline_and_advance():
    face = CidFont(_fng())
    assert face.units_per_em == 1000
    glyph = face.glyph('A')
    assert glyph.advance == 500
    assert ('l', 100, 100) in glyph.segments
    assert face.glyph('B') is None


def test_bad_checksum_and_truncated_container_are_rejected():
    fng = _fng()
    with pytest.raises(ValueError):
        CidFont(fng[:-1])
    with pytest.raises(ValueError):
        CidFont(fng[:-1] + bytes([fng[-1] ^ 1]))


def test_cmap_from_another_cid_system_is_rejected():
    with pytest.raises(ValueError, match='system identifiers differ'):
        CidFont(_fng(_CID_SYSTEM.replace(b'Unit', b'Other')))


@pytest.mark.parametrize('character,verified', [('A', True), ('B', False)])
def test_mcf2_cid_mapping_draws_original_paths_or_keeps_approximation(character, verified):
    def name(value):
        return value.ljust(8).encode('cp500')

    mcf = bytes.fromhex('04240501 0c028e00') + name('XZTEST')
    mcf += bytes.fromhex('091f0000017c000000 045d017c 065082007200')
    font_control = bytearray(42)
    font_control[1] = 0x1E
    font_control[15] = 10
    fields = [
        (0xD3A88A, name('XZTEST')),
        (0xD3A78A, bytes.fromhex('1901')),
        (0xD38C8A, name('CZTEST') + name('T1TEST') + bytes(9)),
        (0xD3A98A, b''),
        (0xD3A889, name('CZTEST')),
        (0xD3A789, bytes(font_control)),
        (0xD38C89, name('LA020000') + bytes.fromhex('01f4')),
        (0xD3EE89, _fng()),
        (0xD3A989, b''),
        (0xD3A8A8, b''),
        (0xD3A8AF, b''),
        (0xD3A6AF, bytes.fromhex('0000 3840 3840 002e82 0041c6')),
        (0xD3AB8A, (len(mcf) + 2).to_bytes(2, 'big') + mcf),
        (0xD3EE9B, bytes.fromhex('2bd3 04c70870 04d30728 03f101 04da') + character.encode('utf-16-be')),
        (0xD3A9AF, b''),
        (0xD3A9A8, b''),
    ]
    page, = extract_pages([StructuredField(i, code, 0, 0, data) for i, (code, data) in enumerate(fields)])
    run, = page.texts
    assert run.text == character and run.font_size == 380
    assert (run.outlines is not None) is verified
    assert ('FONT_OR_TEXT_APPROXIMATION' not in page_to_svg(page)) is verified
    assert ('CID_GLYPH_NOT_MAPPED' not in {issue['code'] for issue in page.render_issues}) is verified
