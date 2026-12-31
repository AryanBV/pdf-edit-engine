"""Builder: text positioned the way real producers position it.

``tests/test_placement.py`` needs pages whose drawing instructions differ while
the visible line is the same: one operator per line (reportlab), one operator
per glyph under a scaled and flipped page (Chrome), a page scaled by ``cm``
(LibreOffice, Cairo), next-line operators, and so on. The stream is written by
the test; this module only supplies the page and an embedded font.

The font is Bitstream Vera, which ships inside reportlab (a dev dependency) and
may be embedded and redistributed, so these pages build on every host. Its
widths are written the way Chrome writes them: a glyph whose width equals
``/DW`` is left out of ``/W``.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pikepdf
import reportlab  # type: ignore[import-untyped]

from ._common import build_tounicode_cmap, save_pdf_deterministic
from ._truetype_assembler import EmbeddedFont, embed_identity_h_font

if TYPE_CHECKING:
    from collections.abc import Callable

FONT_PATH = Path(reportlab.__file__).parent / "fonts" / "Vera.ttf"
CORPUS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 .,:%-"


def build_placed_text_pdf(
    out_path: Path,
    stream: Callable[[EmbeddedFont], str],
    *,
    size: tuple[float, float] = (400.0, 200.0),
    default_width: str | None = None,
    word_codes: str | None = None,
) -> EmbeddedFont:
    """Write a one-page PDF whose content stream is ``stream(font)``.

    Args:
        out_path: Where to write the PDF.
        stream: Receives the embedded font (named ``/F1`` on the page) and
            returns the content stream.
        size: Page width and height in points.
        default_width: A character whose width becomes ``/DW``; every glyph of
            that width is then left out of ``/W``, as Chrome does.
        word_codes: The characters the page uses. The font is then numbered the
            way Word numbers it: see :func:`_number_like_word`.

    Returns:
        The embedded font, for its true advances.
    """
    pdf = pikepdf.Pdf.new()
    try:
        corpus = CORPUS if word_codes is None else CORPUS + '!"'
        font = embed_identity_h_font(pdf, FONT_PATH, corpus, retain_gids=True)
        if word_codes is not None:
            font = _number_like_word(pdf, font, word_codes)
        cid_font = font.type0["/DescendantFonts"][0]
        if default_width is not None:
            dw = font.advances_1000[font.cp_to_gid[ord(default_width)]]
            cid_font["/DW"] = dw
            listed: list[object] = []
            for gid, width in sorted(font.advances_1000.items()):
                if width != dw:
                    listed += [gid, pikepdf.Array([width])]
            cid_font["/W"] = pikepdf.Array(listed)
        page = pikepdf.Dictionary(
            {
                "/Type": pikepdf.Name("/Page"),
                "/MediaBox": pikepdf.Array([0, 0, *size]),
                "/Resources": pikepdf.Dictionary(
                    {"/Font": pikepdf.Dictionary({"/F1": pdf.make_indirect(font.type0)})}
                ),
                "/Contents": pikepdf.Stream(pdf, stream(font).encode("latin-1")),
            }
        )
        pdf.pages.append(pikepdf.Page(page))
        out_path.write_bytes(save_pdf_deterministic(pdf))
        return font
    finally:
        pdf.close()


def _number_like_word(pdf: pikepdf.Pdf, font: EmbeddedFont, used: str) -> EmbeddedFont:
    """Give the font the codes Microsoft Word 16 gives it.

    Seen in files saved as PDF by Word: codes run 1, 2, 3 ... in the order the
    page uses the characters, ``/CIDToGIDMap`` turns them into glyph numbers,
    and ``/ToUnicode`` calls code 0, the box for a missing glyph, a space. The
    font file itself knows more characters than have a code.
    """
    cids = {ord(ch): n for n, ch in enumerate(dict.fromkeys(used), 1)}
    glyph_of = {cid: font.cp_to_gid[cp] for cp, cid in cids.items()}
    advances = {cid: font.advances_1000[gid] for cid, gid in glyph_of.items()}
    cid_font = font.type0["/DescendantFonts"][0]
    table = b"".join(gid.to_bytes(2, "big") for gid in [0, *glyph_of.values()])
    cid_font["/CIDToGIDMap"] = pikepdf.Stream(pdf, table)
    cid_font["/W"] = pikepdf.Array([0, pikepdf.Array([600, *advances.values()])])
    names = {0: 0x20, **{cid: cp for cp, cid in cids.items()}}
    font.type0["/ToUnicode"] = pikepdf.Stream(pdf, build_tounicode_cmap(names).encode("latin-1"))
    return replace(font, cp_to_gid=cids, advances_1000=advances)


def show(font: EmbeddedFont, text: str) -> str:
    """One ``Tj`` for the whole text."""
    return f"<{font.encode(text)}> Tj"


def show_per_glyph(font: EmbeddedFont, text: str, size: float) -> str:
    """One ``Tj`` per glyph, each placed by its own ``Td``: how Chrome writes a line."""
    ops: list[str] = []
    for i, ch in enumerate(text):
        if i:
            ops.append(f"{font.advance(text[i - 1], size):.7f} 0 Td")
        ops.append(f"<{font.encode(ch)}> Tj")
    return "\n".join(ops)
