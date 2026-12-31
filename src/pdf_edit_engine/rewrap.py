"""Rewrap module — carry words over to the next line when an edit needs the room.

``placement`` keeps an edit on its line. When the line is full, the words at its
end belong on the next one, and so on to the end of the paragraph. This module
decides which words go where. It moves the glyphs that are on the page, each
with its own font, size and colour, instead of setting the paragraph anew, so
bold words, links and underlines come along.

It would rather do nothing than guess. Two lines belong together only when the
text says so: the first reaches an edge that is known (the margin, the next
column, a frame) and the second goes on in small letters. Lines of about the same
length are no proof: the points of a list, the dishes of a menu and the cells of a
table look like that too. Only text that visibly runs on, justified or with a
sentence that ends inside a line, is trusted to show where its column ends. And
whenever something in the paragraph cannot be placed with certainty (a formula, a
picture, a link that would break in two, no free line below, a script written from
right to left) it returns ``None`` and the edit stays on its line.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from pdf_edit_engine.pagetext import (
    CLEARANCE,
    EPS,
    ZERO,
    Change,
    Drawn,
    Key,
    NewText,
    PageText,
    Row,
    Run,
    Show,
    Token,
    Vec,
    can_move,
    glyph_length,
    link_box,
    links,
    notes,
    shift_drawing,
    shift_link,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    import pikepdf

    from pdf_edit_engine.encoding import FontResolver, FontResolverCache
    from pdf_edit_engine.widths import GlyphWidthCache

# Distances in ems.
_MIN_LEADING, _MAX_LEADING = 0.9, 2.6
_SAME_LEFT = 0.3
_MAX_INDENT = 4.0
_WORD_GAP = 0.15  # letters further apart than this are two words
_MIN_COLUMN = 15.0  # narrower blocks are lists and addresses, not wrapped text
_DEFAULT_LEADING = 1.4
_AIR_BELOW = 0.55  # under the baseline of a new line, before whatever comes next
_SHORT = 0.6  # of the column: a line that is not full
_WIDOW = 4  # letters; a last line of one word no longer than this is worth a note
_CELL = 8.0  # text beside the line that is narrower than this is a table's
_TABLE_STEP = 1.7  # lines with text beside them that are further apart are, too
_MARKER = 3.0  # a bullet or a number stands no further to the left

_SENTENCE_END = frozenset(".!?:")
_FULL_STOPS = frozenset("\u0964\u3002\uff01\uff1f")  # of scripts without capital letters
_BULLETS = frozenset(
    "-\u2010\u2011\u2012\u2013\u2014*\u00b7\u2022\u2023\u2043\u25aa\u25ab\u25cf\u25cb\u25e6\u25a0\u25a1\u2713\u2192"
)
_HYPHENS = frozenset("-\u00ad\u2010")
_COUNT = re.compile(r"\(?(\d{1,3}|[A-Za-z]|[ivxIVX]{2,4})[.)]")

_NO_KEY: Key = (0, None, 0)

_Cell = tuple[Token, Show]


@dataclass(slots=True)
class _Atom:
    """One glyph to place: kept (``token``) or new."""

    raw: bytes
    width: float
    advance: float
    blank: bool
    token: Token | None = None
    row: int = 0


@dataclass(slots=True)
class _Word:
    """Letters that stay together, and the blanks behind them."""

    letters: list[_Atom] = field(default_factory=list)
    blanks: list[_Atom] = field(default_factory=list)
    offsets: list[float] = field(default_factory=list)  # of letters, then blanks
    width: float = 0.0
    space: float = 0.0  # to the next word on the same line
    starts_row: int | None = None  # the row it was the first word of


def rewrap(
    text: PageText,
    page: pikepdf.Page,
    matched: list[Token],
    codes: bytes,
    show: Show,
    limit: float,
    resolver: FontResolver,
    resolver_cache: FontResolverCache,
    width_cache: GlyphWidthCache,
    *,
    dry_run: bool = False,
) -> tuple[Change, dict[int, list[Any]]] | None:
    """Fit new text into its paragraph by moving words from line to line.

    Args:
        text: The page as read by ``placement``.
        page: The page object.
        matched: Glyphs the new text replaces, in reading order.
        codes: The new text, encoded.
        show: Show operator of the first matched glyph.
        limit: Right edge the line must not pass.
        resolver: Resolver of the new text's font.
        resolver_cache: Font resolver cache.
        width_cache: Glyph width cache.
        dry_run: Leave the links of the page where they are.

    Returns:
        The change to write and the instructions of moved drawings; ``None``
        when nothing has to change lines, or when it cannot be done safely.
    """
    job = _Rewrap(text, page, show, limit, resolver, resolver_cache, width_cache)
    return job.run(matched, codes, dry_run)


def column_edge(
    text: PageText,
    page: pikepdf.Page,
    matched: list[Token],
    show: Show,
    limit: float,
    resolver: FontResolver,
    resolver_cache: FontResolverCache,
    width_cache: GlyphWidthCache,
) -> float:
    """Right edge of the column the matched glyphs stand in: ``limit`` or less."""
    job = _Rewrap(text, page, show, limit, resolver, resolver_cache, width_cache)
    return job.edge(matched)


def plain_lines(
    text: PageText,
    page: pikepdf.Page,
    matched: list[Token],
    show: Show,
    limit: float,
    resolver: FontResolver,
    resolver_cache: FontResolverCache,
    width_cache: GlyphWidthCache,
) -> list[float] | None:
    """The baselines of the paragraph; ``None`` unless each line is one piece in one font."""
    job = _Rewrap(text, page, show, limit, resolver, resolver_cache, width_cache)
    return job.plain_lines(matched)


class _Rewrap:
    def __init__(
        self,
        text: PageText,
        page: pikepdf.Page,
        show: Show,
        limit: float,
        resolver: FontResolver,
        resolver_cache: FontResolverCache,
        width_cache: GlyphWidthCache,
    ) -> None:
        self._text = text
        self._page = page
        self._show = show
        self._em = show.height
        self._limit = limit
        self._resolver = resolver
        self._resolver_cache = resolver_cache
        self._width_cache = width_cache
        self._decoded: dict[tuple[str, bytes], str] = {}
        self._space = self._space_width()
        self._justified = False
        self._columns = text.columns(show.height)
        self._lines_above: list[Row] = []  # of the paragraph, down to the edited one
        self._setting_anew = False

    def run(
        self, matched: list[Token], codes: bytes, dry_run: bool
    ) -> tuple[Change, dict[int, list[Any]]] | None:
        rows, leading = self._paragraph(matched)
        if not rows or any(t.leftwards for row in rows for t, _ in row.cells):
            return None
        mine = {t.key for row in rows for t, _ in row.cells}
        if any(t.key not in mine for t in matched):
            return None  # the match runs over the end of the paragraph
        words = self._words(rows, matched, codes)
        placed = self._lay_out(rows, words)
        if placed is None:
            return None
        crossed = any(atom.token is None or atom.row != row for atom, _, row in placed if row)
        if not crossed and self._on_one_row(matched, rows):
            return None  # it all fits where it is
        used = max(row for _, _, row in placed) + 1
        if used > len(rows) and self._limit - rows[0].left < _CELL * self._em:
            return None  # words stacked in a narrow gap are no paragraph
        lines = [row.y for row in rows[:used]]
        while len(lines) < used:
            lines.append(lines[-1] - leading)
        change = self._change(placed, rows, lines, matched)
        if change is not None and len(rows) <= used > 1:
            change.widow = self._widow([atom for atom, _, row in placed if row == used - 1])
        if change is None or not self._free(rows, lines, mine):
            return None
        patch = self._carry_drawings(rows, change, dry_run)
        return None if patch is None else (change, patch)

    def edge(self, matched: list[Token]) -> float:
        self._paragraph(matched)
        return self._limit

    def plain_lines(self, matched: list[Token]) -> list[float] | None:
        self._setting_anew = True
        flowing, _ = self._paragraph(matched)
        lines = [*self._lines_above, *flowing]
        pieces = [{show.index: show for _, show in line.cells} for line in lines]
        fonts = {(show.font, show.size) for piece in pieces for show in piece.values()}
        if any(len(piece) != 1 for piece in pieces) or len(fonts) != 1:
            return None
        return [line.y for line in lines]

    # Finding the paragraph ───────────────────────────────────────────

    def _decode(self, token: Token, show: Show) -> str:
        key = (show.font, token.raw)
        if key not in self._decoded:
            try:
                resolver = self._resolver_cache.get_resolver(self._page, show.font)
                self._decoded[key] = resolver.decode(token.raw)
            except (KeyError, TypeError, ValueError):
                self._decoded[key] = ""
        return self._decoded[key]

    def _is_blank(self, token: Token, show: Show) -> bool:
        """True for a space a line may break at."""
        letter = self._decode(token, show)
        return letter.isspace() and letter != "\u00a0"

    def _last_letter(self, cells: list[_Cell]) -> str:
        letters = [self._decode(t, s) for t, s in cells if not self._is_blank(t, s)]
        return letters[-1][-1:] if letters else ""

    def _space_width(self) -> float:
        try:
            full, _ = glyph_length(
                self._resolver.encode(" "), self._show, self._page, self._width_cache
            )
        except KeyError:
            return 0.28 * self._em
        return full

    def _right(self, cells: list[_Cell]) -> float:
        """Where the last visible letter ends."""
        visible = [t for t, s in cells if not self._is_blank(t, s)] or [t for t, _ in cells]
        return max(t.x + t.width for t in visible)

    def _first_word(self, cells: list[_Cell]) -> tuple[str, float]:
        """The first word and its width."""
        start = end = cells[0][0].x
        word = ""
        for token, show in cells:
            if self._is_blank(token, show) or token.x - end > _WORD_GAP * self._em:
                break
            word += self._decode(token, show)
            end = token.x + token.width
        return word, end - start

    def _paragraph(self, matched: list[Token]) -> tuple[list[Row], float]:
        """The lines from the edited one down that its words may flow into, and the leading."""
        rows = self._text.rows(self._em)
        at, column = self._text.columns_at(matched[0], self._em)
        mine = self._columns[at][column]
        above = self._neighbours(mine, range(at - 1, -1, -1), up=True)
        below = self._neighbours(mine, range(at + 1, len(rows)), up=False)
        if above and below:
            # One leading per paragraph: the wider step is where it ends.
            wider = (above[0].y - mine.y) - (mine.y - below[0].y)
            if wider > 0.15 * self._em:
                above = []
            elif wider < -0.15 * self._em:
                below = []
        block = [*above[::-1], mine, *below]
        runs_on = self._is_justified(block) or any(self._ends_sentence_inside(r) for r in block)
        above, below = self._within_cell(mine, above, below, runs_on)
        block = [*above[::-1], mine, *below]
        joins = [self._goes_on(row) for row in block[1:]]
        full = max(
            (self._right(row.cells) for row, on in zip(block, joins, strict=False) if on),
            default=math.inf,
        )
        if runs_on:
            self._limit = min(self._limit, self._column(block, joins))

        replaced = {t.key for t in matched}
        flowing = [mine]
        for row in below:
            # Where the match itself runs on into the next line there is nothing to ask.
            inside = any(t.key in replaced for t, _ in row.cells)
            if not inside and self._parted(flowing[-1], row, full):
                break
            flowing.append(row)
        self._lines_above = []
        for row in above:
            if self._parted(row, (self._lines_above or flowing)[0], full):
                break
            self._lines_above.insert(0, row)
        if len(block) > 1:
            n = next(i for i, row in enumerate(block) if row is flowing[-1])
            leading = block[n - 1].y - block[n].y if n else block[0].y - block[1].y
        elif _MIN_LEADING * self._em <= self._show.leading <= _MAX_LEADING * self._em:
            leading = self._show.leading
        else:
            leading = self._usual_leading(rows)
        self._justified = self._is_justified(block)
        if self._justified:
            self._limit = min(self._limit, self._right(block[0].cells) + EPS)
        return flowing, leading

    def _usual_leading(self, rows: list[Row]) -> float:
        """The most common distance between two lines of this size on the page."""
        steps: dict[float, int] = {}
        for upper, lower in zip(rows, rows[1:], strict=False):
            if abs(upper.cells[0][1].height - self._em) > 0.1 * self._em:
                continue
            step = round(upper.y - lower.y, 1)
            if _MIN_LEADING * self._em <= step <= 2.0 * self._em:
                steps[step] = steps.get(step, 0) + 1
        if not steps:
            return _DEFAULT_LEADING * self._em
        return max(steps, key=lambda step: (steps[step], -step))

    def _is_justified(self, block: list[Row]) -> bool:
        """True when all lines but the last end at the very same place, by wider spaces."""
        ends = [self._right(row.cells) for row in block[:-1]]
        if len(ends) < 2 or max(ends) - min(ends) > 0.05 * self._em:
            return False
        spaces = [self._mean_space(row) for row in block[:-1]]
        return max(spaces) - min(spaces) > 0.02 * self._em

    def _mean_space(self, row: Row) -> float:
        """The mean distance between two words of the line."""
        letters = [t for t, _ in row.cells if not t.blank]
        gaps = [b.x - a.x - a.width for a, b in pairwise(letters)]
        gaps = [gap for gap in gaps if gap > _WORD_GAP * self._em]
        return sum(gaps) / len(gaps) if gaps else 0.0

    def _ends_sentence_inside(self, row: Row) -> bool:
        """True when a sentence ends in the line and another one starts: running text."""
        words = self._line_text(row).split()
        for word, following in pairwise(words):
            if word[-1] in _FULL_STOPS:
                return True
            # Not "R. Kumar", "No. 5" or "St. Mary".
            whole = word[-1] in ".!?" and len(word) > 3 and word[-4:-1].islower()
            if whole and following[0].isupper():
                return True
        return False

    def _line_text(self, row: Row) -> str:
        """The line as text, with a space where there is only the distance of one."""
        text, before = "", row.cells[0][0]
        for token, show in row.cells:
            if token.x - before.x - before.width > _WORD_GAP * self._em:
                text += " "
            text += self._decode(token, show)
            before = token
        return text

    def _parted(self, before: Row, row: Row, full: float) -> bool:
        """True when ``row`` does not go on with what ``before`` says.

        ``full`` is where a line of this paragraph is known to have been full.
        """
        if self._setting_anew and self._goes_on(row):
            return False  # all lines are broken anew, those that ended early as well
        end = self._right(before.cells)
        earlier = self._text.earlier_end(row.cells[0][0], self._em)
        if earlier is not None:
            end = min(end, earlier)  # an edit before this one may have filled the line
        needs = end + self._space + self._first_word(row.cells)[1]
        short = self._right(row.cells) - row.left < _SHORT * (self._limit - row.left)
        sentence_ends = self._last_letter(before.cells) in _SENTENCE_END
        return (
            self._ruled_off(before, row)
            or needs <= self._limit  # it would have fitted: the line was ended on purpose
            or (short and sentence_ends)  # as likely a line of its own ("Total")
            or self._starts_point(row)
            # A capital letter goes on only where the column is known to end here.
            or (not self._goes_on(row) and needs <= full)
        )

    def _ruled_off(self, before: Row, row: Row) -> bool:
        """True when a rule or the edge of a box lies between the two lines."""
        em = self._em
        left, right = min(before.left, row.left), max(before.right, row.right)
        for box in self._text.drawn:
            if box.x0 > left + 0.5 * em or box.x1 < right - 0.5 * em:
                continue
            # An underline stands closer to its words than this.
            if any(row.y + 0.6 * em <= y <= before.y - 0.22 * em for y in (box.y0, box.y1)):
                return True
        return False

    def _goes_on(self, row: Row) -> bool:
        """True when the line starts in the middle of a sentence: with a small letter."""
        first = self._first_word(row.cells)[0][:1]
        small = first.islower() or (first.isalpha() and first.lower() == first.upper())
        return small and not self._starts_point(row)

    def _starts_point(self, row: Row) -> bool:
        """True for a line with a bullet or a number of its own, in the text or beside it."""
        word = self._first_word(row.cells)[0]
        if word[:1] in _BULLETS or _COUNT.fullmatch(word):
            return True
        reach, left = _MARKER * self._em, row.left - EPS
        at, _ = self._text.columns_at(row.cells[0][0], self._em)
        for column in self._columns[at]:
            if column.right <= left and left - column.right <= reach and len(column.cells) <= 4:
                return True
        for box in self._text.drawn:
            small = max(box.x1 - box.x0, box.y1 - box.y0) <= 0.7 * self._em
            beside = box.x1 <= left and left - box.x1 <= reach
            if small and beside and row.y - 0.1 * self._em <= box.y0 <= row.y + 0.7 * self._em:
                return True
        return False

    def _within_cell(
        self, mine: Row, above: list[Row], below: list[Row], runs_on: bool
    ) -> tuple[list[Row], list[Row]]:
        """The lines above and below as far as they are in the same cell of a table.

        A line of a table has other cells beside it, and only the first line of
        a cell has. Two columns of text are told from a table by their width, and
        because their text runs on from line to line.
        """
        beside: dict[int, bool] = {}  # line of the block: all text beside it is narrow
        for row in (*above, mine, *below):
            at, own = self._text.columns_at(row.cells[0][0], self._em)
            others = [c for k, c in enumerate(self._columns[at]) if k != own]
            if others:
                beside[id(row)] = all(c.right - c.left < _CELL * self._em for c in others)
        steps = [a.y - b.y for a, b in ((mine, r) for r in below[:1])]
        steps += [a.y - mine.y for a in above[:1]]
        apart = bool(steps) and min(steps) > _TABLE_STEP * self._em
        narrow = 2 * sum(beside.values()) > len(beside)
        if not beside or (runs_on and not narrow and not apart):
            return above, below
        first_below = next((n for n, row in enumerate(below) if id(row) in beside), len(below))
        if id(mine) in beside:
            return [], below[:first_below]
        first_above = next((n for n, row in enumerate(above) if id(row) in beside), len(above))
        return above[: first_above + 1], below[:first_below]

    def _neighbours(self, start: Row, rows: range, *, up: bool) -> list[Row]:
        """Lines next to ``start`` that are set like it: same size, left edge and leading."""
        found: list[Row] = []
        last, step = start, 0.0
        right = self._right(start.cells)
        for n in rows:
            row = self._text.rows(self._em)[n]
            beside = [c for c in self._columns[n] if c.left < right]
            chain = next((c for c in beside if self._right(c.cells) > last.left), None)
            if chain is None:
                continue
            distance = abs(last.y - row.y)
            if not _MIN_LEADING * self._em <= distance <= _MAX_LEADING * self._em:
                break
            if step and abs(distance - step) > 0.15 * self._em:
                break
            if abs(chain.cells[0][1].height - self._em) > 0.1 * self._em:
                break
            first, second = (chain, last) if up else (last, chain)
            indent = (first.left - second.left) / self._em
            if abs(indent) > _SAME_LEFT:
                # Only a first line stands further in than the lines below it, or
                # further out. Whether they belong together the text has to say.
                if abs(indent) > _MAX_INDENT:
                    break
                if not (up or last is start or self._setting_anew):
                    break
            found.append(chain)
            step = distance
            if up and abs(indent) > _SAME_LEFT and not self._setting_anew:
                break
            last = chain
        return found

    def _column(self, block: list[Row], joins: list[bool]) -> float:
        """Right edge of the column, read off the lines that were wrapped in it.

        A line whose sentence goes on below ends because the next word did not
        fit, so the edge lies between the longest line and the shortest "line
        plus next word". Infinite when the lines do not say.
        """
        if len(block) < 3 or not any(joins):
            return math.inf
        ends = [self._right(row.cells) for row in block]
        longest = max(ends)
        shortest = min(
            end + self._space + self._first_word(row.cells)[1]
            for end, row, on in zip(ends, block[1:], joins, strict=False)
            if on
        )
        wide = longest - min(row.left for row in block) >= _MIN_COLUMN * self._em
        if not wide or shortest <= longest:
            return math.inf
        return min(longest + 0.5 * self._em, shortest - 0.01)

    # Words ───────────────────────────────────────────────────────────

    def _words(self, rows: list[Row], matched: list[Token], codes: bytes) -> list[_Word]:
        """The paragraph from the edited line on as words, the new text in place of the old."""
        gone = {t.key for t in matched}
        words = [_Word()]
        order = [(cell, n) for n, row in enumerate(rows) for cell in row.cells]
        previous: tuple[Token, int] | None = None

        def add(atom: _Atom, new_word: bool) -> None:
            word = words[-1]
            if (word.blanks and not atom.blank) or (new_word and (word.letters or word.blanks)):
                word = _Word()
                words.append(word)
            (word.blanks if atom.blank else word.letters).append(atom)

        for (token, show), row in order:
            split = False
            if previous is not None:
                before, before_row = previous
                split = (
                    row != before_row or token.x - (before.x + before.width) > _WORD_GAP * self._em
                )
            if token.key in gone:
                if token.key == matched[0].key:
                    for n, atom in enumerate(self._new_atoms(codes)):
                        add(atom, new_word=split and n == 0)
                previous = (token, row)
                continue
            atom = _Atom(
                token.raw,
                token.width,
                math.hypot(*token.advance),
                self._is_blank(token, show),
                token,
                row,
            )
            add(atom, new_word=split)
            if split and previous is not None and row != previous[1]:
                words[-1].starts_row = row
            previous = (token, row)
        self._measure(words, matched)
        return words

    def _new_atoms(self, codes: bytes) -> list[_Atom]:
        atoms: list[_Atom] = []
        size = self._show.byte_width
        for at in range(0, len(codes), size):
            raw = codes[at : at + size]
            advance, width = glyph_length(raw, self._show, self._page, self._width_cache)
            blank = self._is_blank(Token(_NO_KEY, raw, 0.0, 0.0, 0.0, 0.0, ZERO), self._show)
            atoms.append(_Atom(raw, width, advance, blank))
        return atoms

    def _measure(self, words: list[_Word], matched: list[Token]) -> None:
        """Place the letters within each word, and find the space behind it."""
        first, last = matched[0], matched[-1]

        def step(a: _Atom, b: _Atom) -> float:
            """From the start of ``a`` to the start of ``b``, kerning included."""
            if a.token is not None and b.token is not None and a.row == b.row:
                return b.token.x - a.token.x
            if a.token is not None and b.token is None:
                return first.x - a.token.x
            return a.advance

        for n, word in enumerate(words):
            pen = 0.0
            before: _Atom | None = None
            for atom in [*word.letters, *word.blanks]:
                if before is not None:
                    pen += step(before, atom)
                word.offsets.append(pen)
                before = atom
            if word.letters:
                end = len(word.letters) - 1
                word.width = word.offsets[end] + word.letters[end].width
            following = next((w.letters[0] for w in words[n + 1 : n + 2] if w.letters), None)
            word.space = self._space
            if before is None:
                continue
            if word.blanks:
                word.space = pen + before.width - word.width
            if self._justified or following is None:
                continue
            old, new = before.token, following.token
            if old is not None and (new is None or before.row == following.row):
                word.space = pen + step(before, following) - word.width
            elif old is None and new is not None and not word.blanks and new.y == last.y:
                word.space = new.x - (last.x + last.width)

    # Laying out ──────────────────────────────────────────────────────

    def _lay_out(
        self, rows: list[Row], words: list[_Word]
    ) -> list[tuple[_Atom, float, int]] | None:
        """Fill the lines from the edited one on.

        Stops where a line begins with the word it began with before: from
        there on nothing changes.
        """
        lines: list[list[_Word]] = [[]]
        x, settled = rows[0].left, False
        for word in words:
            fresh = not lines[-1]
            if not fresh and x + word.width > self._limit + EPS:
                lines.append([])
                x, fresh = self._left(rows, len(lines) - 1), True
            if fresh and word.starts_row == len(lines) - 1:
                settled = True
                break
            if word.width > self._limit - x + EPS:
                return None  # longer than a line
            lines[-1].append(word)
            x += word.width + word.space

        if any(self._hyphen_moves(a, b) for line in lines for a, b in pairwise(line)):
            return None
        placed: list[tuple[_Atom, float, int]] = []
        for row, line in enumerate(lines):
            x = left = self._left(rows, row)
            stretch = 0.0
            if self._justified and len(line) > 1 and (settled or row < len(lines) - 1):
                end = sum(w.width for w in line) + sum(w.space for w in line[:-1])
                stretch = max(0.0, self._limit - EPS - left - end) / (len(line) - 1)
            for word in line:
                for atom, offset in zip([*word.letters, *word.blanks], word.offsets, strict=True):
                    if (
                        atom.blank
                        and atom.token is None
                        and word is line[-1]
                        and line is not lines[-1]
                    ):
                        continue  # nobody needs a new space at the end of a line
                    placed.append((atom, x + offset, row))
                x += word.width + word.space + stretch
        return placed

    def _widow(self, line: list[_Atom]) -> str:
        """The word of a line that is one short word, else nothing."""
        words = "".join(self._read(atom) for atom in line).split()
        return words[0] if len(words) == 1 and len(words[0]) <= _WIDOW else ""

    def _read(self, atom: _Atom) -> str:
        if atom.token is not None:
            return self._decode(atom.token, self._text.shows[atom.token.key[0]])
        return self._decode(Token(_NO_KEY, atom.raw, 0.0, 0.0, 0.0, 0.0, ZERO), self._show)

    def _hyphen_moves(self, word: _Word, following: _Word) -> bool:
        """True for a word that was parted at the end of a line and would now stand in one.

        Whether "communi-cation" keeps its hyphen the page does not say.
        """
        if not word.letters or word.letters[-1].token is None or following.starts_row is None:
            return False
        return self._read(word.letters[-1]) in _HYPHENS

    def _left(self, rows: list[Row], row: int) -> float:
        return rows[min(row, len(rows) - 1)].left

    def _on_one_row(self, matched: list[Token], rows: list[Row]) -> bool:
        first = {t.key for t, _ in rows[0].cells}
        return all(t.key in first for t in matched)

    def _change(
        self,
        placed: list[tuple[_Atom, float, int]],
        rows: list[Row],
        lines: list[float],
        matched: list[Token],
    ) -> Change | None:
        change = Change(drop={t.key for t in matched})
        runs: list[Run] = []
        base = matched[0].y - rows[0].y  # the match may itself be raised
        first = matched[0].key
        for atom, x, row in placed:
            if atom.token is None:
                y = lines[row] + base
                if runs and runs[-1].y == y and abs(runs[-1].x + runs[-1].length - x) <= EPS:
                    runs[-1].raw += atom.raw
                    runs[-1].length += atom.advance
                else:
                    runs.append(Run(atom.raw, x, y, atom.advance))
                continue
            by = (x - atom.token.x, lines[row] - rows[atom.row].y)
            if math.hypot(*by) > EPS:
                change.move[atom.token.key] = by
        change.new = NewText(first, runs)
        return change

    # What else is there ──────────────────────────────────────────────

    def _free(self, rows: list[Row], lines: list[float], mine: set[Key]) -> bool:
        """True when nothing foreign stands on the lines the paragraph will take."""
        em = self._em
        left = min(row.left for row in rows)
        new_line = len(lines) > len(rows)
        bottom, top = lines[-1] - (_AIR_BELOW if new_line else 0.2) * em, lines[0] + 0.65 * em
        for show in self._text.shows.values():
            for token in show.glyphs():
                if token.key in mine or token.x >= self._limit or token.x + token.width <= left:
                    continue
                if token.y + 0.65 * show.height > bottom and token.y - 0.15 * show.height < top:
                    return False
        if not new_line:
            return True
        page = [float(v) for v in self._page.cropbox]
        if bottom < max(page[1], self._show.clip_bottom):
            return False
        for box in [*self._text.drawn, *notes(self._page)]:
            beside = box.x0 >= self._limit + CLEARANCE * em or box.x1 <= left
            under = box.y1 <= bottom or box.y0 >= lines[len(rows) - 1] - 0.35 * em
            around = box.y0 <= bottom and box.y1 >= lines[0]
            holds = around and box.x0 <= left and box.x1 >= self._limit
            if not beside and not under and not holds:
                return False
        return True

    def _carry_drawings(
        self, rows: list[Row], change: Change, dry_run: bool
    ) -> dict[int, list[Any]] | None:
        """Move underlines, backgrounds and links with the words they belong to."""
        patch: dict[int, list[Any]] = {}
        moved_links: list[tuple[Any, Vec]] = []
        for box in self._text.drawn:
            by = self._move_of(box, rows, change)
            if by is None:
                return None
            if math.hypot(*by) > EPS:
                if not can_move(self._text, box):
                    return None
                patch.update(shift_drawing(self._text, box, _plus(by[0]), _plus(by[1])))
        for link in links(self._page):
            by = self._move_of(link_box(link), rows, change)
            if by is None:
                return None
            moved_links.append((link, by))
        if dry_run:
            return patch
        for link, by in moved_links:
            if math.hypot(*by) > EPS:
                shift_link(link, _plus(by[0]), _plus(by[1]))
        return patch

    def _move_of(self, box: Drawn, rows: list[Row], change: Change) -> Vec | None:
        """The one move of all words ``box`` belongs to; ``None`` when they part."""
        em = self._em
        left = min(row.left for row in rows)
        right = max(self._right(row.cells) for row in rows)
        if box.x1 <= left - 0.5 * em or box.x0 >= right + 0.5 * em:
            return (0.0, 0.0)
        if box.x0 <= left + EPS and box.x1 >= right - EPS and box.y1 - box.y0 > 2 * em:
            return (0.0, 0.0)  # a frame or background around the paragraph
        moves: set[Vec] = set()
        for row in rows:
            if box.y1 < row.y - 0.35 * em or box.y0 > row.y + 0.75 * em:
                continue
            for token, _ in row.cells:
                if box.x0 <= token.x + 0.5 * token.width <= box.x1:
                    if token.key in change.drop:
                        return None  # its new width is not known here
                    dx, dy = change.move.get(token.key, (0.0, 0.0))
                    moves.add((round(dx, 2), round(dy, 2)))
        if len(moves) > 1:
            return None
        return moves.pop() if moves else (0.0, 0.0)


def _plus(by: float) -> Callable[[float], float]:
    return lambda value: value + by
