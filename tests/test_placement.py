"""Where the words land after an edit.

Every position here is measured with pdfminer.six, never with the engine's own
locator: the faults these tests pin down were faults in the engine's measuring,
so its own numbers looked fine while the page looked wrong.

``fixtures/chrome_order.pdf`` is a real page printed by Chrome 153 (Skia/PDF),
set in Bitstream Vera, which may be embedded and redistributed.
"""

from __future__ import annotations

import io
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import pikepdf
import pytest
from fontTools.ttLib import TTFont  # type: ignore[import-untyped]
from pdfminer.high_level import extract_pages
from pdfminer.layout import LTChar, LTRect

from pdf_edit_engine import Edit, batch_replace, find, replace, replace_all

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from corpus_builders.placed_text import (  # noqa: E402
    build_placed_text_pdf,
    show,
    show_per_glyph,
)

if TYPE_CHECKING:
    from corpus_builders._truetype_assembler import EmbeddedFont

CHROME = Path(__file__).parent / "fixtures" / "chrome_order.pdf"
TOLERANCE = 0.05  # points: a twentieth of what an eye can see on paper


@dataclass(frozen=True)
class Glyph:
    text: str
    x0: float
    x1: float
    y: float
    font: str
    colour: object = None


def glyphs(path: Path | str) -> list[Glyph]:
    """Every glyph on page 1 as pdfminer places it, in reading order."""
    found: list[Glyph] = []

    def walk(item: object) -> None:
        if isinstance(item, LTChar):
            place = (item.x0, item.x1, item.matrix[5])
            colour = item.graphicstate.ncolor
            found.append(Glyph(item.get_text(), *place, item.fontname, colour))
        elif hasattr(item, "__iter__"):
            for child in item:
                walk(child)

    for page in extract_pages(str(path), page_numbers=[0], laparams=None):
        walk(page)
    return sorted(found, key=lambda g: (-round(g.y, 1), g.x0))


def line_of(path: Path | str, word: str) -> list[Glyph]:
    """The glyphs of the line that contains ``word``."""
    by_y: dict[float, list[Glyph]] = {}
    for g in glyphs(path):
        by_y.setdefault(round(g.y, 1), []).append(g)
    for line in by_y.values():
        if word in "".join(g.text for g in line):
            return line
    raise AssertionError(f"{word!r} is on no line: {[text(v) for v in by_y.values()]}")


def text(line: list[Glyph]) -> str:
    return "".join(g.text for g in line)


def span(line: list[Glyph], word: str) -> tuple[float, float]:
    """Left and right edge of ``word`` on ``line``."""
    at = text(line).index(word)
    return line[at].x0, line[at + len(word) - 1].x1


def assert_flows(line: list[Glyph]) -> None:
    """Each glyph starts where the one before it ends: no squeeze, gap or overlap."""
    for left, right in zip(line, line[1:], strict=False):
        assert right.x0 == pytest.approx(left.x1, abs=TOLERANCE), (
            f"{left.text!r} ends at {left.x1:.2f}, {right.text!r} starts at {right.x0:.2f} "
            f"in {text(line)!r}"
        )


def widths(line: list[Glyph]) -> dict[tuple[str, str], float]:
    return {(g.font, g.text): g.x1 - g.x0 for g in line}


def assert_only_the_word_changed(before: Path | str, after: Path | str, old: str, new: str) -> None:
    """The words in front stay, those behind move by exactly the change in width.

    Producers kern (Chrome sets "Pa" closer than the two widths add up to), so
    a kept line is compared with itself, letter by letter, not with a sum of widths.
    """
    was, now = line_of(before, old), line_of(after, new)
    assert text(now) == text(was).replace(old, new, 1)
    at = text(was).index(old)
    behind_was, behind_now = was[at + len(old) :], now[at + len(new) :]
    for a, b in zip(was[:at], now[:at], strict=True):
        assert b.x0 == pytest.approx(a.x0, abs=TOLERANCE)
    word_was, word_now = span(was, old), span(now, new)
    assert word_now[0] == pytest.approx(word_was[0], abs=TOLERANCE)
    assert_flows(now[at : at + len(new)])
    grown = word_now[1] - word_was[1]
    for a, b in zip(behind_was, behind_now, strict=True):
        assert b.x0 == pytest.approx(a.x0 + grown, abs=TOLERANCE), (a.text, text(now))
    unchanged_except(before, after, old)


def assert_natural(before: Path | str, after: Path | str, word: str) -> None:
    """Letters in ``word`` are as wide as the same letters in the untouched file."""
    normal = widths(glyphs(before))
    line = line_of(after, word)
    at = text(line).index(word)
    for g in line[at : at + len(word)]:
        usual = normal.get((g.font, g.text))
        if usual is not None:
            assert g.x1 - g.x0 == pytest.approx(usual, abs=TOLERANCE), (
                f"{g.text!r} in {word!r} is {g.x1 - g.x0:.2f} wide, normally {usual:.2f}"
            )


def unchanged_except(before: Path | str, after: Path | str, word_before: str) -> None:
    """Every line but the edited one is exactly where it was."""
    edited_y = round(line_of(before, word_before)[0].y, 1)
    old = [g for g in glyphs(before) if round(g.y, 1) != edited_y]
    new = [g for g in glyphs(after) if round(g.y, 1) != edited_y]
    assert text(old) == text(new)
    for a, b in zip(old, new, strict=True):
        assert (b.x0, b.y) == pytest.approx((a.x0, a.y), abs=TOLERANCE)


def edit(source: Path, out: Path, old: str, new: str, **options: bool) -> list[str]:
    """Replace the first ``old``; returns the kinds of loss the engine reports."""
    result = replace(str(source), find(str(source), old)[0], new, str(out), **options)
    assert result.success, result
    return [d.kind for d in result.fidelity_report.degradations]


@pytest.fixture
def out(tmp_path: Path) -> Path:
    return tmp_path / "out.pdf"


# ── Measuring ─────────────────────────────────────────────────────────


def test_the_engine_measures_chrome_glyphs_like_pdfminer_does() -> None:
    """Position and width of every glyph, on a page Chrome scales and flips."""
    from pdf_edit_engine.locator import _build_index

    with pikepdf.open(CHROME) as pdf:
        ours = [c for e in _build_index(pdf.pages[0], 0) for c in e.characters or []]
    ours.sort(key=lambda c: (-round(c.page_y, 1), c.page_x))
    theirs = glyphs(CHROME)
    assert "".join(c.unicode_char for c in ours) == text(theirs)
    for a, b in zip(ours, theirs, strict=True):
        assert a.page_x == pytest.approx(b.x0, abs=TOLERANCE)
        assert a.page_x + a.width == pytest.approx(b.x1, abs=TOLERANCE), a.unicode_char


def test_a_word_with_a_ligature_reads_as_one_word(tmp_path: Path) -> None:
    """Both letters of "ft" used to stand at the same place, so the word seemed to
    end half a glyph early and a space was read into it: "aft er"."""
    from pdf_edit_engine import get_text

    def stream(font: EmbeddedFont) -> str:
        return (
            "q 0.75 0 0 0.75 0 0 cm BT /F1 16 Tf 1 0 0 1 53 133 Tm "
            f"{show(font, 'a')} {font.advance('a', 16):.4f} 0 Td {show(font, 'M')} "
            f"{font.advance('M', 16):.4f} 0 Td {show(font, 'er')} ET Q"
        )

    source = tmp_path / "in.pdf"
    font = build_placed_text_pdf(source, stream)
    with pikepdf.open(source, allow_overwriting_input=True) as pdf:
        type0 = pdf.pages[0].Resources.Font.F1
        cmap, code = type0.ToUnicode.read_bytes().decode(), f"<{font.encode('M')}>"
        assert f"{code} <004D>" in cmap
        cmap = cmap.replace(f"{code} <004D>", f"{code} <00660074>")  # the M shows an "ft"
        type0.ToUnicode = pdf.make_stream(cmap.encode())
        pdf.save(source)
    assert get_text(str(source)).strip() == "after"
    first, second = (c for c in find(str(source), "ft")[0].characters)
    assert second.page_x == pytest.approx(first.page_x + first.width, abs=TOLERANCE)


def test_the_bounding_box_of_a_match_ends_where_the_word_ends() -> None:
    box = find(str(CHROME), "30 days")[0].bounding_box
    left, right = span(line_of(CHROME, "30 days"), "30 days")
    assert (box[0], box[2]) == pytest.approx((left, right), abs=TOLERANCE)


@pytest.mark.parametrize("encoding", ["/WinAnsiEncoding", None, "differences"])
def test_the_standard_fonts_have_their_true_widths(tmp_path: Path, encoding: str | None) -> None:
    """They may come without /Widths, and reportlab writes them that way."""
    from pdf_edit_engine.locator import _build_index

    font = pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name("/Times-Bold")
    )
    if encoding == "differences":
        font.Encoding = pikepdf.Dictionary(
            Type=pikepdf.Name.Encoding,
            BaseEncoding=pikepdf.Name.WinAnsiEncoding,
            Differences=[105, pikepdf.Name("/W")],  # the code of "i" shows a W
        )
    elif encoding:
        font.Encoding = pikepdf.Name(encoding)
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(400, 200))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
    page.Contents = pdf.make_stream(b"BT /F1 12 Tf 40 100 Td (William Miller, 12%) Tj ET")
    source = tmp_path / "in.pdf"
    pdf.save(source)
    ours = [c for e in _build_index(pdf.pages[0], 0) for c in e.characters or []]
    for a, b in zip(ours, glyphs(source), strict=True):
        assert (a.page_x, a.page_x + a.width) == pytest.approx((b.x0, b.x1), abs=TOLERANCE)


# ── A page printed by Chrome ──────────────────────────────────────────


@pytest.mark.parametrize("reflow", [True, False])
@pytest.mark.parametrize("new", ["33 days", "13 days", "120 days", "0 days", "three hundred days"])
def test_chrome_new_words_keep_their_width_and_the_line_closes_up(
    out: Path, new: str, reflow: bool
) -> None:
    kinds = edit(CHROME, out, "30 days", new, reflow=reflow)
    assert text(line_of(out, new)) == f"Payment is due within {new} of delivery."
    assert_natural(CHROME, out, new)
    assert_only_the_word_changed(CHROME, out, "30 days", new)
    assert kinds == []


def test_chrome_text_in_the_next_block_moves_too(out: Path) -> None:
    """The bold sum and the words after it are three separate BT/ET blocks."""
    edit(CHROME, out, "4,500 rupees", "500 rupees")
    assert text(line_of(out, "500 rupees")) == "The total is 500 rupees for this order."
    assert_only_the_word_changed(CHROME, out, "4,500 rupees", "500 rupees")
    edit(CHROME, out, "total", "total order")
    assert_only_the_word_changed(CHROME, out, "total", "total order")


def test_chrome_table_cells_stay_in_their_columns(out: Path) -> None:
    before = line_of(CHROME, "Kochi")
    edit(CHROME, out, "Cups", "Cups and boxes")
    after = line_of(out, "Cups and boxes")
    assert_natural(CHROME, out, "Cups and boxes")
    for cell in ("Kochi", "120"):
        assert span(after, cell) == pytest.approx(span(before, cell), abs=TOLERANCE)


def test_chrome_a_word_too_long_for_its_cell_stops_before_the_border(out: Path) -> None:
    """The one case where a squeeze is right: nowhere to go. It is reported."""
    before = line_of(CHROME, "Kochi")
    long = "the workshop at the port on Monday"
    kinds = edit(CHROME, out, "Kochi", long)
    after = line_of(out, long)
    border = 382 * 0.75  # the rule between the second and the third column
    assert span(after, long)[0] == pytest.approx(span(before, "Kochi")[0], abs=TOLERANCE)
    assert border - 8 < span(after, long)[1] < border
    assert span(after, "120") == pytest.approx(span(before, "120"), abs=TOLERANCE)
    assert "kerning_compressed" in kinds


def _underline_and_link(path: Path) -> tuple[tuple[float, float], tuple[float, float]]:
    """x-range of the blue underline and of the clickable area."""
    with pikepdf.open(path) as pdf:
        page = pdf.pages[0]
        rules = [
            [float(v) for v in operands]
            for operands, operator in pikepdf.parse_content_stream(page)
            if str(operator) == "re" and float(operands[1]) == 135
        ]
        rect = [float(v) for v in page.Annots[0].Rect]
    assert len(rules) == 1
    return (rules[0][0] * 0.75, (rules[0][0] + rules[0][2]) * 0.75), (rect[0], rect[2])


def test_chrome_a_link_after_the_edit_moves_with_its_underline(out: Path) -> None:
    kinds = edit(CHROME, out, "Write", "Write on Monday")
    assert_only_the_word_changed(CHROME, out, "Write", "Write on Monday")
    word = span(line_of(out, "Write on Monday"), "orders@example.com")
    underline, area = _underline_and_link(out)
    assert underline == pytest.approx(word, abs=1.0)
    assert area == pytest.approx(word, abs=1.0)
    assert kinds == []


def test_chrome_the_underline_of_an_edited_link_fits_the_new_word(out: Path) -> None:
    old, new = "orders@example.com", "orders.and.boxes@example.com"
    edit(CHROME, out, old, new)
    assert_only_the_word_changed(CHROME, out, old, new)
    word = span(line_of(out, new), new)
    underline, area = _underline_and_link(out)
    assert underline == pytest.approx(word, abs=1.0)
    assert area == pytest.approx(word, abs=1.0)


# ── Other ways of writing the same line ───────────────────────────────

SENTENCE = "Payment is due within 30 days of delivery."


def _one_operator(font: EmbeddedFont) -> str:
    return f"BT /F1 12 Tf 1 0 0 1 40 100 Tm {show(font, SENTENCE)} ET"


def _chrome_shape(font: EmbeddedFont) -> str:
    return (
        "0.24 0 0 -0.24 0 200 cm q 3.125 0 0 3.125 0 0 cm "
        f"BT /F1 16 Tf 1 0 0 -1 53.3333 133.3333 Tm {show_per_glyph(font, SENTENCE, 16)} ET Q"
    )


def _scaled_page(font: EmbeddedFont) -> str:
    return f"q 0.1 0 0 0.1 0 0 cm BT /F1 120 Tf 1 0 0 1 400 1000 Tm {show(font, SENTENCE)} ET Q"


def _scaled_matrix(font: EmbeddedFont) -> str:
    return f"BT /F1 1 Tf 12 0 0 12 40 100 Tm {show(font, SENTENCE)} ET"


def _words_by_td(font: EmbeddedFont) -> str:
    ops = ["BT /F1 12 Tf 1 0 0 1 40 100 Tm"]
    words = [w + " " for w in SENTENCE.split()]
    for i, word in enumerate(words):
        if i:
            ops.append(f"{font.advance(words[i - 1], 12):.4f} 0 Td")
        ops.append(show(font, word))
    return " ".join([*ops, "ET"])


def _words_by_tm(font: EmbeddedFont) -> str:
    ops, x = ["BT /F1 12 Tf"], 40.0
    for word in (w + " " for w in SENTENCE.split()):
        ops.append(f"1 0 0 1 {x:.4f} 100 Tm {show(font, word)}")
        x += font.advance(word, 12)
    return " ".join([*ops, "ET"])


def _words_following_the_cursor(font: EmbeddedFont) -> str:
    words = " ".join(show(font, w + " ") for w in SENTENCE.split())
    return f"BT /F1 12 Tf 1 0 0 1 40 100 Tm {words} ET"


def _kerned_array(font: EmbeddedFont) -> str:
    parts = " 0 ".join(f"<{font.encode(w + ' ')}>" for w in SENTENCE.split())
    return f"BT /F1 12 Tf 1 0 0 1 40 100 Tm [{parts}] TJ ET"


def _next_line_operator(font: EmbeddedFont) -> str:
    text_ops = f"{show(font, 'Dear Anna,')} <{font.encode(SENTENCE)}> '"
    return f"BT /F1 12 Tf 20 TL 1 0 0 1 40 120 Tm {text_ops} ET"


def _next_line_operator_with_spacing(font: EmbeddedFont) -> str:
    text_ops = f'{show(font, "Dear Anna,")} 0 0 <{font.encode(SENTENCE)}> "'
    return f"BT /F1 12 Tf 20 TL 1 0 0 1 40 120 Tm {text_ops} ET"


SHAPES = [
    _one_operator,
    _chrome_shape,
    _scaled_page,
    _scaled_matrix,
    _words_by_td,
    _words_by_tm,
    _words_following_the_cursor,
    _kerned_array,
    _next_line_operator,
    _next_line_operator_with_spacing,
]


@pytest.mark.parametrize("new", ["45 days", "5 days", "120 days", "WW MMMM"])
@pytest.mark.parametrize("shape", SHAPES, ids=lambda f: f.__name__.strip("_"))
def test_every_way_of_writing_a_line_gives_the_same_line(
    tmp_path: Path, out: Path, shape: object, new: str
) -> None:
    """The page after the edit is the page the producer would have written."""
    source = tmp_path / "in.pdf"
    font = build_placed_text_pdf(source, shape, default_width="5")  # type: ignore[arg-type]
    before = text(glyphs(source))
    kinds = edit(source, out, "30 days", new, reflow=False)
    wanted = SENTENCE.replace("30 days", new)
    line = line_of(out, new)
    assert text(line).rstrip() == wanted
    assert text(glyphs(out)).rstrip() == before.rstrip().replace("30 days", new)
    x = 40.0
    for g in line[: len(wanted)]:
        assert g.x0 == pytest.approx(x, abs=TOLERANCE), (g.text, text(line))
        assert g.y == pytest.approx(100.0, abs=TOLERANCE)
        x += font.advance(g.text, 12)
    assert kinds == []


def _table_row(font: EmbeddedFont) -> str:
    return (
        f"BT /F1 12 Tf 1 0 0 1 40 100 Tm {show(font, 'Cups')} "
        f"120 0 Td {show(font, 'Kochi')} 120 0 Td {show(font, '120')} "
        f"-240 -20 Td {show(font, 'Plates')} ET"
    )


def _table_row_in_one_array(font: EmbeddedFont) -> str:
    def gap(word: str) -> float:
        return -(120 - font.advance(word, 12)) / 12 * 1000

    cells = (
        f"<{font.encode('Cups')}> {gap('Cups'):.3f} "
        f"<{font.encode('Kochi')}> {gap('Kochi'):.3f} <{font.encode('120')}>"
    )
    return f"BT /F1 12 Tf 1 0 0 1 40 100 Tm [{cells}] TJ 0 -20 Td {show(font, 'Plates')} ET"


@pytest.mark.parametrize("new", ["Cup", "Large cups", "Cups for the shop in the port"])
@pytest.mark.parametrize("shape", [_table_row, _table_row_in_one_array])
def test_columns_do_not_move(tmp_path: Path, out: Path, shape: object, new: str) -> None:
    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, shape)  # type: ignore[arg-type]
    before = line_of(source, "Kochi")
    edit(source, out, "Cups", new, reflow=False)
    after = line_of(out, new)
    assert span(after, new)[1] < span(after, "Kochi")[0]
    for cell in ("Kochi", "120"):
        assert span(after, cell) == pytest.approx(span(before, cell), abs=TOLERANCE)
    unchanged_except(source, out, "Cups")


def test_a_squeeze_does_not_touch_other_columns(tmp_path: Path, out: Path) -> None:
    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, _table_row_in_one_array)
    kinds = edit(source, out, "Cups", "Cups for the shop in the port", reflow=False)
    assert "kerning_compressed" in kinds
    normal, line = widths(line_of(source, "Kochi")), line_of(out, "Kochi")
    for g in line[text(line).index("Kochi") :]:
        assert g.x1 - g.x0 == pytest.approx(normal[g.font, g.text], abs=TOLERANCE)


def test_text_already_squeezed_stays_squeezed(tmp_path: Path, out: Path) -> None:
    """A horizontal scale the file sets itself applies to the new word and to what follows."""

    def stream(font: EmbeddedFont) -> str:
        return f"BT /F1 12 Tf 80 Tz 1 0 0 1 40 100 Tm {show(font, SENTENCE)} ET"

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream)
    edit(source, out, "30 days", "120 days", reflow=False)
    assert_flows(line_of(out, "120 days"))
    assert_natural(source, out, "120 days")


def test_an_empty_string_in_an_array_does_not_hide_the_match(tmp_path: Path, out: Path) -> None:
    def stream(font: EmbeddedFont) -> str:
        parts = f"<> -10 <{font.encode('Order ')}> -20 <{font.encode('4521 left')}>"
        return f"BT /F1 12 Tf 1 0 0 1 40 100 Tm [{parts}] TJ ET"

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream)
    edit(source, out, "4521", "78", reflow=False)
    assert text(line_of(out, "78")) == "Order 78 left"


# ── Several edits ─────────────────────────────────────────────────────


def test_chrome_replace_all_on_one_line(tmp_path: Path, out: Path) -> None:
    def stream(font: EmbeddedFont) -> str:
        line = "8 cups, 8 plates and 8 boxes."
        return (
            "0.24 0 0 -0.24 0 200 cm q 3.125 0 0 3.125 0 0 cm "
            f"BT /F1 16 Tf 1 0 0 -1 53.3333 133.3333 Tm {show_per_glyph(font, line, 16)} ET Q"
        )

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream)
    results = replace_all(str(source), "8", "120", str(out))
    assert [r.success for r in results] == [True] * 3
    line = line_of(out, "120")
    assert text(line) == "120 cups, 120 plates and 120 boxes."
    assert_flows(line)


def test_chrome_batch_edits_on_one_line(out: Path) -> None:
    results = batch_replace(
        str(CHROME), [Edit("Payment", "The payment"), Edit("30 days", "120 days")], str(out)
    )
    assert [r.success for r in results] == [True, True]
    line = line_of(out, "120 days")
    assert text(line) == "The payment is due within 120 days of delivery."
    shifted = [g.x0 for g in line[len("The payment") :]]
    before = [g.x0 for g in line_of(CHROME, "30 days")[len("Payment") :]]
    gaps = [b - a for a, b in zip(before[:16], shifted[:16], strict=True)]
    assert max(gaps) - min(gaps) < TOLERANCE  # " is due within " moved as one
    behind = [b - a for a, b in zip(before[-14:], shifted[-14:], strict=True)]
    assert max(behind) - min(behind) < TOLERANCE  # " of delivery." too, and further
    digit = line[text(line).index("1")]
    assert behind[0] - gaps[0] == pytest.approx(digit.x1 - digit.x0, abs=TOLERANCE)


@pytest.mark.parametrize("verb", ["batch", "all"])
def test_an_edit_made_before_a_rewrap_is_not_lost(tmp_path: Path, out: Path, verb: str) -> None:
    """The page is re-read after a re-wrap; edits already made on it must be in it."""

    def stream(font: EmbeddedFont) -> str:
        first = "The total is 80 rupees for the cups."
        return (
            f"BT /F1 12 Tf 1 0 0 1 40 180 Tm {show(font, first)} ET "
            f"BT /F1 12 Tf 1 0 0 1 40 60 Tm {show(font, 'Send 80 in May please.')} ET"
        )

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream)
    if verb == "batch":
        long = "one hundred and twenty rupees and no more"
        edits = [Edit("80 rupees", long), Edit("May", "Jun")]
        assert all(r.success for r in batch_replace(str(source), edits, str(out)))
        assert "Send 80 in Jun please." in text(glyphs(out))
        assert "twenty" in text(glyphs(out))
    else:
        long = "one hundred and twenty thousand"
        assert all(r.success for r in replace_all(str(source), "80", long, str(out)))
        assert text(glyphs(out)).count("twenty") == 2


# ── Re-wrapping ───────────────────────────────────────────────────────


def test_a_scaled_page_is_not_rewrapped_into_the_wrong_place(tmp_path: Path, out: Path) -> None:
    """Re-wrap writes page coordinates; under a scaled page they mean another place."""

    def stream(font: EmbeddedFont) -> str:
        return (
            "q 0.5 0 0 0.5 0 0 cm BT /F1 24 Tf 1 0 0 1 80 200 Tm "
            f"{show(font, 'Payment is due within 30 days of')} "
            f"0 -40 Td {show(font, 'delivery of the last box.')} ET Q"
        )

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream)
    assert edit(source, out, "30 days", "one hundred days", reflow=True) == []
    line = line_of(out, "one hundred days")
    assert (line[0].x0, line[0].y) == pytest.approx((40, 100), abs=TOLERANCE)
    assert_flows(line)
    unchanged_except(source, out, "30 days")


# ── A full line, on a page Chrome printed ─────────────────────────────

PARAGRAPH = (
    "The boxes leave the workshop on Monday and reach the port two days later, where the "
    "agent checks the seal, signs the paper and loads them on the ship."
)


def lines_of(path: Path | str) -> list[list[Glyph]]:
    """The lines of text on the page, top to bottom."""
    by_y: dict[float, list[Glyph]] = {}
    for g in glyphs(path):
        by_y.setdefault(round(g.y, 1), []).append(g)
    return [by_y[y] for y in sorted(by_y, reverse=True)]


def rows(path: Path | str) -> list[str]:
    """The same as text. A gap reads as a space: where a line used to end there is no
    space glyph in the file, only the way to the next line. A hole reads as a column."""
    result: list[str] = []
    for line in lines_of(path):
        read = line[0].text
        for left, right in zip(line, line[1:], strict=False):
            gap = right.x0 - left.x1
            assert gap > -2.0, f"overlap of {-gap:.1f}pt in {text(line)!r}"
            if gap > 5.0:
                read += " | "
            elif gap > 2.0 and " " not in (left.text, right.text):
                read += " "
            read += right.text
        result.append(read.strip())
    return result


def test_chrome_a_full_line_wraps_into_the_next(out: Path) -> None:
    kinds = edit(CHROME, out, "Monday and", "Monday morning and")
    assert kinds == []
    before, after = rows(CHROME), rows(out)
    assert after[:-3] == before[:-3]
    assert " ".join(after[-3:]) == PARAGRAPH.replace("Monday and", "Monday morning and")
    assert after[-3].endswith("Monday morning and")  # where Chrome breaks it too
    assert_natural(CHROME, out, "Monday morning and")
    left = lines_of(CHROME)[-1][0].x0
    for line in lines_of(out)[-3:]:
        assert line[0].x0 == pytest.approx(left, abs=0.5)
        assert line[-1].x1 < 425.04 - left + 0.5


def test_chrome_rewrap_can_be_turned_off(out: Path) -> None:
    kinds = edit(CHROME, out, "Monday and", "Monday morning and", reflow=False)
    assert kinds == ["kerning_compressed"]
    assert len(rows(out)) == len(rows(CHROME))
    unchanged_except(CHROME, out, "Monday and")


def _paragraph(lines: list[str], *, below: str = "", rule: bool = False) -> object:
    """A paragraph as Chrome writes it, 16 units with a 24 unit leading (12 and 18 pt)."""

    def stream(font: EmbeddedFont) -> str:
        ops = ["0.24 0 0 -0.24 0 200 cm q 3.125 0 0 3.125 0 0 cm"]
        for n, words in enumerate([*lines, *([below] if below else [])]):
            y = 60 + 24 * n
            ops.append(f"BT /F1 16 Tf 1 0 0 -1 53.3333 {y} Tm")
            ops.append(show_per_glyph(font, words, 16) + " ET")
        return " ".join([*ops, "Q"])

    return stream


NARROW = (370.0, 200.0)  # a page on which the lines of FULL and FLOW are full: 40 to 330
FULL = [
    "The boxes leave the workshop on Monday and",
    "reach the port of Kochi two days later, where",
    "the agent signs for them.",
]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Monday", "Monday morning"),
        ("The boxes", "The seven large boxes"),
        ("workshop on Monday and", "warehouse by the river early on Monday and"),
        ("Kochi", "Thiruvananthapuram"),
        ("and\nreach", "and then slowly reach"),  # the match itself runs over the line end
        ("agent signs for them", "agent signs for them and sends the paper home by post"),
    ],
)
def test_words_flow_from_line_to_line(tmp_path: Path, out: Path, old: str, new: str) -> None:
    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, _paragraph(FULL), size=NARROW)  # type: ignore[arg-type]
    assert edit(source, out, old, new) == []
    after = rows(out)
    assert " ".join(after) == "\n".join(FULL).replace(old, new).replace("\n", " ")
    for line in lines_of(out):
        assert line[0].x0 == pytest.approx(40, abs=TOLERANCE)
        assert max(g.x1 for g in line if g.text != " ") <= 330 + TOLERANCE
    ys = [line[0].y for line in lines_of(out)]
    for upper, lower in zip(ys, ys[1:], strict=False):
        assert upper - lower == pytest.approx(18, abs=TOLERANCE)


@pytest.mark.parametrize("matrix", ["1 0 0 1 0 0", "0.5 0 0 0.5 0 0"])
def test_colours_and_line_distance_survive_a_full_line(
    tmp_path: Path, out: Path, matrix: str
) -> None:
    """A page without a scale of its own (reportlab, Word) had its paragraph set anew, in
    one font and colour, and in a Word file partly on top of the next line."""
    scale = 1 / float(matrix.split()[0])

    def stream(font: EmbeddedFont) -> str:
        ops = [f"q {matrix} cm"]
        for n, words in enumerate(FULL):
            x, y = 40.0, 170 - 17 * n
            for word in words.split():
                colour = "1 0 0 rg" if word in ("Monday", "Kochi") else "0 g"
                at = f"{x * scale:.4f} {y * scale:.4f}"
                ops.append(f"BT {colour} /F1 {12 * scale} Tf 1 0 0 1 {at} Tm {show(font, word)}")
                x += font.advance(word, 12)
                ops.append(f"{show(font, ' ')} ET")
                x += font.advance(" ", 12)
        return " ".join([*ops, "Q"])

    def red(path: Path) -> str:
        return "".join(g.text for g in glyphs(path) if g.colour == (1, 0, 0) and g.text != " ")

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream, size=NARROW)
    assert red(source) == "MondayKochi"
    assert edit(source, out, "workshop", "warehouse by the river") == []
    assert red(out) == "MondayKochi"
    assert " ".join(rows(out)) == " ".join(FULL).replace("workshop", "warehouse by the river")
    ys = [line[0].y for line in lines_of(out)]
    assert [a - b for a, b in zip(ys, ys[1:], strict=False)] == pytest.approx([17] * (len(ys) - 1))


@pytest.mark.parametrize("anew", [False, True])
@pytest.mark.parametrize("which", [0, 1, 2])
def test_of_equal_words_the_chosen_one_is_replaced(
    tmp_path: Path, out: Path, monkeypatch: pytest.MonkeyPatch, which: int, anew: bool
) -> None:
    """On a plain page the first "agent" of the paragraph was replaced, whichever was meant."""
    if anew:  # by ``reflow_paragraph``, which did it
        monkeypatch.setattr("pdf_edit_engine.surgeon.can_carry_over", lambda *args: False)
        monkeypatch.setattr("pdf_edit_engine.placement.rewrap", lambda *args, **kw: None)
    words = [
        "The agent leaves the workshop on Monday and",
        "meets the agent of the port in Kochi, where",
        "the agent signs for them and sends it home.",
    ]

    def stream(font: EmbeddedFont) -> str:
        lines = [*enumerate(words), *([] if anew else [(3, "Total 480")])]
        return " ".join(
            f"BT /F1 12 Tf 1 0 0 1 40 {170 - 15 * n} Tm {show(font, w)} ET" for n, w in lines
        )

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream, size=NARROW)
    result = replace(str(source), find(str(source), "agent")[which], "careful agent", str(out))
    assert result.success
    before, _, after = " ".join(words).partition("agent")
    for _ in range(which):
        head, _, after = after.partition("agent")
        before += "agent" + head
    below = [] if anew else ["Total 480"]
    assert " ".join(rows(out)) == " ".join([f"{before}careful agent{after}", *below])
    assert result.fidelity_report.reflow_applied or not anew
    if anew:
        return
    assert rows(out)[-1] == "Total 480"
    assert lines_of(out)[-1][0].y == pytest.approx(lines_of(source)[-1][0].y, abs=TOLERANCE)


def test_an_underline_on_a_plain_page_moves_with_its_word(tmp_path: Path, out: Path) -> None:
    """Each line is one piece of text, so it could be set anew. The rule would stay behind."""

    def stream(font: EmbeddedFont) -> str:
        ops = [
            f"BT /F1 12 Tf 1 0 0 1 40 {170 - 15 * n} Tm {show(font, words)} ET"
            for n, words in enumerate(FULL)
        ]
        left = 40 + font.advance("reach the port of ", 12)
        return " ".join([*ops, f"{left:.3f} 153 {font.advance('Kochi', 12):.3f} 0.8 re f"])

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream, size=NARROW)
    assert edit(source, out, "workshop", "warehouse by the river") == []
    word = span(line_of(out, "Kochi"), "Kochi")
    rects = [r for page in extract_pages(str(out)) for r in page if isinstance(r, LTRect)]
    assert [(r.x0, r.x1) for r in rects] == [pytest.approx(word, abs=0.1)]
    assert rects[0].y0 == pytest.approx(line_of(out, "Kochi")[0].y - 2, abs=TOLERANCE)


def test_a_picture_behind_a_word_keeps_its_frame(tmp_path: Path, out: Path) -> None:
    """Its clip must not move: the picture does not, and would be cut off."""
    source = tmp_path / "in.pdf"

    def page(font: EmbeddedFont) -> str:
        left = 30 + font.advance("Hello ", 12)
        width = font.advance("brave", 12)
        frame = f"{left + 1:.2f} 98 {width - 2:.2f} 11 re W n"  # it crops the picture
        picture = f"{width:.2f} 0 0 13 {left:.2f} 97 cm BI /W 1 /H 1 /BPC 8 /CS /G ID x EI"
        line = f"BT /F1 12 Tf 30 100 Td {show(font, 'Hello brave world')} ET"
        return f"q {frame} q {picture} Q Q {line}"

    build_placed_text_pdf(source, page)

    def frames(path: Path) -> list[list[float]]:
        with pikepdf.open(path) as pdf:
            ops = pikepdf.parse_content_stream(pdf.pages[0])
            return [[float(v) for v in o.operands] for o in ops if str(o.operator) == "re"]

    edit(source, out, "brave", "courageous")
    assert len(frames(source)) == 1
    assert frames(out) == frames(source)


@pytest.mark.parametrize("below", ["Total", ""])
def test_a_line_in_several_pieces_is_not_set_anew(tmp_path: Path, out: Path, below: str) -> None:
    """Without room for a new line the paragraph used to be set anew all the same, in one
    font and onto the line below. That is only for lines that are one piece of text."""

    def stream(font: EmbeddedFont) -> str:
        ops = [] if below else ["40 129 320 0.5 re f"]  # a rule right under the last line
        lines = [*FULL[:2], "the agent signs for them and sends it home.", below]
        for n, words in enumerate(line for line in lines if line):
            y, wide = 170 - 15 * n, font.advance(words, 12)
            ops.append(f"BT /F1 12 Tf 1 0 0 1 40 {y} Tm {show(font, words)} ET")
            ops.append(f"BT /F1 12 Tf 1 0 0 1 {40 + wide:.3f} {y} Tm {show(font, ' ')} ET")
        return " ".join(ops)

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream)
    kinds = edit(source, out, "signs for them", "signs for all of them there and then")
    assert kinds == ["kerning_compressed"]
    assert len(rows(out)) == len(rows(source))
    unchanged_except(source, out, "signs for them")


def test_a_short_word_alone_on_the_last_line_is_reported(tmp_path: Path, out: Path) -> None:
    source = tmp_path / "in.pdf"
    lines = [FULL[0], "reach the port of Kochi two days later, how it is"]
    build_placed_text_pdf(source, _paragraph(lines), size=NARROW)  # type: ignore[arg-type]
    assert edit(source, out, "Kochi", "Kochi by") == ["line_break_quality_degraded"]
    assert rows(out)[-1] == "is"


def test_no_new_line_where_there_is_no_room_for_one(tmp_path: Path, out: Path) -> None:
    """The last line is full and other text stands right below: squeeze, and say so."""
    lines = [*FULL[:2], "the agent signs for them and sends it home."]
    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, _paragraph(lines, below="Total"))  # type: ignore[arg-type]
    kinds = edit(source, out, "signs for them", "signs for all of them there and then")
    assert kinds == ["kerning_compressed"]
    assert rows(out)[-1] == "Total"
    assert len(rows(out)) == 4
    unchanged_except(source, out, "signs for them")


def test_short_lines_of_an_address_do_not_flow_together(tmp_path: Path, out: Path) -> None:
    source = tmp_path / "in.pdf"
    address = ["Anna Jacob", "Marine Drive 42", "Kochi 682031"]
    build_placed_text_pdf(source, _paragraph(address))  # type: ignore[arg-type]
    edit(source, out, "Marine Drive 42", "The old lighthouse, Marine Drive 42")
    assert rows(out) == ["Anna Jacob", "The old lighthouse, Marine Drive 42", "Kochi 682031"]


def test_an_edited_chrome_page_is_the_page_chrome_would_have_printed(tmp_path: Path) -> None:
    """``chrome_order_edited.pdf`` is the same page printed by Chrome with the new words.

    The table is left out: Chrome sizes its columns by their content.
    """
    current = CHROME
    for n, (old, new) in enumerate(
        [
            ("30 days", "120 days"),
            ("4,500 rupees", "500 rupees"),
            ("Write", "Write on Monday"),
            ("Monday and", "Monday morning and"),
        ]
    ):
        edited = tmp_path / f"{n}.pdf"
        assert edit(current, edited, old, new) == []
        current = edited
    printed = lines_of(CHROME.with_name("chrome_order_edited.pdf"))
    ours = lines_of(current)
    assert len(ours) == len(printed)
    for a, b in zip(ours, printed, strict=True):
        if "|" in rows(current)[ours.index(a)]:
            continue
        a, b = ([g for g in line if g.text != " "] for line in (a, b))
        assert text(a) == text(b)
        for mine, chromes in zip(a, b, strict=True):
            # Half a point: Chrome also kerns between the new word and its neighbour.
            assert (mine.x0, mine.y) == pytest.approx((chromes.x0, chromes.y), abs=0.51)


# ── What is a paragraph, and what is not ──────────────────────────────

LISTS = {
    "plain": [
        "Led the design of the new billing system for all of our shops",
        "Built a search service that answers in twenty milliseconds",
        "Every parcel carries a label with the name of the buyer",
    ],
    "numbered": [
        "1. led the design of the new billing system for all",
        "2. built a search service that answers in 20 ms now",
        "3. wrote the guide that new people read on day one",
    ],
    "dashes": [
        "- led the design of the new billing system for all",
        "- built a search service that answers in 20 ms now",
        "- wrote the guide that new people read on day one",
    ],
}


def _stacked(lines: list[str], *more: tuple[str, float, float, str]) -> object:
    return _placed([(t, 40.0, 170.0 - 15 * n, "left") for n, t in enumerate(lines)] + [*more])


def _snug(path: Path, lines: list[str]) -> None:
    """The lines on a page just wide enough for them, so that a longer one has to give."""
    page = _stacked(lines)
    font = build_placed_text_pdf(path, page)  # type: ignore[arg-type]
    wide = max(font.advance(line, 12) for line in lines)
    build_placed_text_pdf(path, page, size=(wide + 81, 200))  # type: ignore[arg-type]


@pytest.mark.parametrize("room", [True, False])
@pytest.mark.parametrize("kind", list(LISTS))
def test_the_points_of_a_list_do_not_run_together(
    tmp_path: Path, out: Path, kind: str, room: bool
) -> None:
    source = tmp_path / "in.pdf"
    if room:
        build_placed_text_pdf(source, _stacked(LISTS[kind]), size=(420, 200))  # type: ignore[arg-type]
    else:
        _snug(source, LISTS[kind])
    edit(source, out, "billing", "billing and payment")
    assert rows(out) == [w.replace("billing", "billing and payment") for w in LISTS[kind]]
    unchanged_except(source, out, "billing")


def test_a_point_of_two_lines_ends_at_the_next_number(tmp_path: Path, out: Path) -> None:
    """Its first line proves how wide the column is, and its second one is full as well."""
    source = tmp_path / "in.pdf"
    lines = [
        "1. led the design of the billing system for all of the",
        "company and of its many partners in the whole world",
        "2. built a search service that answers in 20 ms",
        "3. wrote the guide that new people read",
    ]
    _snug(source, lines)
    edit(source, out, "billing", "new billing")
    after = rows(out)
    assert after[2:] == lines[2:]
    assert " ".join(after[:2]) == " ".join(lines[:2]).replace("billing", "new billing")


@pytest.mark.parametrize("marker", ["dot", "drawn"])
def test_a_marker_beside_the_line_starts_a_new_point(
    tmp_path: Path, out: Path, marker: str
) -> None:
    lines = [words[3:] for words in LISTS["numbered"]]

    def stream(font: EmbeddedFont) -> str:
        ops = [_placed([(t, 40.0, 170.0 - 15 * n, "left") for n, t in enumerate(lines)])(font)]  # type: ignore[operator]
        for n in range(3):
            y = 170 - 15 * n
            dot = f"BT /F1 12 Tf 1 0 0 1 24 {y} Tm {show(font, '.')} ET"
            ops.append(dot if marker == "dot" else f"25 {y + 3} 4 4 re f")
        return " ".join(ops)

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream, size=(380, 200))
    edit(source, out, "billing", "billing and payment")
    unchanged_except(source, out, "billing")


ARTICLES = [
    ("porcelain cup with a lid, blue, box of six", "12", "480"),
    ("porcelain plate, large and white, box of ten", "7", "350"),
    ("porcelain bowl, small and green, box of four", "9", "99"),
]


def _invoice(articles: list[tuple[str, str, str]]) -> object:
    items, y = [], 191.0
    for name, pieces, price in articles:
        y -= 21 if pieces else 15  # the second line of a cell stands closer
        items.append((name, 40.0, y, "left"))
        if pieces:
            items += [(pieces, 350.0, y, "right"), (price, 400.0, y, "right")]
    return _placed(items)


@pytest.mark.parametrize("new", ["tea cup", "large breakfast cup"])
def test_the_articles_of_an_invoice_do_not_run_together(
    tmp_path: Path, out: Path, new: str
) -> None:
    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, _invoice(ARTICLES), size=(440, 200))  # type: ignore[arg-type]
    edit(source, out, "cup", new)
    unchanged_except(source, out, "cup")
    line = line_of(out, new)
    assert text(line) == ARTICLES[0][0].replace("cup", new) + "12480"
    assert [g.x1 for g in line if g.text in "20"][-2:] == pytest.approx([350, 400], abs=60)
    assert span(line, "480")[1] == pytest.approx(400, abs=TOLERANCE)


def test_a_name_that_runs_over_two_lines_of_its_cell_does(tmp_path: Path, out: Path) -> None:
    """The second line of the cell has nothing beside it, so it belongs to the first."""
    source = tmp_path / "in.pdf"
    articles = [ARTICLES[1], ARTICLES[0], ("and straw to keep it safe", "", ""), ARTICLES[2]]
    build_placed_text_pdf(source, _invoice(articles), size=(440, 200))  # type: ignore[arg-type]
    assert edit(source, out, "cup", "breakfast cup") == []
    before, after = ([text(line) for line in lines_of(p)] for p in (source, out))
    assert "".join(after[1:3]).replace("12480", "").replace(" ", "") == (
        "porcelain breakfast cup with a lid, blue, box of six and straw to keep it safe"
    ).replace(" ", "")
    assert [after[0], after[3]] == [before[0], before[3]]


LEFT = [
    "The boxes leave the workshop",
    "on Monday and reach the port",
    "two days later. There the",
    "agent signs for them.",
]
RIGHT = [
    "Every parcel carries a label",
    "with the name of the buyer",
    "and its weight. So nobody",
    "opens it on the way.",
]


def test_two_columns_of_text_wrap_each_in_its_own(tmp_path: Path, out: Path) -> None:
    source = tmp_path / "in.pdf"
    items = [(t, 40.0, 170.0 - 15 * n, "left") for n, t in enumerate(LEFT)]
    items += [(t, 250.0, 170.0 - 15 * n, "left") for n, t in enumerate(RIGHT)]
    build_placed_text_pdf(source, _placed(items), size=(480, 200))  # type: ignore[arg-type]
    assert edit(source, out, "Monday", "Monday morning") == []
    left = [[g for g in line if g.x0 < 249] for line in lines_of(out)]
    right = [[g for g in line if g.x0 > 249] for line in lines_of(out)]
    assert [text(line) for line in right if line] == RIGHT
    assert max(line[-1].x1 for line in left) < 240
    flowed = "".join(text(line) for line in left).replace(" ", "")
    assert flowed == "".join(LEFT).replace("Monday", "Monday morning").replace(" ", "")


SETTINGS = [
    ("maximum number of retries", "how often the client tries again"),
    ("size of the connection pool", "open connections kept for later"),
    ("log file", "where all messages are written"),
    ("level", "which messages go to the log file"),
]


@pytest.mark.parametrize("rules", [True, False])
def test_the_rows_of_a_table_with_wide_cells_do_not_run_together(
    tmp_path: Path, out: Path, rules: bool
) -> None:
    """Two columns of small letters, as wide as text. The widest cell fills its column."""

    def stream(font: EmbeddedFont) -> str:
        wide = max(font.advance(name, 12) for name, _ in SETTINGS)
        items, ops = [], []
        for n, (name, meaning) in enumerate(SETTINGS):
            y = 170.0 - 15 * n
            items += [(name, 40.0, y, "left"), (meaning, 40 + wide + 12, y, "left")]
            ops.append(f"36 {y - 4.2} 400 0.5 re f" if rules else "")
        return " ".join([_placed(items)(font), *ops])  # type: ignore[operator]

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream, size=(480, 200))
    edit(source, out, "connection pool", "shared connection pool")
    assert "size of the shared connection pool" in text(line_of(out, "shared"))
    unchanged_except(source, out, "connection pool")


@pytest.mark.parametrize("below", ["and the paper goes home by post", "and Total"])
def test_a_rule_between_two_lines_parts_them(tmp_path: Path, out: Path, below: str) -> None:
    source = tmp_path / "in.pdf"
    lines = [(FLOW[0], 0.0, 12.0), (below, 15.0, 12.0)]
    build_placed_text_pdf(source, _lines(lines, "38 174.6 330 0.5 re f"), size=NARROW)  # type: ignore[arg-type]
    edit(source, out, "Monday", "Monday morning")
    assert rows(out)[1] == below


MENU = [
    "roasted pumpkin soup with ginger and cream",
    "grilled aubergine with tahini and fresh mint",
    "slow cooked lamb with apricots and almonds",
    "baked figs with honey and salted pistachio",
    "warm bread with olive oil and rice crackers",
]


@pytest.mark.parametrize("verb", ["replace", "replace_all"])
def test_a_menu_in_small_letters_is_not_a_paragraph(tmp_path: Path, out: Path, verb: str) -> None:
    """Five lines of nearly the same length say nothing about where a column ends."""
    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, _stacked(MENU), size=(595, 200))  # type: ignore[arg-type]
    if verb == "replace":
        assert edit(source, out, "pumpkin", "sweet pumpkin") == []
    else:
        assert all(
            r.success for r in replace_all(str(source), "pumpkin", "sweet pumpkin", str(out))
        )
    assert rows(out) == [line.replace("pumpkin", "sweet pumpkin") for line in MENU]


def test_lines_of_equal_length_are_not_justified_by_that(tmp_path: Path, out: Path) -> None:
    """The same words in another order, so the lines end at the same place. Justified lines
    differ in the width of their spaces."""
    source = tmp_path / "in.pdf"
    lines = [
        "warm bread with roasted pumpkin and honey",
        "roasted pumpkin with warm bread and honey",
        "honey and pumpkin with warm roasted bread",
        "pumpkin and roasted bread with warm honey",
    ]
    build_placed_text_pdf(source, _stacked(lines), size=(595, 200))  # type: ignore[arg-type]
    edit(source, out, "pumpkin", "sweet pumpkin")
    assert rows(out) == [lines[0].replace("pumpkin", "sweet pumpkin"), *lines[1:]]


def test_text_from_right_to_left_keeps_its_lines(tmp_path: Path, out: Path) -> None:
    """The glyphs stand in the order they are seen in, so such a line ends on its left.
    Carried over from the right end, the first words of the line went astray."""
    plain, source = tmp_path / "plain.pdf", tmp_path / "in.pdf"
    lines = [
        "yadnoM no pohskrow eht evael sexob eht",
        "retal syad owt trop eht hcaer yeht dna",
        "repap eht sngis tnega nwo ruo ereht",
        "retal kaerb ro kael yam taht sexob on",
    ]

    def stream(font: EmbeddedFont) -> str:
        ops = []
        for n, words in enumerate(line.split() for line in lines):
            wide = sum(font.advance(w, 12) for w in words)
            gap = (250 - wide) / (len(words) - 1)
            at = 360 - wide - gap * (len(words) - 1)
            for word in words:
                place = f"{2 * at:.3f} {340 - 30 * n}"
                ops.append(f"BT /F1 24 Tf 1 0 0 1 {place} Tm {show(font, word)} ET")
                at += font.advance(word, 12) + gap
        return f"q 0.5 0 0 0.5 0 0 cm {' '.join(ops)} Q"

    build_placed_text_pdf(plain, stream)
    with pikepdf.open(plain) as pdf:
        type0 = pdf.pages[0]["/Resources"]["/Font"]["/F1"]
        table = type0["/ToUnicode"].read_bytes().decode("latin-1")
        for n, letter in enumerate("abcdefghijklmnopqrstuvwxyz"):  # as Hebrew ones
            table = table.replace(f"<{ord(letter):04X}>\n", f"<{0x5D0 + n:04X}>\n")
        type0["/ToUnicode"] = pdf.make_stream(table.encode("latin-1"))
        pdf.save(source)
    before = [text(line) for line in lines_of(source)]
    boxes = before[0][-8:-3]
    assert edit(source, out, boxes, f"{boxes} {before[0][:6]}") == []
    assert [text(line) for line in lines_of(out)][1:] == before[1:]
    assert line_of(out, boxes)[-1].x1 == pytest.approx(360, abs=TOLERANCE)  # where it starts


def test_a_line_with_a_word_from_right_to_left_is_not_carried_over(
    tmp_path: Path, out: Path
) -> None:
    """Which end of the Hebrew word comes first depends on where the line breaks."""
    plain, source = tmp_path / "plain.pdf", tmp_path / "in.pdf"
    build_placed_text_pdf(plain, _paragraph(FULL), size=NARROW)  # type: ignore[arg-type]
    with pikepdf.open(plain) as pdf:
        type0 = pdf.pages[0]["/Resources"]["/Font"]["/F1"]
        table = type0["/ToUnicode"].read_bytes().decode("latin-1")
        for n, letter in enumerate("bx"):  # both in "boxes"
            table = table.replace(f"<{ord(letter):04X}>\n", f"<{0x5D0 + n:04X}>\n")
        type0["/ToUnicode"] = pdf.make_stream(table.encode("latin-1"))
        pdf.save(source)
    assert edit(plain, out, "Monday", "Monday morning") == []
    assert len({*rows(out)[1:]} & {*FULL[1:]}) < 2  # the same page without Hebrew is
    edit(source, out, "Monday", "Monday morning")
    assert rows(out)[1:] == FULL[1:]


def test_empty_cells_do_not_make_a_sentence_of_the_row(tmp_path: Path, out: Path) -> None:
    """A table without padding whose rows have not all the same cells."""
    source = tmp_path / "in.pdf"
    stock = [
        ("Cotton towels, white", "Kochi", "1,200"),
        ("Porcelain cups", "", "80"),
        ("Plates", "Pune", ""),
        ("", "Agra", "7"),
    ]

    def stream(font: EmbeddedFont) -> str:
        x, items = 40.0, []
        for k, align in enumerate(("left", "center", "right")):
            wide = max(font.advance(row[k], 12) for row in stock)
            edge = x + {"left": 0.0, "center": wide / 2, "right": wide}[align]
            items += [
                (row[k], edge, 160.0 - 16 * n, align) for n, row in enumerate(stock) if row[k]
            ]
            x += wide + 3
        return _placed(items)(font)  # type: ignore[operator]

    build_placed_text_pdf(source, stream)
    for old, new in (("towels, white", "towels"), ("white", "white or blue"), ("Kochi", "Goa")):
        edit(source, out, old, new)
        for cell in (c for c in stock[0] if old not in c):
            now, was = (span(line_of(p, cell), cell) for p in (out, source))
            assert now == pytest.approx(was, abs=TOLERANCE)


@pytest.mark.parametrize("verb", ["replace_all", "batch_replace"])
def test_a_short_last_line_is_remembered(tmp_path: Path, out: Path, verb: str) -> None:
    """The last line is edited first and becomes a full one. It still ends a paragraph."""
    source = tmp_path / "in.pdf"
    lines = [
        "the seller sends the goods by road on the day",
        "of the order. They reach the port of Kochi and",
        "the seller pays in port",
        "Payment: half with the order",
    ]
    build_placed_text_pdf(source, _stacked(lines))  # type: ignore[arg-type]
    if verb == "replace_all":
        results = replace_all(str(source), "seller", "seller Clay Works Kochi", str(out))
    else:
        edits = [Edit("pays", "Clay Works Kochi pays"), Edit("sends", "Clay Works Kochi sends")]
        results = batch_replace(str(source), edits, str(out))
    assert all(r.success for r in results)
    assert rows(out)[-1] == lines[-1]


@pytest.mark.parametrize(
    ("old", "new", "edges"),
    [
        ("Payment 104", "Payment 105", {"Payment": 40.0, "105": 380.0}),
        ("Payment 104", "Payments 104", {"Payments": 40.0, "104": 380.0}),
        ("Payment 104", "Money 1040", {"Money": 40.0, "1040": 380.0}),
    ],
)
def test_a_match_across_columns_leaves_each_word_in_its_column(
    tmp_path: Path, out: Path, old: str, new: str, edges: dict[str, float]
) -> None:
    source = tmp_path / "in.pdf"
    contents = [("Payment", "104"), ("Delivery", "87"), ("Terms", "9")]
    items = [(t, 40.0, 160.0 - 20 * n, "left") for n, (t, _) in enumerate(contents)]
    items += [(p, 380.0, 160.0 - 20 * n, "right") for n, (_, p) in enumerate(contents)]
    build_placed_text_pdf(source, _placed(items), size=(420, 200))  # type: ignore[arg-type]
    edit(source, out, old, new)
    first, second = new.split()
    line = line_of(out, first)
    assert text(line) == first + second
    assert span(line, first)[0] == pytest.approx(edges[first], abs=TOLERANCE)
    assert span(line, second)[1] == pytest.approx(edges[second], abs=TOLERANCE)
    assert_natural(source, out, first)
    unchanged_except(source, out, "Payment")


def test_words_for_two_columns_are_not_guessed(tmp_path: Path, out: Path) -> None:
    source = tmp_path / "in.pdf"
    items = [("Payment", 40.0, 160.0, "left"), ("104", 380.0, 160.0, "right")]
    build_placed_text_pdf(source, _placed(items), size=(420, 200))  # type: ignore[arg-type]
    for new in ("Settled", "Money for all of the parts"):
        result = replace(str(source), find(str(source), "Payment 104")[0], new, str(out))
        assert not result.success
        assert "column" in result.warnings[0]
        assert not out.exists()


def test_words_without_space_glyphs_make_way_for_one_word(tmp_path: Path, out: Path) -> None:
    """The space in "Monday and" is only a distance. It stayed, inside the new word."""

    def stream(font: EmbeddedFont) -> str:
        ops, x = [], 40.0
        for word in ["The", "boxes", "leave", "on", "Monday", "and", "reach", "us"]:
            ops.append(f"BT /F1 24 Tf 1 0 0 1 {2 * x:.3f} 200 Tm {show(font, word)} ET")
            x += font.advance(word + " ", 12)
        return f"q 0.5 0 0 0.5 0 0 cm {' '.join(ops)} Q"

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream)
    edit(source, out, "Monday and", "Wednesday")
    assert rows(out) == ["The boxes leave on Wednesday reach us"]


TIGHT = [
    ("1001", "Tea cups", "Kochi", "7"),
    ("1002", "Plates", "Pune", "12"),
    ("1003", "Bowls", "Agra", "9"),
]


@pytest.mark.parametrize("align", ["left", "right"])
def test_narrow_gaps_between_columns_are_gaps(tmp_path: Path, out: Path, align: str) -> None:
    """A table without padding (plain HTML) has its columns 3 points apart."""
    source = tmp_path / "in.pdf"

    def stream(font: EmbeddedFont) -> str:
        items, x = [], 40.0
        for column in zip(*TIGHT, strict=True):
            wide = max(font.advance(cell, 12) for cell in column)
            edge = x if align == "left" else x + wide
            items += [(cell, edge, 160.0 - 16 * n, align) for n, cell in enumerate(column)]
            x += wide + 3
        return _placed(items)(font)  # type: ignore[operator]

    build_placed_text_pdf(source, stream)
    for old, new in (("1002", "15"), ("Plates", "Mugs"), ("Pune", "Goa")):
        edit(source, out, old, new)
        before, after = line_of(source, old), line_of(out, new)
        assert text(after) == text(before).replace(old, new)
        for cell in TIGHT[1]:
            if cell != old:
                assert span(after, cell) == pytest.approx(span(before, cell), abs=TOLERANCE)


# ── Where a paragraph ends ────────────────────────────────────────────

FLOW = [
    "the boxes leave the workshop on Monday and",
    "reach the port of Kochi two days later, where",
    "the agent signs for them.",
]


def _lines(items: list[tuple[str, float, float]], *extra: str) -> object:
    """Lines at x = 40: words, distance to the line above, size."""

    def stream(font: EmbeddedFont) -> str:
        ops, y = [], 180.0
        for words, step, size in items:
            y -= step
            ops.append(f"BT /F1 {2 * size} Tf 1 0 0 1 80 {2 * y} Tm {show(font, words)} ET")
        return f"q 0.5 0 0 0.5 0 0 cm {' '.join(ops)} Q {' '.join(extra)}"

    return stream


@pytest.mark.parametrize(
    "below",
    [
        ("which is set smaller than the rest of this page", 15.0, 9.0),
        ("which stands further away from all of the others", 23.0, 12.0),
    ],
)
def test_a_paragraph_ends_where_the_setting_changes(
    tmp_path: Path, out: Path, below: tuple[str, float, float]
) -> None:
    """The line below starts with a small letter, but in another size or further away."""
    source = tmp_path / "in.pdf"
    full = "the agent signs for them and sends the paper"
    lines = [(FLOW[0], 0.0, 12.0), (FLOW[1], 15.0, 12.0), (full, 15.0, 12.0), below]
    build_placed_text_pdf(source, _lines(lines), size=NARROW)  # type: ignore[arg-type]
    for old, new in (("agent", "Kochi agent"), ("Monday", "Monday morning")):
        edit(source, out, old, new)
        assert rows(out)[-1] == below[0]
        assert line_of(out, "which")[0].y == pytest.approx(line_of(source, "which")[0].y)
        assert line_of(out, "which")[0].x0 == pytest.approx(40, abs=TOLERANCE)


def test_a_hanging_indent_is_kept(tmp_path: Path, out: Path) -> None:
    source = tmp_path / "in.pdf"
    lines = [
        ("4. the boxes leave the workshop on Monday and", 40.0, 170.0, "left"),
        ("reach the port of Kochi two days later, and", 55.0, 155.0, "left"),
        ("the agent signs for them.", 55.0, 140.0, "left"),
        ("5. the price stays the same.", 40.0, 125.0, "left"),
    ]
    build_placed_text_pdf(source, _placed(lines), size=(374, 200))  # type: ignore[arg-type]
    for old, new in (("Monday", "Monday morning"), ("Kochi", "Thiruvananthapuram")):
        assert edit(source, out, old, new) == []
        assert " ".join(rows(out)) == " ".join(line[0] for line in lines).replace(old, new)
        assert [line[0].x0 for line in lines_of(out)] == pytest.approx([40, 55, 55, 40], abs=0.05)
        assert max(g.x1 for line in lines_of(out) for g in line if g.text != " ") <= 334.1


def test_a_heading_right_above_says_nothing_about_the_column(tmp_path: Path, out: Path) -> None:
    """It stands further away than the lines below, and it is longer than they are."""
    source = tmp_path / "in.pdf"
    lines = [
        ("How we send the boxes from the workshop to you", 0.0, 12.0),
        ("the boxes leave the workshop on Monday", 22.0, 12.0),
        ("and reach the port of Kochi. Two days later", 15.0, 12.0),
        ("the agent signs for them.", 15.0, 12.0),
    ]
    build_placed_text_pdf(source, _lines(lines))  # type: ignore[arg-type]
    assert edit(source, out, "Monday", "the first Monday") == []
    column = line_of(source, "reach")[-1].x1
    assert line_of(out, "workshop on")[-1].x1 <= column + 6
    assert rows(out)[0] == lines[0][0]


def test_a_single_word_at_the_edge_is_no_column_to_stack_words_in(
    tmp_path: Path, out: Path
) -> None:
    """The spaces of this justified line are as wide as the gap between two columns."""

    def stream(font: EmbeddedFont) -> str:
        ops, words = [], ["while", "the", "port", "office", "waits", "at", "Kochi"]
        gap = (300 - sum(font.advance(w, 12) for w in words)) / (len(words) - 1)
        x = 40.0
        for word in words:
            ops.append(f"BT /F1 24 Tf 1 0 0 1 {2 * x:.3f} 340 Tm {show(font, word)} ET")
            x += font.advance(word, 12) + gap
        assert gap > 0.8 * 12
        return f"q 0.5 0 0 0.5 0 0 cm {' '.join(ops)} Q"

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream, size=(380, 200))
    kinds = edit(source, out, "Kochi", "Pune with two of us")
    assert len(rows(out)) == 1
    assert "kerning_compressed" in kinds


def test_a_line_that_was_ended_on_purpose_ends_the_paragraph(tmp_path: Path, out: Path) -> None:
    """There was room for "and" behind "port", so the writer wanted a new line there."""
    source = tmp_path / "in.pdf"
    words = [FLOW[0], "reach the port", "and wait there until the ship from Rotterdam", "is in"]
    lines = [(w, 15.0 if n else 0.0, 12.0) for n, w in enumerate(words)]
    build_placed_text_pdf(source, _lines(lines))  # type: ignore[arg-type]
    assert edit(source, out, "Monday", "Monday morning") == []
    assert rows(out)[2:] == words[2:]
    assert " ".join(rows(out)[:2]) == " ".join(words[:2]).replace("Monday", "Monday morning")


@pytest.mark.parametrize("obstacle", ["rule", "picture", "page end", "clip", "text"])
def test_no_new_line_onto_something(tmp_path: Path, out: Path, obstacle: str) -> None:
    source = tmp_path / "in.pdf"
    low = 143.0 if obstacle == "page end" else 0.0
    lines = [(w, 15.0 if n else low, 12.0) for n, w in enumerate(LETTER_TO_US)]
    if obstacle == "text":
        lines.append(("Yours, Anna", 15.0, 12.0))
    extra = {"rule": "40 138 300 1 re f", "picture": "q 300 0 0 20 40 124 cm /X1 Do Q"}

    def stream(font: EmbeddedFont) -> str:
        page = _lines(lines, extra.get(obstacle, ""))(font)  # type: ignore[operator]
        return f"q 0 144 400 60 re W n {page} Q" if obstacle == "clip" else page

    build_placed_text_pdf(source, stream)
    if obstacle == "picture":
        with pikepdf.open(source, allow_overwriting_input=True) as pdf:
            picture = pdf.make_stream(b"\x80")
            picture["/Type"], picture["/Subtype"] = pikepdf.Name("/XObject"), pikepdf.Name("/Image")
            picture["/Width"] = picture["/Height"] = 1
            picture["/ColorSpace"], picture["/BitsPerComponent"] = pikepdf.Name("/DeviceGray"), 8
            pdf.pages[0]["/Resources"]["/XObject"] = pikepdf.Dictionary({"/X1": picture})
            pdf.save(source)
    kinds = edit(source, out, "Monday", "Monday morning after breakfast")
    assert "kerning_compressed" in kinds
    assert len(rows(out)) == len(lines)
    unchanged_except(source, out, "Monday")


def test_text_stays_inside_its_clip(tmp_path: Path, out: Path) -> None:
    """Word clips each cell of a table: what runs over the edge cannot be seen."""

    def stream(font: EmbeddedFont) -> str:
        return (
            f"q 35 90 120 25 re W n BT /F1 12 Tf 1 0 0 1 40 100 Tm {show(font, 'Tea cups')} ET Q "
            f"BT /F1 12 Tf 1 0 0 1 40 60 Tm {show(font, 'A line that is as long as the page')} ET"
        )

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream)
    edit(source, out, "Tea cups", "Large tea cups with a lid")
    assert line_of(out, "Large")[-1].x1 <= 155 + TOLERANCE


def test_a_link_is_not_broken_over_two_lines(tmp_path: Path, out: Path) -> None:
    source, plain = tmp_path / "in.pdf", tmp_path / "plain.pdf"
    lines = [(w, 15.0 if n else 0.0, 12.0) for n, w in enumerate(FLOW)]
    build_placed_text_pdf(plain, _lines(lines), size=NARROW)  # type: ignore[arg-type]
    first = line_of(plain, "Monday")
    left, right = span(first, "Monday and")
    with pikepdf.open(plain) as pdf:
        rect = pikepdf.Array([left, 177, right, 190])
        link = pikepdf.Dictionary({"/Subtype": pikepdf.Name("/Link"), "/Rect": rect})
        pdf.pages[0]["/Annots"] = pikepdf.Array([pdf.make_indirect(link)])
        pdf.save(source)
    # Room for "Monday" but not for "and": the link would have to be in two places.
    edit(plain, out, "leave", "will leave")
    assert rows(out)[0].endswith("Monday")
    edit(source, out, "leave", "will leave")
    assert rows(out)[0].endswith("Monday and")
    with pikepdf.open(out) as pdf:
        rect = [float(v) for v in pdf.pages[0]["/Annots"][0]["/Rect"]]
    assert (rect[0], rect[2]) == pytest.approx(span(line_of(out, "Monday"), "Monday and"), abs=0.1)


def test_a_line_distance_set_by_an_edited_line_stays(tmp_path: Path, out: Path) -> None:
    """TD moves to the next line and sets the distance T* uses after it."""

    def stream(font: EmbeddedFont) -> str:
        shows = [show(font, words) for words in FLOW]
        return (
            f"q 0.5 0 0 0.5 0 0 cm BT /F1 24 Tf 80 360 Td {shows[0]} 0 -30 TD {shows[1]} "
            f"T* {shows[2]} 0 -60 Td {show(font, 'Yours, Anna')} T* {show(font, 'Kochi')} ET Q"
        )

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream, size=NARROW)
    # Long enough for "reach" to move two lines down, and "Monday" only one.
    new = "large warehouse on the other side of the river early in the morning"
    assert edit(source, out, "workshop", new) == []
    after = rows(out)
    assert " ".join(after[:-2]) == " ".join(FLOW).replace("workshop", new)
    for words in ("Yours, Anna", "Kochi"):
        assert lines_of(out)[-2 if "," in words else -1][0].y == pytest.approx(
            lines_of(source)[-2 if "," in words else -1][0].y, abs=TOLERANCE
        )


# ── Things in the way ─────────────────────────────────────────────────

LETTER_TO_US = [
    "The boxes leave the workshop on Monday and reach",
    "the port of Kochi two days later, where our agent",
    "signs for them and loads them on the ship to go on.",
]


def _stamp(pdf: pikepdf.Pdf, kind: str) -> None:
    """Something with text of its own right below the letter."""
    form = pdf.make_stream(b"0.2 0.4 0.9 rg 40 120 340 14 re f")
    form["/Type"], form["/Subtype"] = pikepdf.Name("/XObject"), pikepdf.Name("/Form")
    form["/BBox"] = pikepdf.Array([40, 115, 380, 140])  # reaches into the last line, too
    page = pdf.pages[0]
    if kind == "form":
        page["/Resources"]["/XObject"] = pikepdf.Dictionary({"/X1": form})
        page.contents_add(b"/X1 Do")
        return
    note = pikepdf.Dictionary(
        {
            "/Type": pikepdf.Name("/Annot"),
            "/Subtype": pikepdf.Name(f"/{kind}"),
            "/Rect": pikepdf.Array([40, 115, 380, 140]),
            "/AP": pikepdf.Dictionary({"/N": form}),
            "/F": 4,
        }
    )
    page["/Annots"] = pikepdf.Array([pdf.make_indirect(note)])


@pytest.mark.parametrize("kind", ["form", "Stamp", "Widget", "FreeText"])
def test_no_new_line_under_a_stamp(tmp_path: Path, out: Path, kind: str) -> None:
    plain, source = tmp_path / "plain.pdf", tmp_path / "in.pdf"
    build_placed_text_pdf(plain, _stacked(LETTER_TO_US))  # type: ignore[arg-type]
    assert edit(plain, out, "Monday", "Monday morning after breakfast") == []
    assert len(rows(out)) == 4  # where nothing stands in the way
    with pikepdf.open(plain) as pdf:
        _stamp(pdf, kind)
        pdf.save(source)
    assert "kerning_compressed" in edit(source, out, "Monday", "Monday morning after breakfast")
    assert len(rows(out)) == 3


@pytest.mark.parametrize("new", ["two trays", "many more trays", "trays for the whole big house"])
def test_a_longer_text_keeps_away_from_the_next_column(tmp_path: Path, out: Path, new: str) -> None:
    """Closer than a space to "12", and the two read as one: "a box of two trays 12"."""
    source = tmp_path / "in.pdf"
    items = [("Cups in a box of trays", 40.0, 160.0, "left"), ("12", 240.0, 160.0, "left")]
    build_placed_text_pdf(source, _placed(items))  # type: ignore[arg-type]
    edit(source, out, "trays", new, reflow=False)
    line = line_of(out, "Cups")
    assert line[-2].x0 == pytest.approx(240, abs=TOLERANCE)
    assert line[-2].x0 - line[-3].x1 > 0.8 * 12
    # And an edit of that text again finds the two apart.
    again = out.with_name("again.pdf")
    edit(out, again, "Cups", "Mugs")
    assert line_of(again, "Mugs")[-2].x0 == pytest.approx(240, abs=TOLERANCE)


def test_a_word_split_by_a_hyphen_is_not_joined_with_it(tmp_path: Path, out: Path) -> None:
    source = tmp_path / "in.pdf"
    lines = [
        "The buyer offers another date and the communi-",
        "cation goes on until both of them agree.",
    ]
    _snug(source, lines)
    edit(source, out, "offers", "gladly and quickly offers")
    assert not any("communi-cation" in row or "communi- cation" in row for row in rows(out))


@pytest.mark.parametrize("kind", ["Highlight", "Underline", "StrikeOut", "Squiggly", "Link"])
def test_a_mark_on_a_word_moves_with_it(tmp_path: Path, out: Path, kind: str) -> None:
    plain, source = tmp_path / "plain.pdf", tmp_path / "in.pdf"
    build_placed_text_pdf(
        plain, _placed([("Pay within 30 days of the order.", 40.0, 100.0, "left")])
    )  # type: ignore[arg-type]
    left, right = span(line_of(plain, "order"), "order")
    with pikepdf.open(plain) as pdf:
        mark = pikepdf.Dictionary(
            {
                "/Type": pikepdf.Name("/Annot"),
                "/Subtype": pikepdf.Name(f"/{kind}"),
                "/Rect": pikepdf.Array([left, 97, right, 110]),
                "/QuadPoints": pikepdf.Array([left, 110, right, 110, left, 97, right, 97]),
            }
        )
        pdf.pages[0]["/Annots"] = pikepdf.Array([pdf.make_indirect(mark)])
        pdf.save(source)
    edit(source, out, "30", "thirty or forty")
    now = span(line_of(out, "order"), "order")
    with pikepdf.open(out) as pdf:
        mark = pdf.pages[0]["/Annots"][0]
        rect = [float(v) for v in mark["/Rect"]]
        quad = [float(v) for v in mark["/QuadPoints"]]
    assert (rect[0], rect[2]) == pytest.approx(now, abs=TOLERANCE)
    assert (quad[0], quad[2]) == pytest.approx(now, abs=TOLERANCE)


# ── Alignment ─────────────────────────────────────────────────────────


def test_a_paragraph_of_two_lines_is_not_aligned_on_the_right(tmp_path: Path, out: Path) -> None:
    """Both lines end at the edge, and only the first is set further in."""
    source = tmp_path / "in.pdf"

    def stream(font: EmbeddedFont) -> str:
        first, second = (
            "The boxes leave the workshop on Monday",
            "and reach the port of Kochi on Friday evening.",
        )
        edge = 40 + font.advance(second, 12)
        lines = [(first, edge, 160.0, "right"), (second, edge, 145.0, "right")]
        return _placed(lines)(font)  # type: ignore[operator]

    build_placed_text_pdf(source, stream)
    left = line_of(source, "boxes")[0].x0
    assert left > 45
    edit(source, out, "Monday", "May")
    assert line_of(out, "boxes")[0].x0 == pytest.approx(left, abs=TOLERANCE)


def test_one_edge_shared_by_chance_is_no_alignment(tmp_path: Path, out: Path) -> None:
    """The numbers are set from the left. That "Nos." ends where they end is chance."""
    source = tmp_path / "in.pdf"

    def stream(font: EmbeddedFont) -> str:
        edge = 60 + font.advance("1001", 12)
        items = [(f"100{n}", 60.0, 140.0 - 15 * n, "left") for n in range(5)]
        return _placed([("Nos.", edge, 160.0, "right"), *items])(font)  # type: ignore[operator]

    build_placed_text_pdf(source, stream)
    left = line_of(source, "Nos.")[0].x0
    edit(source, out, "Nos.", "Numbers")
    assert line_of(out, "Numbers")[0].x0 == pytest.approx(left, abs=TOLERANCE)


def test_a_full_line_in_the_middle_of_the_sheet_is_not_centred(tmp_path: Path, out: Path) -> None:
    source = tmp_path / "in.pdf"
    words = "Payment is due within 30 days of the order and not later."

    def stream(font: EmbeddedFont) -> str:
        return _placed([(words, 200.0, 100.0, "center")])(font)  # type: ignore[operator]

    build_placed_text_pdf(source, stream)
    left = line_of(source, "Payment")[0].x0
    assert left < 30
    edit(source, out, "30 days", "a day")
    assert line_of(out, "Payment")[0].x0 == pytest.approx(left, abs=TOLERANCE)


def test_a_word_in_two_fonts_is_written_in_one(tmp_path: Path, out: Path) -> None:
    """As many letters as before, but the codes of one font mean nothing in the other."""
    plain, source = tmp_path / "plain.pdf", tmp_path / "in.pdf"

    def stream(font: EmbeddedFont) -> str:
        x = 80 + font.advance("on Mon", 24)
        return (
            f"q 0.5 0 0 0.5 0 0 cm BT /F1 24 Tf 1 0 0 1 80 200 Tm {show(font, 'on Mon')} ET "
            f"BT /F2 24 Tf 1 0 0 1 {x:.3f} 200 Tm (day we go) Tj ET Q"
        )

    build_placed_text_pdf(plain, stream)
    with pikepdf.open(plain) as pdf:
        pdf.pages[0]["/Resources"]["/Font"]["/F2"] = pikepdf.Dictionary(
            Type=pikepdf.Name("/Font"),
            Subtype=pikepdf.Name("/Type1"),
            BaseFont=pikepdf.Name("/Helvetica"),
            Encoding=pikepdf.Name("/WinAnsiEncoding"),
        )
        pdf.save(source)
    edit(source, out, "Monday", "Friday")
    assert text(line_of(out, "on")) == "on Friday we go"


def test_a_justified_column_with_indents_is_not_aligned_on_the_right(
    tmp_path: Path, out: Path
) -> None:
    """All its lines share the right edge, and the first ones start further in."""
    paragraphs = [
        [
            "The boxes leave the workshop on",
            "Monday morning and then they reach",
            "the port of Kochi two days later,",
            "where our own agent signs for them",
        ],
        [
            "Every parcel carries a label with",
            "the name of the buyer and also its",
            "weight in kilograms, so that really",
            "nobody has to open them any more",
        ],
    ]

    def stream(font: EmbeddedFont) -> str:
        ops, y = [], 180.0
        for paragraph in paragraphs:
            for n, line in enumerate(paragraph):
                words, x = line.split(), 52.0 if n == 0 else 40.0
                free = 270 - x - sum(font.advance(w, 12) for w in words)
                for word in words:
                    ops.append(f"BT /F1 24 Tf 1 0 0 1 {2 * x:.3f} {2 * y} Tm {show(font, word)} ET")
                    x += font.advance(word, 12) + free / (len(words) - 1)
                y -= 15
        return f"q 0.5 0 0 0.5 0 0 cm {' '.join(ops)} Q"

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream, size=(480, 200))
    edit(source, out, "nobody", "none")
    assert line_of(out, "none")[0].x0 == pytest.approx(40, abs=TOLERANCE)
    edit(source, out, "Every parcel", "Every box")
    assert line_of(out, "Every")[0].x0 == pytest.approx(52, abs=TOLERANCE)


def _placed(items: list[tuple[str, float, float, str]]) -> object:
    """Words at (x, y); ``align`` says which part of the word stands at x.

    The page is scaled by ``cm``, as most producers but reportlab do it: on a
    page that is not, longer text goes to ``reflow_paragraph`` first.
    """

    def stream(font: EmbeddedFont) -> str:
        ops = []
        for words, x, y, align in items:
            width = font.advance(words, 12)
            left = x - {"left": 0.0, "right": width, "center": width / 2}[align]
            at = f"{2 * left:.4f} {2 * y}"
            ops.append(f"BT /F1 24 Tf 1 0 0 1 {at} Tm {show(font, words)} ET")
        return f"q 0.5 0 0 0.5 0 0 cm {' '.join(ops)} Q"

    return stream


SUMS = [
    ("Amount", 300.0, 160.0, "right"),
    ("18,000", 300.0, 140.0, "right"),
    ("4,000", 300.0, 120.0, "right"),
    ("Tea cups", 60.0, 140.0, "left"),
    ("Plates", 60.0, 120.0, "left"),
]


@pytest.mark.parametrize("new", ["118,000", "9,000", "1,118,000"])
def test_right_aligned_sums_stay_right_aligned(tmp_path: Path, out: Path, new: str) -> None:
    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, _placed(SUMS))  # type: ignore[arg-type]
    edit(source, out, "18,000", new, reflow=False)
    assert span(line_of(out, new), new)[1] == pytest.approx(300, abs=TOLERANCE)
    assert_natural(source, out, new)
    unchanged_except(source, out, "18,000")
    edit(source, out, "Tea cups", "Large tea cups", reflow=False)
    assert span(line_of(out, "Large"), "Large")[0] == pytest.approx(60, abs=TOLERANCE)


def test_words_in_front_of_a_right_aligned_edit_move_too(tmp_path: Path, out: Path) -> None:
    source = tmp_path / "in.pdf"
    lines = [("Clay Works", 360.0, 160.0, "right"), ("Kochi, Kerala", 360.0, 144.0, "right")]
    build_placed_text_pdf(source, _placed(lines))  # type: ignore[arg-type]
    assert edit(source, out, "Kerala", "Kerala 682031", reflow=False) == []
    line = line_of(out, "682031")
    assert text(line) == "Kochi, Kerala 682031"
    assert line[-1].x1 == pytest.approx(360, abs=TOLERANCE)
    assert_flows(line)


def test_a_centred_name_stays_centred(tmp_path: Path, out: Path) -> None:
    source = tmp_path / "in.pdf"
    lines = [
        ("Certificate of completion", 200.0, 160.0, "center"),
        ("Anna Jacob", 200.0, 120.0, "center"),
        ("for the course in May", 200.0, 90.0, "center"),
    ]
    build_placed_text_pdf(source, _placed(lines))  # type: ignore[arg-type]
    assert edit(source, out, "Anna Jacob", "Alexandra Thomas Varghese") == []
    left, right = span(line_of(out, "Alexandra"), "Alexandra Thomas Varghese")
    assert (left + right) / 2 == pytest.approx(200, abs=TOLERANCE)
    unchanged_except(source, out, "Anna Jacob")


def test_a_full_line_is_set_tighter_as_a_whole(tmp_path: Path, out: Path) -> None:
    """No line below is free: a little off every letter instead of a lot off one word."""
    source = tmp_path / "in.pdf"
    lines = [
        ("Payment is due within 30 days of delivery to us.", 40.0, 100.0, "left"),
        ("Total", 40.0, 84.0, "left"),
    ]
    build_placed_text_pdf(source, _placed(lines), size=(390, 200))  # type: ignore[arg-type]
    kinds = edit(source, out, "30 days", "thirty days or")
    assert kinds == []  # 95 percent or more is not worth a warning
    line = line_of(out, "thirty days or")
    normal = widths(line_of(source, "30 days"))
    ratios = [(g.x1 - g.x0) / normal[g.font, g.text] for g in line if (g.font, g.text) in normal]
    assert min(ratios) > 0.95
    assert max(ratios) - min(ratios) < 0.01
    assert_flows(line)
    assert line[-1].x1 == pytest.approx(350, abs=TOLERANCE)
    unchanged_except(source, out, "30 days")


def test_a_justified_paragraph_stays_justified(tmp_path: Path, out: Path) -> None:
    lines = [
        "The boxes leave the workshop on Monday and will",
        "reach the port of Kochi two days later, where our",
        "own agent signs for them and loads them on the",
        "ship to Rotterdam.",
    ]

    def stream(font: EmbeddedFont) -> str:
        ops = []
        for n, line in enumerate(lines):
            words = line.split()
            free = 320 - sum(font.advance(w, 12) for w in words)
            gap = free / (len(words) - 1) if n < 3 else font.advance(" ", 12)
            x = 40.0
            for word in words:
                at = f"{2 * x:.4f} {320 - 36 * n}"
                ops.append(f"BT /F1 24 Tf 1 0 0 1 {at} Tm {show(font, word)} ET")
                x += font.advance(word, 12) + gap
        return f"q 0.5 0 0 0.5 0 0 cm {' '.join(ops)} Q"

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream, size=(440, 200))  # wider than the text
    assert edit(source, out, "Monday", "Monday morning") == []
    after = lines_of(out)
    assert len(after) == 4
    for line in after[:-1]:
        assert line[0].x0 == pytest.approx(40, abs=TOLERANCE)
        assert line[-1].x1 == pytest.approx(360, abs=0.1)
    assert after[-1][-1].x1 < 350


def test_a_new_line_keeps_the_usual_distance(tmp_path: Path, out: Path) -> None:
    source = tmp_path / "in.pdf"
    lines = [
        ("Anna Jacob", 40.0, 160.0, "left"),
        ("Marine Drive 42", 40.0, 141.0, "left"),
        ("Kochi", 40.0, 122.0, "left"),
        ("Payment is due within 30 days", 200.0, 160.0, "left"),
    ]
    build_placed_text_pdf(source, _placed(lines), size=(440, 200))  # type: ignore[arg-type]
    assert edit(source, out, "30 days", "thirty working days") == []
    assert line_of(out, "Marine")[-1].text == "s"  # "days" stands next to the address
    unmoved = [line_of(out, w)[0].x0 for w in ("Anna", "Marine", "Kochi")]
    assert unmoved == pytest.approx([40, 40, 40], abs=TOLERANCE)


def test_chrome_no_old_gaps_in_the_underline_of_an_edited_link(out: Path) -> None:
    """Chrome breaks the underline where letters cross it; the old letters are gone."""
    edit(CHROME, out, "orders@example.com", "stores@home.com")
    with pikepdf.open(out) as pdf:
        inst = [
            ([float(v) for v in operands], str(operator))
            for operands, operator in pikepdf.parse_content_stream(pdf.pages[0])
            if str(operator) in ("m", "l", "re")
        ]
    holes = [v[0] for v, op in inst if op == "m" and 0 < v[0] < 1700]
    assert holes == []


# ── A page nobody scaled: reportlab ───────────────────────────────────


@pytest.fixture
def letter(tmp_path: Path) -> Path:
    """A title, a table and a sentence drawn whole, in a standard font without widths."""
    from reportlab.pdfgen import canvas  # type: ignore[import-untyped]

    path = tmp_path / "letter.pdf"
    page = canvas.Canvas(str(path), pagesize=(420, 300))
    page.setFont("Helvetica-Bold", 18)
    page.drawCentredString(210, 260, "Order 4521")
    page.setFont("Helvetica", 11)
    for y, (item, town, amount) in zip(
        (220, 202), (("Tea cups", "Kochi", "18,000"), ("Plates", "Pune", "4,000")), strict=True
    ):
        page.drawString(50, y, item)
        page.drawString(180, y, town)
        page.drawRightString(370, y, amount)
    page.drawString(50, 170, "Payment is due within 30 days of delivery.")
    page.save()
    return path


def test_reportlab_text_that_fits_stays_on_its_line(letter: Path, out: Path) -> None:
    """These went to the paragraph re-wrap, which broke the title in four lines and
    ran the table together into one sentence."""
    before = rows(letter)
    for old, new in [
        ("Order 4521", "Order 4521, second part"),
        ("Tea cups", "Large tea cups"),
        ("Kochi", "Mangaluru"),
        ("18,000", "118,000"),
        ("30 days", "100 days"),
        ("30 days", "5 days"),
    ]:
        assert edit(letter, out, old, new) == [], old
        assert rows(out) == [row.replace(old, new) for row in before]
        unchanged_except(letter, out, old)
        assert_natural(letter, out, new)
    # A cell too full for its column is set tighter; the rows of the table stay.
    assert edit(letter, out, "Kochi", "Kochi, Marine Drive, the old lighthouse") == [
        "kerning_compressed"
    ]
    unchanged_except(letter, out, "Kochi")
    for cell in ("Tea cups", "18,000"):
        assert span(line_of(out, cell), cell) == pytest.approx(
            span(line_of(letter, cell), cell), abs=TOLERANCE
        )
    edit(letter, out, "Order 4521", "Order 4521, second part")
    left, right = span(line_of(out, "second"), "Order 4521, second part")
    assert (left + right) / 2 == pytest.approx(210, abs=TOLERANCE)
    edit(letter, out, "18,000", "118,000")
    assert span(line_of(out, "118,000"), "118,000")[1] == pytest.approx(370, abs=TOLERANCE)


# ── Deleting ──────────────────────────────────────────────────────────


def test_a_deletion_after_an_edit_rewrote_the_same_instruction(tmp_path: Path, out: Path) -> None:
    """The line is full, so the first edit sets all of it tighter, the words in front
    included. What is then deleted there has to be gone, not only reported so."""

    def stream(font: EmbeddedFont) -> str:
        front, rest = "Secret name here ", "and the sum is 30 rupees for us."
        return (
            "q 0.5 0 0 0.5 0 0 cm "
            f"BT /F1 24 Tf 1 0 0 1 80 200 Tm {show(font, front)} "
            f"{2 * font.advance(front, 12):.4f} 0 Td {show(font, rest)} ET "
            f"BT /F1 24 Tf 1 0 0 1 80 168 Tm {show(font, 'Total')} ET Q"
        )

    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, stream, size=(365, 200))
    edits = [Edit("30 rupees", "thirty rupees"), Edit("Secret ", "")]
    results = batch_replace(str(source), edits, str(out))
    assert [r.success for r in results] == [True, True]
    assert widths(line_of(out, "rupees")) != widths(line_of(source, "rupees"))  # tighter
    shown = text(glyphs(out))
    assert "Secret" not in shown
    assert "name here and the sum is thirty rupees for us." in shown
    assert b"Secret" not in out.read_bytes()


def test_a_deletion_that_did_not_happen_is_not_a_success(
    out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pdf_edit_engine import placement

    monkeypatch.setattr(placement, "without_glyphs", lambda text, i, keys: text.ops[i])
    match = find(str(CHROME), "30 days")[0]
    result = replace(str(CHROME), match, "", str(out))
    assert not result.success
    assert [d.kind for d in result.fidelity_report.degradations] == ["deletion_residual_text"]
    assert not out.exists()


def test_a_lone_centred_line_grows_on_both_sides(tmp_path: Path, out: Path) -> None:
    source = tmp_path / "in.pdf"
    build_placed_text_pdf(source, _placed([("Anna Jacob", 200.0, 100.0, "center")]))  # type: ignore[arg-type]
    assert edit(source, out, "Anna Jacob", "Alexandra Jacob") == []
    left, right = span(line_of(out, "Alexandra"), "Alexandra Jacob")
    assert (left + right) / 2 == pytest.approx(200, abs=TOLERANCE)


@pytest.mark.parametrize(("size", "matrix"), [(12, "1 0 0 1"), (-12, "-1 0 0 -1")])
@pytest.mark.parametrize(("old", "new"), [("30 days", "one week"), ("30", "7"), ("30", "1,200")])
def test_a_negative_font_size_is_one_way_to_write_a_line(
    tmp_path: Path, out: Path, size: int, matrix: str, old: str, new: str
) -> None:
    source = tmp_path / "in.pdf"

    def stream(font: EmbeddedFont) -> str:
        words = show(font, "Pay within 30 days of the order.")
        return f"BT /F1 {size} Tf {matrix} 40 100 Tm {words} ET"

    build_placed_text_pdf(source, stream)
    edit(source, out, old, new)
    line = line_of(out, "Pay")
    assert text(line) == "Pay within 30 days of the order.".replace(old, new)
    assert_flows(line)
    assert line[0].x0 == pytest.approx(40, abs=TOLERANCE)


# ── Letters drawn as one glyph ────────────────────────────────────────


def _joined(path: Path, words: str, joined: str = "ffi") -> None:
    """``words`` with ``M`` drawn as the one glyph of ``joined``."""
    plain = path.with_name("plain.pdf")

    def stream(font: EmbeddedFont) -> str:
        return f"q 0.5 0 0 0.5 0 0 cm BT /F1 24 Tf 80 200 Td {show(font, words)} ET Q"

    font = build_placed_text_pdf(plain, stream)
    with pikepdf.open(plain) as pdf:
        type0 = pdf.pages[0]["/Resources"]["/Font"]["/F1"]
        code = f"<{font.encode('M')}>"
        letters = "".join(f"{ord(ch):04X}" for ch in joined)
        table = type0["/ToUnicode"].read_bytes().decode("latin-1")
        assert f"{code} <004D>" in table
        table = table.replace(f"{code} <004D>", f"{code} <{letters}>")
        type0["/ToUnicode"] = pdf.make_stream(table.encode("latin-1"))
        pdf.save(path)


@pytest.mark.parametrize(
    ("old", "new", "after"),
    [
        ("of", "at", "The atfice is open."),
        ("of", "", "The fice is open."),
        ("The of", "Our of", "Our office is open."),
        ("ice", "ense", "The offense is open."),
        ("fi", "f", "The offce is open."),
        ("office", "shop", "The shop is open."),
    ],
)
def test_letters_joined_in_one_glyph_are_not_lost(
    tmp_path: Path, out: Path, old: str, new: str, after: str
) -> None:
    """The match ends inside the glyph: the rest of its letters stayed away."""
    source = tmp_path / "in.pdf"
    _joined(source, "The oMce is open.")
    edit(source, out, old, new)
    [line] = lines_of(out)
    assert text(line) == after


def test_a_word_that_starts_with_joined_letters_is_not_stale(tmp_path: Path, out: Path) -> None:
    source = tmp_path / "in.pdf"
    _joined(source, "All Mles are here.", "fi")
    edit(source, out, "files", "papers")
    [line] = lines_of(out)
    assert text(line) == "All papers are here."


# ── Damaged files ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "annotation",
    [
        None,
        pikepdf.Name("/Oops"),
        pikepdf.Dictionary({"/Subtype": pikepdf.Name("/Link"), "/Rect": pikepdf.Array([1, 2])}),
        pikepdf.Dictionary(
            {
                "/Subtype": pikepdf.Name("/Link"),
                "/Rect": pikepdf.Array([0, 0, 9, pikepdf.Name("/x")]),
            }
        ),
    ],
)
def test_a_damaged_annotation_does_not_stop_an_edit(
    tmp_path: Path, out: Path, annotation: object
) -> None:
    plain, source = tmp_path / "plain.pdf", tmp_path / "in.pdf"
    build_placed_text_pdf(plain, _placed([("Pay 30 now", 40.0, 100.0, "left")]))  # type: ignore[arg-type]
    with pikepdf.open(plain) as pdf:
        pdf.pages[0]["/Annots"] = pikepdf.Array([annotation])
        pdf.save(source)
    edit(source, out, "30", "1200")
    assert text(line_of(out, "Pay")) == "Pay 1200 now"


def test_a_damaged_array_does_not_stop_an_edit(tmp_path: Path, out: Path) -> None:
    source = tmp_path / "in.pdf"

    def stream(font: EmbeddedFont) -> str:
        return (
            f"q 0.5 0 0 0.5 0 0 cm BT /F1 24 Tf 80 200 Td {show(font, 'Pay 30 now')} "
            f"[/N <{font.encode(' or')}> null -200 <{font.encode(' never')}>] TJ ET Q"
        )

    build_placed_text_pdf(source, stream)
    edit(source, out, "30", "1200")
    assert text(line_of(out, "Pay")) == "Pay 1200 now or never"


def test_text_without_width_does_not_stop_an_edit(tmp_path: Path, out: Path) -> None:
    source = tmp_path / "in.pdf"

    def stream(font: EmbeddedFont) -> str:
        ops = []
        for n, words in enumerate(["18,000", "4,000", "250"]):
            left, y = 300 - font.advance(words, 12), 140 - 20 * n
            hidden = f"0 Tz {show(font, 'R')} 100 Tz" if n == 1 else ""
            ops.append(f"BT /F1 12 Tf 1 0 0 1 {left:.3f} {y} Tm {hidden} {show(font, words)} ET")
        return " ".join(ops)

    build_placed_text_pdf(source, stream)
    edit(source, out, "4,000", "1,004,000")
    assert span(line_of(out, "1,004,000"), "1,004,000")[1] == pytest.approx(300, abs=TOLERANCE)


# ── Files from Word ───────────────────────────────────────────────────


def _word_page(
    path: Path, items: list[tuple[str, float, float, str]], used: str = "", tw: float = 0.0
) -> None:
    """The items as Word writes them: each line ends in a space shown by an operator of its own."""

    def stream(font: EmbeddedFont) -> str:
        ops = []
        for words, x, y, align in items:
            width = font.advance(words, 12)
            left = x - {"left": 0.0, "right": width, "center": width / 2}[align]
            ops.append(f"BT /F1 12 Tf {tw} Tw 1 0 0 1 {left:.4f} {y} Tm {show(font, words)} ET")
            if ord(" ") in font.cp_to_gid:
                ops.append(f"BT /F1 12 Tf 1 0 0 1 {left + width:.4f} {y} Tm {show(font, ' ')} ET")
        return " ".join(ops)

    codes = used + "".join(words for words, *_ in items)
    build_placed_text_pdf(path, stream, word_codes=codes)


def drawn(path: Path) -> str:
    """The text by its outlines: code, glyph number, glyph name. ``/ToUnicode`` has no say.

    A missing-glyph box reads as "\N{WHITE SQUARE}".
    """
    out = ""
    with pikepdf.open(path) as pdf:
        page = pdf.pages[0]
        type0 = page["/Resources"]["/Font"]["/F1"]
        cid_font = type0["/DescendantFonts"][0]
        glyph_map = cid_font.get("/CIDToGIDMap")
        numbers = glyph_map.read_bytes() if isinstance(glyph_map, pikepdf.Stream) else None
        font = TTFont(io.BytesIO(cid_font["/FontDescriptor"]["/FontFile2"].read_bytes()))
        order = font.getGlyphOrder()
        letter = {
            name.split(".")[0]: chr(cp) for cp, name in sorted(font.getBestCmap().items())[::-1]
        }
        letter[order[0].split(".")[0]] = "\N{WHITE SQUARE}"
        for operands, op in pikepdf.parse_content_stream(page):
            if str(op) not in ("Tj", "TJ"):
                continue
            for part in operands[0] if str(op) == "TJ" else operands:
                raw = bytes(part) if isinstance(part, pikepdf.String) else b""
                for at in range(0, len(raw), 2):
                    code = raw[at : at + 2]
                    if numbers is not None:
                        cid = int.from_bytes(code, "big")
                        code = numbers[2 * cid : 2 * cid + 2]
                    out += letter[order[int.from_bytes(code, "big")].split(".")[0]]
    return out


LETTER = [
    ("The parts from Acme arrive in May.", 40.0, 160.0, "left"),
    ("The price does not change.", 40.0, 140.0, "left"),
]


def test_word_a_new_space_is_a_space_and_not_a_box(tmp_path: Path, out: Path) -> None:
    source = tmp_path / "in.pdf"
    _word_page(source, LETTER)
    edit(source, out, "Acme", "Tim and Tom")
    assert "\N{WHITE SQUARE}" not in drawn(out)
    assert "The parts from Tim and Tom arrive in May." in drawn(out)
    assert_flows(line_of(out, "arrive"))


def test_word_a_font_without_a_space_of_its_own_gets_one(tmp_path: Path, out: Path) -> None:
    """Word sets a bold name in a font that holds only its letters: code 0 is no space."""
    source = tmp_path / "in.pdf"
    _word_page(source, [("Acme", 40.0, 160.0, "left")])
    edit(source, out, "Acme", "Acme Acme")
    assert drawn(out) == "Acme Acme"


def test_word_a_new_sign_does_not_take_the_code_of_another(tmp_path: Path, out: Path) -> None:
    """Every space on the page turned into a quotation mark, and the result said success."""
    source = tmp_path / "in.pdf"
    _word_page(source, LETTER)
    edit(source, out, "arrive", '"arrive!"')
    expected = 'The parts from Acme "arrive!" in May.'
    assert expected in drawn(out)
    assert "The price does not change." in drawn(out)
    assert text(line_of(out, "arrive")).strip() == expected
    assert text(line_of(out, "price")).strip() == "The price does not change."


def test_word_a_font_that_is_not_in_the_file_is_read_too(tmp_path: Path) -> None:
    plain, source = tmp_path / "plain.pdf", tmp_path / "in.pdf"
    _word_page(plain, [("Acme", 40.0, 160.0, "left")])
    with pikepdf.open(plain) as pdf:
        type0 = pdf.pages[0]["/Resources"]["/Font"]["/F1"]
        del type0["/DescendantFonts"][0]["/FontDescriptor"]["/FontFile2"]
        pdf.save(source)
    assert len(find(str(source), "Acme")) == 1


def test_a_no_break_space_leaves_the_other_spaces_alone(tmp_path: Path, out: Path) -> None:
    """Both share one glyph. Where the code is the glyph number, they shared the code too."""
    plain, source = tmp_path / "plain.pdf", tmp_path / "in.pdf"
    build_placed_text_pdf(plain, _placed(LETTER))  # type: ignore[arg-type]
    with pikepdf.open(plain) as pdf:
        cid_font = pdf.pages[0]["/Resources"]["/Font"]["/F1"]["/DescendantFonts"][0]
        font = TTFont(io.BytesIO(cid_font["/FontDescriptor"]["/FontFile2"].read_bytes()))
        for table in font["cmap"].tables:
            table.cmap[0xA0] = "space"
        font.save(changed := io.BytesIO())
        cid_font["/FontDescriptor"]["/FontFile2"] = pdf.make_stream(changed.getvalue())
        pdf.save(source)
    edit(source, out, "Acme", "Acme\u00a0Sons")
    assert text(line_of(out, "price")) == "The price does not change."
    assert text(line_of(out, "arrive")) == "The parts from Acme\u00a0Sons arrive in May."
    assert "The price does not change." in drawn(out)


def test_word_a_centred_title_stays_centred(tmp_path: Path, out: Path) -> None:
    """The space Word puts after every line is not part of what the eye sees centred."""
    source = tmp_path / "in.pdf"
    _word_page(source, [("Purchase Order", 200.0, 160.0, "center"), *LETTER[1:]], used="Final")
    edit(source, out, "Purchase Order", "Final Purchase Order")
    left, right = span(line_of(out, "Final"), "Final Purchase Order")
    assert (left + right) / 2 == pytest.approx(200, abs=TOLERANCE)


def test_word_spacing_is_not_for_fonts_with_two_byte_codes(tmp_path: Path, out: Path) -> None:
    """ISO 32000-1, 9.3.3: only the single byte 32 is widened. Here code 32 is an "x"."""
    source = tmp_path / "in.pdf"
    used = "abcdefghijklmnopqrstuvw0123456 .x"
    assert used.index("x") == 32
    _word_page(source, [("a fox and an ox and x", 40.0, 160.0, "left")], used="." + used[:31], tw=9)
    before = line_of(source, "fox")
    assert_flows(before)
    edit(source, out, "and an", "and one")
    assert_flows(line_of(out, "fox"))


# ── Blocks ────────────────────────────────────────────────────────────

LAST_PARAGRAPH = (40.0, 170.0, 390.0, 255.0)


def test_chrome_block_edits_never_claim_a_success_they_did_not_have(out: Path) -> None:
    """They write page coordinates into the page's own, scaled ones: the new text came
    out nowhere on the page and the result said success."""
    from pdf_edit_engine import batch_replace_block, insert_text_block, replace_block

    new = "The boxes leave on Friday."
    for result in (
        replace_block(str(CHROME), 0, LAST_PARAGRAPH, new, str(out)),
        insert_text_block(str(CHROME), 0, 45.0, 120.0, new, str(out)),
    ):
        assert not result.success
        assert [d.kind for d in result.fidelity_report.degradations] == ["rotated_text_unsupported"]
        assert "scaled" in result.warnings[0]
        assert not out.exists()
    [refused] = batch_replace_block(str(CHROME), 0, [(LAST_PARAGRAPH, new)], str(out))
    assert not refused.success
    assert [(g.text, g.x0, g.y) for g in glyphs(out)] == [
        (g.text, g.x0, g.y) for g in glyphs(CHROME)
    ]


def test_chrome_a_deleted_block_leaves_everything_else_where_it_was(out: Path) -> None:
    from pdf_edit_engine import delete_block

    result = delete_block(str(CHROME), 0, LAST_PARAGRAPH, str(out))
    assert result.success
    assert [d.kind for d in result.fidelity_report.degradations] == [
        "positioning_adjustment_skipped"
    ]
    before, after = glyphs(CHROME), glyphs(out)
    kept = [g for g in before if g.y > LAST_PARAGRAPH[3]]
    assert text(after) == text(kept)
    assert [(g.x0, g.y) for g in after] == [(g.x0, g.y) for g in kept]
