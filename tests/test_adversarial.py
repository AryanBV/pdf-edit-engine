"""Adversarial input tests — malformed PDFs, pathological content, edge cases."""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING

import pikepdf
import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

from pdf_edit_engine import (
    Edit,
    OperatorError,
    PDFEditError,
    batch_replace,
    find,
    get_text,
    placement,
    replace,
    replace_all,
)
from pdf_edit_engine.widths import parse_cid_widths, parse_simple_widths

CORPUS_DIR = Path(__file__).parent / "corpus"
SIMPLE_PDF = str(CORPUS_DIR / "reportlab_simple.pdf")
RESUME_PDF = CORPUS_DIR / "Aryan_BV_Resume_2026.pdf"
PROJECT_ROOT = Path(__file__).parent.parent


# ── Helpers: malformed PDF generators ─────────────────────────────────


def _make_empty_content_stream(tmp_path: Path) -> str:
    """PDF page with an empty content stream."""
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    page = pdf.pages[0]
    page.Contents = pdf.make_stream(b"")
    page["/Resources"] = pikepdf.Dictionary()
    out = str(tmp_path / "empty_stream.pdf")
    pdf.save(out)
    pdf.close()
    return out


def _make_missing_resources(tmp_path: Path) -> str:
    """PDF page with text operators but no /Resources dictionary."""
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    page = pdf.pages[0]
    page.Contents = pdf.make_stream(b"BT /F1 12 Tf (Hello) Tj ET")
    # Remove /Resources if present
    if "/Resources" in page:
        del page["/Resources"]
    out = str(tmp_path / "no_resources.pdf")
    pdf.save(out)
    pdf.close()
    return out


def _make_garbled_stream(tmp_path: Path) -> str:
    """PDF page with garbage bytes in content stream."""
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    page = pdf.pages[0]
    page.Contents = pdf.make_stream(b"\xff\xfe\x00\x01garbage data here")
    page["/Resources"] = pikepdf.Dictionary()
    out = str(tmp_path / "garbled.pdf")
    pdf.save(out)
    pdf.close()
    return out


def _make_null_font_ref(tmp_path: Path) -> str:
    """PDF page where /Font references a Null object."""
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    page = pdf.pages[0]
    page.Contents = pdf.make_stream(b"BT /F1 12 Tf (Hello) Tj ET")
    page["/Resources"] = pikepdf.Dictionary(
        Font=pikepdf.Dictionary(F1=pikepdf.Object.parse(b"null")),
    )
    out = str(tmp_path / "null_font.pdf")
    pdf.save(out)
    pdf.close()
    return out


def _make_with_font(tmp_path: Path, stream: bytes, name: str) -> str:
    """Create a PDF with a Helvetica font and custom content stream."""
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    page = pdf.pages[0]
    font = pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name.Helvetica,
    )
    page.Contents = pdf.make_stream(stream)
    page["/Resources"] = pikepdf.Dictionary(
        Font=pikepdf.Dictionary(F1=font),
    )
    out = str(tmp_path / name)
    pdf.save(out)
    pdf.close()
    return out


# ── Malformed PDF structure tests ─────────────────────────────────────


class TestMalformedPDFs:
    """Malformed PDFs have specific, asserted behaviors per probe."""

    def test_empty_content_stream(self, tmp_path: Path) -> None:
        """Empty content stream extracts to the empty string and finds no matches."""
        pdf = _make_empty_content_stream(tmp_path)
        text = get_text(pdf)
        assert text == ""
        matches = find(pdf, "anything")
        assert matches == []

    def test_missing_resources(self, tmp_path: Path) -> None:
        """Missing /Resources dict: locator skips text it cannot resolve and returns ""."""
        # Verified by probe: ContentStreamInterpreter._on_tf logs a warning and
        # leaves the resolver as None, so subsequent Tj operators are no-ops.
        # No raise; get_text returns "".
        pdf = _make_missing_resources(tmp_path)
        text = get_text(pdf)
        assert text == ""

    def test_garbled_stream(self, tmp_path: Path) -> None:
        """Garbled content stream raises OperatorError (a PDFEditError subclass)."""
        # Verified by probe: pikepdf.parse_content_stream surfaces a
        # UnicodeDecodeError that locator._build_index translates to OperatorError.
        pdf = _make_garbled_stream(tmp_path)
        with pytest.raises(PDFEditError):
            get_text(pdf)

    def test_null_font_reference(self, tmp_path: Path) -> None:
        """Null /Font entry: resolver fails silently, so text decodes to ""."""
        # Verified by probe: _on_tf catches the resolution failure and logs a
        # warning, then Tj operators short-circuit on resolver=None.
        pdf = _make_null_font_ref(tmp_path)
        text = get_text(pdf)
        assert text == ""

    @pytest.mark.parametrize(
        ("maker", "raises"),
        [
            (_make_empty_content_stream, False),
            (_make_missing_resources, False),
            (_make_garbled_stream, True),
            (_make_null_font_ref, False),
        ],
        ids=["empty", "missing_resources", "garbled", "null_font"],
    )
    def test_find_on_malformed_returns_empty_or_error(
        self,
        tmp_path: Path,
        maker: Callable[[Path], str],
        raises: bool,
    ) -> None:
        """Each malformed-PDF kind has a deterministic find() behavior."""
        pdf = maker(tmp_path)
        if raises:
            with pytest.raises(PDFEditError):
                find(pdf, "test")
        else:
            assert find(pdf, "test") == []


# ── Pathological content streams ──────────────────────────────────────


class TestPathologicalContent:
    """Extreme but valid-ish content streams should not crash."""

    def test_deep_nested_save_restore(self, tmp_path: Path) -> None:
        """100 nested q/Q pairs with text in the middle."""
        stream = b""
        for _ in range(100):
            stream += b"q\n"
        stream += b"BT /F1 12 Tf (Nested) Tj ET\n"
        for _ in range(100):
            stream += b"Q\n"
        out = _make_with_font(tmp_path, stream, "nested_q.pdf")
        text = get_text(out)
        assert isinstance(text, str)

    def test_huge_tj_array(self, tmp_path: Path) -> None:
        """TJ array with 1000 single-char fragments."""
        fragments: list[bytes] = []
        for i in range(1000):
            ch = chr(65 + (i % 26))
            fragments.append(f"({ch}) 0 ".encode())
        tj_data = b"[" + b"".join(fragments) + b"]"
        stream = b"BT /F1 12 Tf 72 700 Td " + tj_data + b" TJ ET"
        out = _make_with_font(tmp_path, stream, "huge_tj.pdf")
        text = get_text(out)
        assert len(text) > 0

    def test_zero_font_size(self, tmp_path: Path) -> None:
        """Font size 0 makes glyphs visually invisible but keeps stream text extractable."""
        # Verified by probe: get_text returns "Invisible" because text extraction
        # decodes the Tj operand regardless of font-size scaling.
        stream = b"BT /F1 0 Tf (Invisible) Tj ET"
        out = _make_with_font(tmp_path, stream, "zero_fs.pdf")
        text = get_text(out)
        assert "Invisible" in text


# ── Non-PDF inputs ────────────────────────────────────────────────────


class TestNonPdfInputs:
    """Non-PDF files and invalid paths fail with PDFEditError per INV-L-1."""

    def test_nonexistent_file(self) -> None:
        """Missing file → PDFEditError (translated by _pathutil.open_pdf)."""
        with pytest.raises(PDFEditError):
            get_text("absolutely_does_not_exist_xyz_12345.pdf")

    def test_empty_path(self) -> None:
        """Empty path → PDFEditError (translated by _pathutil.open_pdf)."""
        with pytest.raises(PDFEditError):
            get_text("")

    def test_find_with_none_search(self) -> None:
        """None search text: find() short-circuits via the empty-string guard and returns []."""
        # Verified by probe: locator.find checks `if not search_text: return []`,
        # which treats None the same as an empty string (truthiness).
        result = find(SIMPLE_PDF, None)  # type: ignore[arg-type]
        assert result == []


# ── Unicode edge cases ────────────────────────────────────────────────


class TestUnicodeEdgeCases:
    """Unicode edge cases produce specific FidelityReport / warning behavior."""

    @pytest.mark.skipif(not RESUME_PDF.exists(), reason="Aryan_BV_Resume_2026.pdf not in corpus")
    def test_replace_with_emoji(self, tmp_path: Path) -> None:
        """Emoji U+1F389 is unrenderable in Calibri → reported via FidelityReport.glyphs_missing."""
        # Verified by probe: replace() succeeds (no raise) and the emoji codepoint
        # appears in fidelity_report.glyphs_missing because Calibri (and its
        # metric-equivalent Carlito) lack the glyph.
        matches = find(str(RESUME_PDF), "Aryan")
        if not matches:
            pytest.skip("'Aryan' not found")
        output = str(tmp_path / "emoji.pdf")
        result = replace(str(RESUME_PDF), matches[0], "Test\U0001f389", output)
        assert result is not None
        assert "\U0001f389" in result.fidelity_report.glyphs_missing

    def test_replace_with_empty_string(self, tmp_path: Path) -> None:
        """Empty replacement is a clean no-glyph delete; FidelityReport reports no overflow."""
        # Verified by probe: replace() with "" succeeds, font_preserved=True,
        # overflow_detected=False, warnings=[].
        matches = find(SIMPLE_PDF, "Test Document")
        if not matches:
            pytest.skip("'Test Document' not found")
        output = str(tmp_path / "empty.pdf")
        result = replace(SIMPLE_PDF, matches[0], "", output, reflow=False)
        assert result is not None
        assert result.fidelity_report.font_preserved is True
        assert result.fidelity_report.overflow_detected is False
        assert result.warnings == []
        # And the deleted text is no longer present in the output.
        assert "Test Document" not in get_text(output)

    def test_replace_with_very_long_string(self, tmp_path: Path) -> None:
        """Very long replacement with reflow=False overflows; INV-J-3 ties overflow→warnings."""
        # Verified by probe: replace() succeeds with overflow_detected=True
        # and warnings contains "Overflow detected" (case-insensitive: "overflow").
        matches = find(SIMPLE_PDF, "Test Document")
        if not matches:
            pytest.skip("'Test Document' not found")
        output = str(tmp_path / "long.pdf")
        result = replace(SIMPLE_PDF, matches[0], "A" * 10000, output, reflow=False)
        assert result is not None
        assert result.fidelity_report.overflow_detected is True
        # INV-J-3: overflow_detected=True implies warnings non-empty.
        assert len(result.warnings) > 0
        assert any("overflow" in w.lower() for w in result.warnings)


# ── Adversarial replacement operations ────────────────────────────────


class TestAdversarialReplacement:
    """Adversarial replacement operations should not corrupt PDFs."""

    def test_replace_same_match_twice(self, tmp_path: Path) -> None:
        """Using the same match object twice on the same source."""
        matches = find(SIMPLE_PDF, "Test Document")
        if not matches:
            pytest.skip("'Test Document' not found")
        out1 = str(tmp_path / "first.pdf")
        replace(SIMPLE_PDF, matches[0], "First", out1, reflow=False)

        out2 = str(tmp_path / "second.pdf")
        replace(SIMPLE_PDF, matches[0], "Second", out2, reflow=False)
        text = get_text(out2)
        assert "Second" in text

    def test_stale_match_cross_pdf(self, tmp_path: Path) -> None:
        """INV-B-3: TextMatch from one PDF reused on a different PDF raises OperatorError."""
        # Verified by probe: surgeon detects the operator-index mismatch and
        # raises OperatorError ("Stale TextMatch: operator at index N is 'Tf'").
        # OperatorError is a PDFEditError subclass.
        pdf_a = SIMPLE_PDF
        pdf_b = str(CORPUS_DIR / "reportlab_table.pdf")
        matches_a = find(pdf_a, "Test Document")
        if not matches_a:
            pytest.skip("'Test Document' not found in reportlab_simple")
        output = str(tmp_path / "stale.pdf")
        with pytest.raises(PDFEditError) as excinfo:
            replace(pdf_b, matches_a[0], "Stale", output)
        # Tighter: it should be an OperatorError specifically, not some other
        # PDFEditError flavor.
        assert isinstance(excinfo.value, OperatorError)

    def test_batch_replace_overlapping_matches(self, tmp_path: Path) -> None:
        """Overlapping batch edits succeed; first edit wins for the overlapping span."""
        # Verified by probe: batch_replace accepts overlapping edits and applies
        # them in find-order. With Edit(find="Test", replace="X") followed by
        # Edit(find="Test Document", replace="Y") on text "Test Document", the
        # first edit replaces "Test" → "X", leaving "X Document"; the second
        # edit then has nothing to match. Output contains "X Document".
        text = get_text(SIMPLE_PDF)
        if "Test" not in text or "Test Document" not in text:
            pytest.skip("Required text not found")
        edits = [
            Edit(find="Test", replace="X"),
            Edit(find="Test Document", replace="Y"),
        ]
        output = str(tmp_path / "overlap.pdf")
        results = batch_replace(SIMPLE_PDF, edits, output)
        assert isinstance(results, list)
        assert len(results) == 2
        # Output is a valid PDF with the first edit applied.
        with pikepdf.Pdf.open(output) as out_pdf:
            assert len(out_pdf.pages) >= 1
        out_text = get_text(output)
        assert "X Document" in out_text


# ── Damage on the page of the edit ────────────────────────────────────

LINE = "BT /F1 12 Tf 72 700 Td (Hello brave world today) Tj ET "
HUGE = "1" + "0" * 400 + ".0"  # more than a float can hold
LARGE = "1" + "0" * 200 + ".0"  # a float, but its square is not


def _damaged(tmp_path: Path, stream: str, **entries: str) -> str:
    """A page that shows ``stream``; ``entries`` are put into it as they are."""
    path = _make_with_font(tmp_path, stream.encode("latin-1"), "damaged.pdf")
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        for name, value in entries.items():
            pdf.pages[0].obj[f"/{name}"] = pikepdf.Object.parse(value.encode("latin-1"))
        pdf.save(path)
    return path


def _link(more: str) -> str:
    return f"[<< /Type /Annot /Subtype /Link /Rect [70 698 200 712] {more} >>]"


class TestDamagedPages:
    """What is broken elsewhere on a page does not stop an edit, and never crashes it."""

    @pytest.mark.parametrize("new", ["courageous", "BRAVE"])
    @pytest.mark.parametrize(
        ("more", "entries"),
        [
            pytest.param("", {}, id="healthy"),
            pytest.param("", {"CropBox": "[0 0]"}, id="crop box of two numbers"),
            pytest.param("", {"CropBox": "5"}, id="crop box is a number"),
            pytest.param("", {"CropBox": "[/A /B /C /D]"}, id="crop box of names"),
            pytest.param("", {"Annots": _link("/QuadPoints 5")}, id="quads are a number"),
            pytest.param("", {"Annots": _link("/QuadPoints [/A /B]")}, id="quads are names"),
            pytest.param("", {"Annots": f"[<< /Rect [70 698 {HUGE} 712] >>]"}, id="endless link"),
            pytest.param("q 1 0 0 0 0 700 cm 72 0 m 200 0 l S Q", {}, id="matrix without height"),
            pytest.param('BT /F1 12 Tf 72 600 Td (x) " ET', {}, id="quote with one operand"),
            pytest.param(f"72 698 {HUGE} 1 re f", {}, id="endless rule under the line"),
            pytest.param(f"BT /F1 12 Tf {HUGE} 700 Td (x) Tj ET", {}, id="text out of reach"),
            pytest.param(f"BT /F1 12 Tf {HUGE} Tc 300 700 Td (xy) Tj ET", {}, id="endless gap"),
            pytest.param(f'BT /F1 12 Tf 300 700 Td {HUGE} 0 (x) " ET', {}, id="endless space"),
        ],
    )
    def test_the_line_is_edited_all_the_same(
        self, tmp_path: Path, more: str, entries: dict[str, str], new: str
    ) -> None:
        source = _damaged(tmp_path, LINE + more, **entries)
        out = str(tmp_path / "out.pdf")
        assert replace(source, find(source, "brave")[0], new, out).success
        with pikepdf.open(source) as before, pikepdf.open(out) as after:
            was, now = (p.pages[0].Contents.read_bytes().split() for p in (before, after))
        assert now == [new.encode() if word == b"brave" else word for word in was]

    @pytest.mark.parametrize("new", ["courageous", "BRAVE", ""])
    @pytest.mark.parametrize(
        "stream",
        [
            pytest.param(LINE.replace("72 700 Td", f"1 0 0 1 {HUGE} 700 Tm"), id="x"),
            pytest.param(LINE.replace("72 700 Td", f"1 0 0 1 72 {HUGE} Tm"), id="y"),
            pytest.param(LINE.replace("12 Tf", f"{HUGE} Tf"), id="font size"),
            pytest.param(
                LINE.replace("(Hello brave world today) Tj", f"[(Hello ) {HUGE} (brave)] TJ"),
                id="spacing in front of the word",
            ),
            pytest.param(
                f"q {LARGE} 0 0 {LARGE} 0 0 cm " + LINE.replace("12 Tf", f"{LARGE} Tf"),
                id="numbers too large to multiply",
            ),
        ],
    )
    def test_text_that_stands_nowhere_is_refused(
        self, tmp_path: Path, stream: str, new: str
    ) -> None:
        source = _damaged(tmp_path, stream)
        with pytest.raises(PDFEditError):
            replace(source, find(source, "brave")[0], new, str(tmp_path / "out.pdf"))

    @pytest.mark.parametrize("new", ["courageous", "BRAVE", ""])
    def test_a_line_that_leads_nowhere_stays_as_it_is(self, tmp_path: Path, new: str) -> None:
        """What stands behind the word moves, unless its place is no place."""
        source = _damaged(
            tmp_path, f"BT /F1 12 Tf 72 700 Td (a brave) Tj 40 0 Td (day) Tj 0 {HUGE} Td (x) Tj ET"
        )
        out = str(tmp_path / "out.pdf")
        assert replace_all(source, "brave", new, out)[0].success
        with pikepdf.open(out) as pdf:
            assert f"0 {HUGE} Td".encode() in pdf.pages[0].Contents.read_bytes()

    @pytest.mark.parametrize("new", ["courageous", ""])
    def test_text_pressed_to_nothing_is_refused(self, tmp_path: Path, new: str) -> None:
        source = _damaged(tmp_path, "0 0 0 0 0 0 cm " + LINE.replace("12 Tf", f"{HUGE} Tf"))
        results = replace_all(source, "brave", new, str(tmp_path / "out.pdf"))
        assert [r.success for r in results] == [False]

    def test_a_failed_edit_leaves_nothing_behind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A match on two lines is written line by line, so half of it can fail."""
        source = _damaged(
            tmp_path,
            "BT /F1 12 Tf 72 700 Td (this is the brave) Tj 0 -14 Td (world of today) Tj "
            "0 -26 Td (and more of the brave) Tj 0 -14 Td (world and its end) Tj ET",
            Annots="[<< /Type /Annot /Subtype /Link /Rect [72 643 101 657] >>]",
        )
        whole = placement._Edit.on_one_line

        def fail_at_the_line_end(
            self: placement._Edit, characters: list[object], *rest: object, **more: object
        ) -> object:
            if characters[0].page_y == pytest.approx(660):  # type: ignore[attr-defined]
                raise OperatorError("this half fails")
            return whole(self, characters, *rest, **more)  # type: ignore[arg-type]

        monkeypatch.setattr(placement._Edit, "on_one_line", fail_at_the_line_end)
        out = str(tmp_path / "out.pdf")
        results = replace_all(source, "brave\nworld", "courageous continent", out, reflow=False)
        assert [r.success for r in results] == [True, False]
        shown = get_text(out)
        assert "this is the courageous\ncontinent of today" in shown
        assert "and more of the brave\nworld and its end" in shown
        with pikepdf.open(out) as pdf:
            place = [float(v) for v in pdf.pages[0].obj["/Annots"][0]["/Rect"]]
        assert place == [72, 643, 101, 657]

    def test_new_letters_are_seen_where_the_old_ones_had_no_width(self, tmp_path: Path) -> None:
        """Rotated text is fitted into the room of the old word, unless that had none."""
        source = _damaged(tmp_path, LINE.replace("72 700 Td", "0 1 -1 0 72 400 Tm"))
        with pikepdf.open(source, allow_overwriting_input=True) as pdf:
            font = pdf.pages[0].obj["/Resources"]["/Font"]["/F1"]
            listed = [0 if chr(code) in "brave" else 500 for code in range(32, 127)]
            font["/FirstChar"], font["/LastChar"] = 32, 126
            font["/Widths"] = pikepdf.Array(listed)
            pdf.save(source)
        out = str(tmp_path / "out.pdf")
        assert replace(source, find(source, "brave")[0], "BOLD", out, reflow=False).success
        with pikepdf.open(out) as pdf:
            stream = pikepdf.parse_content_stream(pdf.pages[0])
            scales = [float(i.operands[0]) for i in stream if str(i.operator) == "Tz"]
        assert all(scale == 100 for scale in scales)

    @pytest.mark.parametrize("value", ["/X", "[1]", HUGE])
    def test_a_default_width_that_is_none_counts_as_missing(self, value: str) -> None:
        cid_font = pikepdf.Object.parse(f"<< /DW {value} /W [1 [300]] >>".encode())
        assert parse_cid_widths(cid_font).width_of(2) == 1000
        simple = f"<< /Widths [300] /FirstChar 32 /FontDescriptor << /MissingWidth {value} >> >>"
        assert parse_simple_widths(pikepdf.Object.parse(simple.encode())).width_of(2) == 600

    def test_a_range_of_widths_ends_with_the_last_code_there_is(self) -> None:
        """Twenty million entries would take more than a gigabyte."""
        widths = parse_cid_widths(pikepdf.Object.parse(b"<< /W [-20000000 20000000 500] >>"))
        assert len(widths) == 0x10000
        assert widths.width_of(0xFFFF) == 500

    def test_a_table_of_widths_that_repeats_itself_is_not_read_to_the_end(self) -> None:
        """A thousand times every code there is: a few hundred bytes, compressed."""
        table = pikepdf.Object.parse(b"<< /W [" + b"0 65535 500 " * 1000 + b"] >>")
        start = time.perf_counter()
        assert parse_cid_widths(table).width_of(7) == 500
        assert time.perf_counter() - start < 2
