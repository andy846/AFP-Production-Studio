"""Render extracted pages as SVG markup.

A deliberately rough first pass: text runs are drawn at their PTOCA
coordinates in a substitute font (no embedded FOCA/TrueType metrics yet),
rules are drawn as rectangles. Coordinates are L-units, so the SVG
viewBox is the page size and the browser scales it.
"""

import base64
import json
import logging
from typing import List
from xml.sax.saxutils import escape, quoteattr

from readafp.ptoca import MAX_RUNS_PER_PAGE, ImageRef, Page, VectorGraphic

logger = logging.getLogger(__name__)


def _fidelity_attr(notes) -> str:
    """Serialize fidelity notes to a ``data-fidelity`` JSON attribute.

    The viewer reads this to mark approximated elements and explain, on
    hover, why the render may differ from the original. Empty when a run
    or image is rendered exactly as the AFP specifies.
    """
    if not notes:
        return ""
    payload = json.dumps(
        [{"cat": n.cat, "msg": n.msg} for n in notes],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return f" data-fidelity={quoteattr(payload)}"

# Each CMYK plane JPEG is grayscale (R=G=B = ink amount). The filters
# map a plane to its complement color (C ink absorbs red, ...), so
# multiply-blending the four planes composes the inks optically:
# R = (1-C)(1-K), G = (1-M)(1-K), B = (1-Y)(1-K).
_INK_FILTERS = (
    "<defs>"
    '<filter id="ink-c" color-interpolation-filters="sRGB">'
    '<feColorMatrix values="-1 0 0 0 1  0 0 0 0 1  0 0 0 0 1  0 0 0 1 0"/>'
    "</filter>"
    '<filter id="ink-m" color-interpolation-filters="sRGB">'
    '<feColorMatrix values="0 0 0 0 1  0 -1 0 0 1  0 0 0 0 1  0 0 0 1 0"/>'
    "</filter>"
    '<filter id="ink-y" color-interpolation-filters="sRGB">'
    '<feColorMatrix values="0 0 0 0 1  0 0 0 0 1  0 0 -1 0 1  0 0 0 1 0"/>'
    "</filter>"
    '<filter id="ink-k" color-interpolation-filters="sRGB">'
    '<feColorMatrix values="-1 0 0 0 1  0 -1 0 0 1  0 0 -1 0 1  0 0 0 1 0"/>'
    "</filter>"
    "</defs>"
)


def _glyph_ink_id(color: str) -> str:
    """A filter id unique to one recolor value (sanitized hex)."""
    return "glyphink-" + "".join(ch for ch in color if ch.isalnum())


def _glyph_ink_filters(page) -> str:
    """<defs> recoloring 1-bit black-on-white glyph bitmaps to a text color.

    Each distinct ``ImageRef.recolor`` gets one filter that turns the ink
    into a flooded color on a transparent background, in three steps:
      1. invert RGB (black ink -> white, white box -> black);
      2. luminanceToAlpha -> an alpha mask opaque over the (now white) ink;
      3. feFlood the target color, clipped to that mask by feComposite "in".
    The white box becomes transparent, so colored glyphs composite cleanly
    over page content. (A single 1-R alpha matrix reads inverted in
    browsers — the invert + luminanceToAlpha idiom is the reliable one.)
    """
    colors = sorted({img.recolor for img in page.images if img.recolor})
    if not colors:
        return ""
    defs = ["<defs>"]
    for color in colors:
        defs.append(
            f'<filter id="{_glyph_ink_id(color)}" '
            f'color-interpolation-filters="sRGB">'
            '<feColorMatrix type="matrix" '
            'values="-1 0 0 0 1  0 -1 0 0 1  0 0 -1 0 1  0 0 0 1 0"/>'
            '<feColorMatrix type="luminanceToAlpha" result="m"/>'
            f'<feFlood flood-color={quoteattr(color)} result="c"/>'
            '<feComposite in="c" in2="m" operator="in"/>'
            "</filter>"
        )
    defs.append("</defs>")
    return "".join(defs)


def _rotate_attr(rotate) -> str:
    """A ``transform="rotate(angle cx cy)"`` attribute, or "" when upright."""
    if not rotate:
        return ""
    angle, cx, cy = rotate
    return f' transform="rotate({angle} {cx} {cy})"'


def _image_markup(img: ImageRef) -> str:
    """One placed image: a plain <image>, or a CMYK plane composite."""
    box = (
        f'x="{img.x}" y="{img.y}" width="{img.width}" '
        f'height="{img.height}" preserveAspectRatio="xMidYMid meet"'
    )
    fid = _fidelity_attr(img.notes)
    xf = _rotate_attr(img.rotate)
    if not img.bands:
        b64 = base64.b64encode(img.data).decode("ascii")
        crisp = ' style="image-rendering:pixelated"' if img.crisp else ""
        ink = f' filter="url(#{_glyph_ink_id(img.recolor)})"' if img.recolor else ""
        return (
            f'<image {box}{crisp}{ink}{xf}{fid} '
            f'href="data:{img.mime};base64,{b64}"/>'
        )
    parts = [f'<g style="isolation:isolate"{fid}>']
    for ink, blob in zip("cmyk", img.bands):
        b64 = base64.b64encode(blob).decode("ascii")
        # The first (opaque) plane is the blend base for the rest.
        blend = "" if ink == "c" else ' style="mix-blend-mode:multiply"'
        parts.append(
            f'<image {box} filter="url(#ink-{ink})"{blend} '
            f'href="data:image/jpeg;base64,{b64}"/>'
        )
    parts.append("</g>")
    return "".join(parts)


def _fit(texts, i) -> str:
    """Stretch a run to the width the AFP's own positioning implies.

    If the next run sits on the same baseline, the gap between their
    start positions minus one space is the width the producer gave this
    run's glyphs. Substitute fonts render a few percent off, which makes
    underlines overshoot and trailing punctuation drift; textLength
    pins the run to the intended extent. The ratio guard keeps column
    gaps and short runs from triggering visible distortion.
    """
    run = texts[i]
    if not run.fit:
        # Synthetic fixed-layout text (e.g. font specimen grids) is placed
        # at exact column positions and must not be stretched to fill them.
        return ""
    if run.orientation:
        # textLength stretches along the horizontal axis; a rotated run's
        # advance is not horizontal, so the implied-width fit doesn't apply.
        return ""
    nxt = texts[i + 1] if i + 1 < len(texts) else None
    if nxt is None or nxt.y != run.y or nxt.x <= run.x:
        return ""
    if len(run.text.strip()) < 4:
        return ""
    avail = nxt.x - run.x - int(0.3 * run.font_size)  # minus one space
    est = len(run.text) * 0.52 * run.font_size
    if est <= 0 or not 0.7 <= avail / est <= 1.4:
        return ""
    # spacingAndGlyphs scales the glyph shapes to the AFP-implied width, so a
    # narrower substitute font reads as a slightly wider face rather than
    # letters spread apart by extra gaps (which "spacing" alone produced).
    return f' textLength="{avail}" lengthAdjust="spacingAndGlyphs"'


# Arial's space glyph advances about this fraction of the em. Used to turn an
# SVI absolute space width into an SVG word-spacing delta (which is added on
# top of the font's own space advance).
_ARIAL_SPACE_RATIO = 0.278


def _word_spacing(run) -> str:
    """Honor a run's SVI space width via SVG word-spacing.

    The AFP set each space's advance to ``run.space_width`` L-units (producers
    vary it per line to justify). word-spacing is additive, so subtract the
    substitute font's own space advance. Floored so a tight last line never
    overlaps its words.
    """
    if run.space_width is None:
        return ""
    default_space = _ARIAL_SPACE_RATIO * run.font_size
    delta = run.space_width / run.horizontal_ratio - default_space
    floor = -0.12 * run.font_size
    if delta < floor:
        delta = floor
    return f' word-spacing="{delta:.1f}"'


def _vector_graphic_markup(vg: VectorGraphic) -> str:
    """Nested <svg> that maps GPS coordinates to L-unit page space."""
    g = vg.graphic
    view_box = f"0 0 {g.gps_w} {g.gps_h}"
    aspect = ""
    if vg.view_box is not None:
        view_box = " ".join(f"{value:.8g}" for value in vg.view_box)
        aspect = ' preserveAspectRatio="none"'
    inner = (
        f'<svg x="{vg.x}" y="{vg.y}" width="{vg.width}" height="{vg.height}" '
        f'viewBox="{view_box}"{aspect} overflow="hidden">'
        f"{g.svg}"
        f"</svg>"
    )
    # Wrap in a <g> for rotation — transform on <svg> is SVG2-only, but <g>
    # works everywhere.
    xf = _rotate_attr(vg.rotate)
    return f"<g{xf}>{inner}</g>" if xf else inner


def _append_layer(parts, page, glyph_ids, start, end):
    rule_start, image_start, graphic_start, text_start = start
    rule_end, image_end, graphic_end, text_end = end
    for rule in page.rules[rule_start:rule_end]:
        # Rules extend from the current position in the +I/+B direction
        # (negative length or width extends the other way).
        if rule.axis == "I":
            x, y = rule.x, rule.y
            w, h = rule.length, rule.thickness
        else:
            x, y = rule.x, rule.y
            w, h = rule.thickness, rule.length
        if w < 0:
            x, w = x + w, -w
        if h < 0:
            y, h = y + h, -h
        src = f' data-src="{rule.src}"' if rule.src is not None else ""
        parts.append(
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}"{src} '
            f'fill={quoteattr(rule.color)}/>'
        )
    for img in page.images[image_start:image_end]:
        parts.append(_image_markup(img))
    for vg in page.graphics[graphic_start:graphic_end]:
        parts.append(_vector_graphic_markup(vg))
    for i in range(text_start, text_end):
        run = page.texts[i]
        if run.outlines is not None:
            sx, sy, placements = run.outlines
            rotate = f" rotate({run.orientation})" if run.orientation else ""
            parts.append(f'<g transform="translate({run.x} {run.y}){rotate}" fill={quoteattr(run.color)}>')
            for offset, path in placements:
                parts.append(f'<use href="#{glyph_ids[path]}" '
                             f'transform="translate({offset:.8g} 0) scale({sx:.8g} {-sy:.8g})"/>')
            parts.append("</g>")
            continue
        weight = ' font-weight="bold"' if run.font_weight == "bold" else ""
        family = (
            f" font-family={quoteattr(run.font_family)}"
            if run.font_family != "Arial"
            else ""
        )
        src = f' data-src="{run.src}"' if run.src is not None else ""
        rot = (
            f' transform="rotate({run.orientation},{run.x},{run.y})"'
            if run.orientation
            else ""
        )
        if run.horizontal_ratio != 1.0:
            transforms = f"translate({run.x} {run.y})"
            if run.orientation:
                transforms += f" rotate({run.orientation})"
            transforms += f" scale({run.horizontal_ratio:.8g} 1) translate({-run.x} {-run.y})"
            rot = f' transform="{transforms}"'
        # SVI word-spacing and the implied-width fit both set a run's extent;
        # when the AFP gives an explicit space width, prefer it over the
        # next-run-position estimate so justified spaces aren't overridden.
        ws = _word_spacing(run)
        width = ws if ws else _fit(page.texts, i)
        parts.append(
            f'<text x="{run.x}" y="{run.y}" font-size="{run.font_size}"'
            f"{family}{weight}{src}{rot}{width}"
            f"{_fidelity_attr(run.notes)} "
            f'fill={quoteattr(run.color)}>{escape(run.text)}</text>'
        )


def page_to_svg(page: Page) -> str:
    """Build an SVG document string for one page."""
    issues = [dict(issue) for issue in page.render_issues]
    if page.coded_text_incomplete and not any(issue["code"] == "GLYPH_NOT_RENDERED" for issue in issues):
        issues.append({"code": "EMBEDDED_GLYPH_TEXT_MAPPING_UNAVAILABLE", "offset": None,
                       "message": "Embedded glyphs are visible, but their Unicode text mapping is unavailable."})
    if page.truncated:
        issues.append({"code": "RENDER_LIMIT", "offset": None, "message": "Some page content exceeds the preview limits."})
    if any(note.cat in ("font", "glyph", "codepage") for run in page.texts for note in run.notes):
        issues.append({"code": "FONT_OR_TEXT_APPROXIMATION", "offset": None,
                       "message": "Font substitutions or text decoding approximations affect this preview."})
    if len(issues) > 128:
        issues = issues[:127] + [{"code": "ADDITIONAL_RENDER_ISSUES", "offset": None,
                                 "message": "More display issues exist than can be listed in this preview."}]
    for issue in issues:
        code = issue["code"]
        if code.startswith("MISSING_"):
            category = "external_resource"
        elif "MALFORMED" in code or code in ("UNCLOSED_OBJECT", "UNCLOSED_RESOURCE", "IMAGE_DATA_PARTIAL"):
            category = "invalid_data"
        elif "APPROXIMATION" in code or code == "TRUETYPE_FONT_NOT_VERIFIED":
            category = "approximation"
        elif code == "EMBEDDED_GLYPH_TEXT_MAPPING_UNAVAILABLE":
            category = "text_mapping"
        else:
            category = "unsupported"
        issue["category"] = category
        issue["impact"] = "approximation" if category in ("approximation", "text_mapping") else "omission"
    status = "incomplete" if any(issue["impact"] == "omission" for issue in issues) else "approximate" if issues else "not_verified"
    issue_attr = ' data-preview-status="' + status + '"'
    if issues:
        issue_attr += " data-render-issues=" + quoteattr(json.dumps(issues, separators=(",", ":")))
    parts: List[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'viewBox="0 0 {page.width} {page.height}" '
        f'data-upi="{page.units_per_inch}" '
        f'font-family="Arial, Helvetica, sans-serif"{issue_attr}>',
        f'<rect width="{page.width}" height="{page.height}" fill="#ffffff"/>',
    ]
    if any(img.bands for img in page.images):
        parts.append(_INK_FILTERS)
    parts.append(_glyph_ink_filters(page))
    glyph_ids = {}
    for run in page.texts:
        if run.outlines is not None:
            for _, path in run.outlines[2]:
                if path not in glyph_ids:
                    glyph_ids[path] = f"tt-glyph-{len(glyph_ids)}"
    if glyph_ids:
        parts.append("<defs>" + "".join(
            f'<path id="{name}" d={quoteattr(path)}/>' for path, name in glyph_ids.items()
        ) + "</defs>")
    start = (0, 0, 0, 0)
    for end in (*page.overlay_boundaries, page.paint_position()):
        _append_layer(parts, page, glyph_ids, start, end)
        start = end
    if page.truncated:
        parts.append(
            f'<text x="60" y="{page.height - 80}" font-size="200" '
            f'fill="#9aa0b8">[render truncated: page content exceeds '
            f"{MAX_RUNS_PER_PAGE} runs]</text>"
        )
    parts.append("</svg>")
    return "".join(parts)


def pages_to_svgs(
    pages: List[Page], limit: int, content_budget: int = 50000
) -> List[str]:
    """Render up to ``limit`` pages, stopping early if the cumulative
    element count exceeds ``content_budget`` (keeps the embedded SVG
    payload bounded for dense documents)."""
    out: List[str] = []
    used = 0
    for page in pages[:limit]:
        out.append(page_to_svg(page))
        used += len(page.texts) + len(page.rules)
        if used > content_budget:
            break
    if len(out) < len(pages):
        logger.info("rendering first %d of %d pages", len(out), len(pages))
    return out
