"""INV-POS-1: on an upright line, the words after an edit follow it.

Sibling of INV-POS-2 (text that is not upright: the following words are left
alone and ``positioning_adjustment_skipped`` says so). On an upright line
(``Tm = [1 0 0 1 x y]``) the trailing ``Td`` operand changes by exactly the
change in width, and no such Degradation is emitted.

Until 0.2.0 this file pinned the opposite sign (``-width_delta``). A ``Td``
starts from the beginning of the previous line of text, not from the cursor, so
the trailing words do not move by themselves: a shorter word needs a smaller
``tx`` to close the gap, a longer one a larger ``tx`` to make room. With the
old sign "illi" -> "WWWW" pulled the next word from x=160 to x=102, on top of
the new one.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pikepdf
import pytest

from pdf_edit_engine.locator import find
from pdf_edit_engine.surgeon import replace

# tests/ is on sys.path via conftest; corpus_builders is a package under it.
_TESTS_DIR = Path(__file__).resolve().parent.parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from corpus_builders.rotated_text import build_axis_aligned_two_run_pdf  # noqa: E402

_FONT_OK = build_axis_aligned_two_run_pdf() is not None
_no_font = pytest.mark.skipif(
    not _FONT_OK, reason="no host TrueType font for Identity-H construction"
)

# Replacement reuses only subset glyphs of "SectionHeading" (a, t, e, n, d)
# so no font extension runs, and is narrower than "Section" so width_delta
# is non-trivial (> 0.5pt) — the gate at surgeon.py:946 fires.
_TARGET = "Section"
_REPLACEMENT = "attend"


def _trailing_td_tx(pdf_path: str) -> float:
    """Return the tx operand of the first same-line trailing ``Td`` operator."""
    with pikepdf.open(pdf_path) as pdf:
        for operands, operator in pikepdf.parse_content_stream(pdf.pages[0]):
            if str(operator) == "Td" and len(operands) >= 2 and abs(float(operands[1])) < 1e-6:
                return float(operands[0])
    raise AssertionError("no same-line trailing Td operator found in output")


@pytest.fixture
def axis_pdf(tmp_path: Path) -> Path:
    """An axis-aligned two-run Identity-H PDF (Tm = [1 0 0 1 x y])."""
    out = tmp_path / "axis_aligned.pdf"
    assert build_axis_aligned_two_run_pdf(out) is not None
    return out


@_no_font
def test_inv_pos_1_axis_aligned_matrix_is_axis_aligned(axis_pdf: Path) -> None:
    """Precondition: the first run's Tm linear part is the identity (a=1,b=0,c=0,d=1)."""
    with pikepdf.open(str(axis_pdf)) as pdf:
        tms = [
            [float(o) for o in operands]
            for operands, operator in pikepdf.parse_content_stream(pdf.pages[0])
            if str(operator) == "Tm"
        ]
    assert tms, "fixture must contain a Tm operator"
    a, b, c, d = tms[0][:4]
    assert abs(a - 1.0) < 1e-3 and abs(b) < 1e-3 and abs(c) < 1e-3 and abs(d - 1.0) < 1e-3, (
        f"axis-aligned fixture Tm linear part must be identity; got {(a, b, c, d)}"
    )


@_no_font
def test_inv_pos_1_trailing_text_follows_the_edit(axis_pdf: Path, tmp_path: Path) -> None:
    """The trailing Td moves by the change in width, and nothing is reported as skipped."""
    before_tx = _trailing_td_tx(str(axis_pdf))

    matches = find(str(axis_pdf), _TARGET)
    assert matches, f"find({_TARGET!r}) must locate the edit target"
    out = tmp_path / "axis_out.pdf"
    result = replace(str(axis_pdf), matches[0], _REPLACEMENT, str(out), reflow=False)
    assert result.success, f"axis-aligned replace should succeed: {result!r}"

    kinds = {d.kind for d in result.fidelity_report.degradations}
    assert "positioning_adjustment_skipped" not in kinds, (
        f"axis-aligned edit must NOT emit positioning_adjustment_skipped; got kinds={kinds}"
    )

    after_tx = _trailing_td_tx(str(out))
    old_width = sum(ch.width for ch in matches[0].characters)
    new_width = sum(ch.width for ch in find(str(out), _REPLACEMENT)[0].characters)
    assert new_width < old_width - 0.5, "the replacement must be narrower for this test to bite"
    assert after_tx - before_tx == pytest.approx(new_width - old_width, abs=0.01), (
        f"the gap should close by {old_width - new_width:.2f}pt "
        f"(tx_old={before_tx}, tx_new={after_tx})"
    )
