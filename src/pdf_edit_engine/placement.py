"""Placement module — where the words of an edited line go.

One rule decides everything here: new words keep the width their font gives
them, the words that follow them in the same sentence move along, and
everything else on the page stays exactly where it was. When the line is full,
``rewrap`` carries words over to the next one. Squeezing the new words (``Tz``)
is what is left when that is not possible either, and then only as much as
needed.
"""

from __future__ import annotations

import math
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from pdf_edit_engine.errors import OperatorError
from pdf_edit_engine.pagetext import (
    CLEARANCE,
    EPS,
    SENTENCE_GAP,
    ZERO,
    Bundle,
    Change,
    Drawn,
    Instruction,
    Key,
    Linear,
    NewText,
    PageOps,
    PageText,
    Run,
    Show,
    Token,
    Vec,
    can_move,
    glyph_length,
    instructions,
    link_box,
    links,
    near,
    read_page,
    right_edge,
    sheet,
    shift_drawing,
    shift_link,
    without_glyphs,
    write_change,
)
from pdf_edit_engine.rewrap import column_edge, plain_lines, rewrap

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    import pikepdf

    from pdf_edit_engine.encoding import FontResolver, FontResolverCache
    from pdf_edit_engine.models import TextCharacter
    from pdf_edit_engine.widths import GlyphWidthCache

_Ops = list[Any]

_TIED = 0.5  # ems an underline or a background may reach past its text
_WORD_GAP = 0.15  # ems; letters further apart than this are two words
_COLUMN_AIR = SENTENCE_GAP + 0.05  # ems kept in front of other text, or it reads as one
_NUMBER = 8.0  # ems; what is longer is no number in a column of numbers
_ALIGNED = 0.2  # points two edges may differ and still be one line down the page


@dataclass(frozen=True)
class Placement:
    """What :func:`place_text` did, in page units.

    Attributes:
        old_width: Width the matched text had.
        new_width: Width of the new text at its natural spacing.
        squeeze: Horizontal scale in percent when the line had to be set
            tighter to fit, else ``None``.
        rotated: Linear part of the text matrix when the line is not upright on
            the page and following text was therefore left alone, else ``None``.
        rewrapped: Words were carried over to another line.
        right: Where the new text would end at its natural width.
        widow: A short word that stands alone on the last line after a re-wrap.
    """

    old_width: float
    new_width: float
    squeeze: float | None = None
    rotated: Linear | None = None
    rewrapped: bool = False
    right: float = 0.0
    widow: str = ""


def place_text(
    ops: _Ops,
    page: pikepdf.Page,
    characters: list[TextCharacter],
    new_text: str,
    resolver: FontResolver,
    width_cache: GlyphWidthCache,
    resolver_cache: FontResolverCache,
    *,
    rewrap_allowed: bool = False,
    observed: list[str] | None = None,
) -> Placement:
    """Replace matched characters in ``ops`` and put everything where it belongs.

    Args:
        ops: Instructions of the page; changed in place, slot by slot.
        page: The page, for its fonts, size and links.
        characters: The matched characters, as ``find`` returned them.
        new_text: Non-empty replacement, encodable with ``resolver``.
        resolver: Resolver of the font of the first matched character.
        width_cache: Glyph width cache.
        resolver_cache: Font resolver cache.
        rewrap_allowed: Words may move to the next line when theirs is full.
        observed: Collects ligatures the encoder chose (see ``encode``).

    Returns:
        What was done, for the fidelity report.
    """
    edit = _Edit(ops, page, resolver, width_cache, resolver_cache, observed)
    with _all_or_nothing(ops, page):
        lines = _split_lines(characters)
        if len(lines) == 1:
            parts = share_among_columns(characters, new_text)
            if parts is None:
                raise OperatorError("the match runs over several columns")
            if len(parts) == 1:
                return edit.on_one_line(*parts[0], rewrap_allowed)
        elif rewrap_allowed and (whole := edit.over_several_lines(characters, new_text)):
            return whole
        else:
            parts = list(zip(lines, _split_text(new_text, lines), strict=True))
        # Last part first: what an edit moves always comes after it.
        done = [edit.on_one_line(chars, piece, False) for chars, piece in parts[::-1]]
    return Placement(
        old_width=sum(d.old_width for d in done),
        new_width=sum(d.new_width for d in done),
        squeeze=min((d.squeeze for d in done if d.squeeze is not None), default=None),
        rotated=next((d.rotated for d in done if d.rotated is not None), None),
        right=max(d.right for d in done),
    )


@contextmanager
def _all_or_nothing(ops: _Ops, page: pikepdf.Page) -> Iterator[None]:
    """Put the page back as it was when an edit fails half way.

    Callers go on with the other edits of the page and save it.
    """
    before = list(ops)
    places = [(link, link["/Rect"], link.get("/QuadPoints")) for link in links(page)]
    try:
        yield
    except Exception:
        ops[:] = before
        for link, area, quads in places:
            link["/Rect"] = area
            if quads is not None:
                link["/QuadPoints"] = quads
        raise


def share_among_columns(
    characters: list[TextCharacter], new_text: str
) -> list[tuple[list[TextCharacter], str]] | None:
    """The new text for a match on one line, shared among the columns it runs over.

    ``find`` reads "Payment 104" out of a table of contents although the two
    stand far apart. Each word keeps its column: what is the same at either end
    stays where it is, and otherwise words are shared one for one.

    Returns:
        The characters to replace and their text, column by column, left out
        where nothing changes; ``None`` when nobody can tell which word goes where.
    """
    columns = [[characters[0]]]
    for before, ch in pairwise(characters):
        gap = ch.page_x - before.page_x - before.width
        # Behind a space glyph a gap is as likely a justified line pulled apart.
        limit = SENTENCE_GAP * (4 if before.unicode_char.isspace() else 1)
        if gap > limit * ch.height and ch.height > 0:
            columns.append([])
        columns[-1].append(ch)
    if len(columns) == 1 or not new_text:
        return [(characters, new_text)]

    old = [_read_out(column) for column in columns]
    new: list[str | None] = [None] * len(old)
    first, last, rest = 0, len(old) - 1, new_text
    while first < last and rest.endswith(" " + old[last]):
        rest, last = rest[: -len(old[last]) - 1], last - 1
    while first < last and rest.startswith(old[first] + " "):
        rest, first = rest[len(old[first]) + 1 :], first + 1
    if first == last:
        new[first] = rest
    else:
        words, counts = rest.split(" "), [len(text.split()) for text in old[first : last + 1]]
        if len(words) != sum(counts):
            return None
        for n, count in enumerate(counts, first):
            new[n], words = " ".join(words[:count]), words[count:]
    return [
        (column, text)
        for column, text, was in zip(columns, new, old, strict=True)
        if text is not None and text != was
    ] or [(columns[0], old[0])]


def _read_out(characters: list[TextCharacter]) -> str:
    """The characters as text, with a space where there is only the distance of one."""
    text = characters[0].unicode_char
    for before, ch in pairwise(characters):
        if ch.page_x - before.page_x - before.width > _WORD_GAP * ch.height:
            text += " "
        text += ch.unicode_char
    return " ".join(text.split())


def with_cut_letters(
    ops: _Ops,
    page: pikepdf.Page,
    characters: list[TextCharacter],
    new_text: str,
    resolver: FontResolver,
    width_cache: GlyphWidthCache,
    resolver_cache: FontResolverCache,
) -> str:
    """``new_text`` with the letters that stay of a glyph the match cuts through.

    "of" in "office" ends inside the one glyph many fonts have for "ffi". That
    glyph can only go as a whole, so its last two letters are written anew.
    """
    if not resolver.joins_letters:
        return new_text
    edit = _Edit(ops, page, resolver, width_cache, resolver_cache, None)
    before, behind = edit.cut_letters(characters)
    return before + new_text + behind


def delete_text(
    ops: _Ops,
    page: pikepdf.Page,
    characters: list[TextCharacter],
    resolver: FontResolver,
    width_cache: GlyphWidthCache,
    resolver_cache: FontResolverCache,
) -> bool:
    """Take matched characters out of ``ops``; text placed after them stays put.

    Returns:
        True when the page, read again, shows everything but those characters.
        If not, ``ops`` is what it was.
    """
    before = list(ops)
    deleted = _Edit(ops, page, resolver, width_cache, resolver_cache, None).delete(characters)
    if not deleted:
        ops[:] = before
    return deleted


def stays_on_its_line(
    ops: _Ops,
    page: pikepdf.Page,
    characters: list[TextCharacter],
    growth: float,
    resolver: FontResolver,
    width_cache: GlyphWidthCache,
    resolver_cache: FontResolverCache,
) -> bool:
    """True when a match that gets ``growth`` longer is no matter for its paragraph.

    Either the line has the room, or there is no paragraph: other columns stand
    on the same line.
    """
    edit = _Edit(ops, page, resolver, width_cache, resolver_cache, None)
    return edit.stays(characters, growth)


def can_carry_over(
    ops: _Ops,
    page: pikepdf.Page,
    characters: list[TextCharacter],
    new_text: str,
    resolver: FontResolver,
    width_cache: GlyphWidthCache,
    resolver_cache: FontResolverCache,
) -> bool:
    """True when :func:`place_text` can move words to the next line to make room."""
    edit = _Edit(ops, page, resolver, width_cache, resolver_cache, None)
    return edit.can_carry_over(characters, new_text)


def plain_paragraph(
    ops: _Ops,
    page: pikepdf.Page,
    characters: list[TextCharacter],
    resolver: FontResolver,
    width_cache: GlyphWidthCache,
    resolver_cache: FontResolverCache,
) -> list[float] | None:
    """The baselines of the paragraph the match stands in, top to bottom.

    ``None`` unless its lines are one operator each, all in one font: only such a
    paragraph can be set anew without losing something.
    """
    edit = _Edit(ops, page, resolver, width_cache, resolver_cache, None)
    return edit.plain_paragraph(characters)


def _split_lines(characters: list[TextCharacter]) -> list[list[TextCharacter]]:
    """Group matched characters by the line of text they stand on."""
    lines = [[characters[0]]]
    for ch in characters[1:]:
        first = lines[-1][0]
        # Off the line by half a letter, whichever way the line runs: compare
        # against the direction the first two characters of the line give.
        dx, dy = ch.page_x - first.page_x, ch.page_y - first.page_y
        ahead = lines[-1][-1]
        ax, ay = ahead.page_x - first.page_x, ahead.page_y - first.page_y
        length = math.hypot(ax, ay)
        off = abs(dx * ay - dy * ax) / length if length > 1e-6 else 0.0
        if length <= 1e-6 and len(lines[-1]) == 1:
            off = min(abs(dx), abs(dy))
        if off > 0.5 * first.height:
            lines.append([ch])
        else:
            lines[-1].append(ch)
    return lines


def _split_text(new_text: str, lines: list[list[TextCharacter]]) -> list[str]:
    """Share the new text among the lines the old text stood on, at its spaces."""
    if len(lines) == 1:
        return [new_text]
    words = new_text.split(" ")
    total = sum(len(line) for line in lines)
    pieces: list[str] = []
    for n, line in enumerate(lines):
        if n == len(lines) - 1:
            pieces.append(" ".join(words))
            break
        share = len(new_text) * len(line) / total
        count = 1 if words else 0
        while count < len(words) and len(" ".join(words[: count + 1])) <= share + 1:
            count += 1
        pieces.append(" ".join(words[:count]))
        words = words[count:]
    return pieces


class _Edit:
    """One replacement on one page."""

    def __init__(
        self,
        ops: _Ops,
        page: pikepdf.Page,
        resolver: FontResolver,
        width_cache: GlyphWidthCache,
        resolver_cache: FontResolverCache,
        observed: list[str] | None,
    ) -> None:
        self._ops = ops
        self._page = page
        self._resolver = resolver
        self._width_cache = width_cache
        self._resolver_cache = resolver_cache
        self._observed = observed
        self._flat: _Ops = []
        self._slots: list[int] = []  # slot in ``ops`` of each flat instruction

    def _read(self) -> PageText:
        """Read the page as it is now, edits made so far included."""
        self._flat, self._slots = [], []
        for slot, inst in enumerate(self._ops):
            if not isinstance(inst, (Instruction, Bundle)):
                inst = self._ops[slot] = instructions([inst])[0]
            for one in inst if isinstance(inst, Bundle) else [inst]:
                self._flat.append(one)
                self._slots.append(slot)
        text = read_page(self._flat, self._page, self._resolver_cache, self._width_cache)
        if isinstance(self._ops, PageOps):
            if self._ops.first is None:
                self._ops.first = (text, self._slots)
            else:
                text.earlier = (*self._ops.first, self._slots)
        return text

    def _write(self, patch: dict[int, list[Any]]) -> None:
        """Put changed instructions back into their slots."""
        touched = {self._slots[i] for i in patch}
        contents: dict[int, list[Any]] = {slot: [] for slot in touched}
        for i, slot in enumerate(self._slots):
            if slot in touched:
                contents[slot] += patch.get(i, [self._flat[i]])
        for slot, written in contents.items():
            self._ops[slot] = written[0] if len(written) == 1 else Bundle(written)

    def _encode(self, new_text: str) -> bytes:
        return self._resolver.encode(new_text, _observed=self._observed) if new_text else b""

    def _find(self, text: PageText, characters: list[TextCharacter]) -> list[Token]:
        """The glyphs behind the matched characters, in reading order.

        Raises:
            OperatorError: If the page no longer shows the match there.
        """
        first_in_slot: dict[int, int] = {}
        for i, slot in enumerate(self._slots):
            if i in text.shows:
                first_in_slot.setdefault(slot, i)
        by_key = {t.key: t for i in text.shows for t in text.shows[i].glyphs()}
        found: dict[Key, Token] = {}
        for ch in characters:
            index = first_in_slot.get(ch.operator_index, -1)
            token = by_key.get((index, ch.tj_fragment_index, ch.byte_position))
            if token is None and ch.tj_fragment_index is None:
                # An edit further on made this Tj an array; its string comes first in it.
                token = by_key.get((index, 0, ch.byte_position))
            if token is None or not self._shows(text.shows[index], token, ch.unicode_char):
                raise OperatorError(
                    f"Stale TextMatch: op {ch.operator_index} no longer shows "
                    f"{ch.unicode_char!r}. Re-run find() against the current PDF state."
                )
            found[token.key] = token
        return list(found.values())

    def _shows(self, show: Show, token: Token, character: str) -> bool:
        return character in self._letters(show, token)

    def _letters(self, show: Show, token: Token) -> str:
        try:
            return self._resolver_cache.get_resolver(self._page, show.font).decode(token.raw)
        except KeyError:
            return ""

    def cut_letters(self, characters: list[TextCharacter]) -> tuple[str, str]:
        """Letters of the first and the last glyph that are not part of the match."""
        text = self._read()
        tokens = self._find(text, characters)
        first, last = tokens[0], tokens[-1]
        matched = "".join(ch.unicode_char for ch in characters)
        start = self._letters(text.shows[first.key[0]], first)
        end = self._letters(text.shows[last.key[0]], last)
        if first is last:
            at = max(0, start.find(matched))
            return start[:at], start[at + len(matched) :]
        slots = [(ch.operator_index, ch.tj_fragment_index, ch.byte_position) for ch in characters]
        return start[: len(start) - slots.count(slots[0])], end[slots.count(slots[-1]) :]

    def _carry_over(
        self, text: PageText, matched: list[Token], codes: bytes, limit: float
    ) -> Change | None:
        """Fit the new text by moving words from line to line; ``None`` when that is not it."""
        done = rewrap(
            text,
            self._page,
            matched,
            codes,
            text.shows[matched[0].key[0]],
            limit,
            self._resolver,
            self._resolver_cache,
            self._width_cache,
        )
        if done is None:
            return None
        change, patch = done
        patch.update(write_change(text, change))
        self._write(patch)
        return change

    def delete(self, characters: list[TextCharacter]) -> bool:
        """Take the characters out, then read the page again to see that they are gone."""
        text = self._read()
        gone = {t.key for t in self._find(text, characters)}
        left = [t.raw for i in text.shows for t in text.shows[i].glyphs() if t.key not in gone]
        self._write({i: [without_glyphs(text, i, gone)] for i in {key[0] for key in gone}})
        text = self._read()
        return left == [t.raw for i in text.shows for t in text.shows[i].glyphs()]

    def stays(self, characters: list[TextCharacter], growth: float) -> bool:
        """See :func:`stays_on_its_line`."""
        text = self._read()
        matched = self._find(text, characters)
        show = text.shows[matched[0].key[0]]
        matched = _on_first_line(matched, show)
        if not show.upright:
            return False
        line = _Line(text, self._page, show, matched)
        if line.beside_columns:
            return True
        room = line.room()
        if not line.leftwards:
            edge = column_edge(
                text,
                self._page,
                matched,
                show,
                line.limit,
                self._resolver,
                self._resolver_cache,
                self._width_cache,
            )
            room = min(room, edge - line.right)
        return growth <= room

    def can_carry_over(self, characters: list[TextCharacter], new_text: str) -> bool:
        """See :func:`can_carry_over`."""
        text = self._read()
        matched = self._find(text, characters)
        show = text.shows[matched[0].key[0]]
        if not show.upright:
            return False
        line = _Line(text, self._page, show, _on_first_line(matched, show))
        if line.leftwards:
            return False
        done = rewrap(
            *(text, self._page, matched, self._encode(new_text), show, line.limit),
            *(self._resolver, self._resolver_cache, self._width_cache),
            dry_run=True,
        )
        return done is not None

    def plain_paragraph(self, characters: list[TextCharacter]) -> list[float] | None:
        """See :func:`plain_paragraph`."""
        text = self._read()
        matched = self._find(text, characters)
        show = text.shows[matched[0].key[0]]
        limit = _Line(text, self._page, show, _on_first_line(matched, show)).limit
        rest = (self._resolver, self._resolver_cache, self._width_cache)
        return plain_lines(text, self._page, matched, show, limit, *rest)

    def over_several_lines(
        self, characters: list[TextCharacter], new_text: str
    ) -> Placement | None:
        """Replace a match that runs over a line end; ``None`` when it has to be split."""
        text = self._read()
        matched = self._find(text, characters)
        shows = [text.shows[t.key[0]] for t in matched]
        if not all(show.upright for show in shows):
            return None
        codes = self._encode(new_text)
        line = _Line(text, self._page, shows[0], _on_first_line(matched, shows[0]))
        carried = self._carry_over(text, matched, codes, line.limit)
        if carried is None:
            return None
        _, visible = glyph_length(codes, shows[0], self._page, self._width_cache)
        old_width = sum(t.width for t in matched)
        return Placement(old_width, visible, rewrapped=True, widow=carried.widow)

    def on_one_line(
        self, characters: list[TextCharacter], new_text: str, rewrap_allowed: bool
    ) -> Placement:
        """Replace a match that stands on one line."""
        text = self._read()
        matched = self._find(text, characters)
        show = text.shows[matched[0].key[0]]
        ux, uy = show.ahead
        start = matched[0].x * ux + matched[0].y * uy
        old_width = max(t.x * ux + t.y * uy + t.width for t in matched) - start

        codes = self._encode(new_text)
        full, visible = glyph_length(codes, show, self._page, self._width_cache)
        change = Change()
        growth = visible - old_width
        in_place = _splice(
            text, matched, codes, new_text, characters, self._page, self._width_cache
        )
        if in_place is not None:
            change.swap, change.move, growth = in_place

        squeeze: float | None = None
        rotated: Linear | None = None
        patch: dict[int, list[Any]] = {}
        at = matched[0].x
        if show.upright:
            line = _Line(text, self._page, show, matched)
            # A swap of letter for letter never re-wraps (INV-G-11).
            may_wrap = rewrap_allowed and in_place is None and growth > EPS and not line.leftwards
            carried = self._carry_over(text, matched, codes, line.limit) if may_wrap else None
            if carried is not None:
                return Placement(old_width, visible, rewrapped=True, widow=carried.widow)
            tight = growth > line.room() + 0.02 * show.height
            factor = line.tightness(growth) if tight else 1.0
            moved = line.place(growth, factor)
            for token in [*line.before, *line.behind]:
                change.move[token.key] = (moved(token.x) - token.x, 0.0)
            at = moved(matched[0].x)
            if tight:
                squeeze = 100.0 * factor
                change.tighter = factor
                change.tight = {t.key for t in [*line.before, *line.behind]}
            for key, (dx, dy) in change.move.items():
                if key in change.swap:
                    change.move[key] = (dx + at - matched[0].x, dy)
            patch = line.carry_drawings(moved)
        elif abs(growth) > EPS:
            rotated = show.linear
            if in_place is None and visible > 0 and old_width > EPS:
                squeeze = 100.0 * old_width / visible
                change.tighter = squeeze / 100.0

        if in_place is None or squeeze is not None:
            change.swap = {}
            for token in matched:
                change.move.pop(token.key, None)
            change.drop = {t.key for t in matched}
            run = Run(codes, at, matched[0].y, full * change.tighter)
            change.new = NewText(matched[0].key, [run])

        patch.update(write_change(text, change))
        self._write(patch)
        if squeeze is None or not show.upright:
            right = at + visible
        else:
            right = line.place(growth, 1.0)(matched[0].x) + visible
        return Placement(old_width, visible, squeeze, rotated, right=right)


def _on_first_line(matched: list[Token], show: Show) -> list[Token]:
    return [t for t in matched if abs(t.y - matched[0].y) <= 0.5 * show.height]


def _splice(
    text: PageText,
    matched: list[Token],
    codes: bytes,
    new_text: str,
    characters: list[TextCharacter],
    page: pikepdf.Page,
    width_cache: GlyphWidthCache,
) -> tuple[dict[Key, tuple[bytes, Vec]], dict[Key, Vec], float] | None:
    """Swap glyph for glyph when the new text has as many as the old.

    Every operator keeps its shape, so spacing written between the letters
    survives. Not possible when the match holds a ligature or changes font.

    Returns:
        The swaps, the move of each matched glyph, and the growth in width;
        ``None`` when the text has to be written anew.
    """
    shows = [text.shows[t.key[0]] for t in matched]
    show = shows[0]
    length = len(new_text)
    if not (len(matched) == len(characters) == length == len(codes) // show.byte_width):
        return None
    for n, (a, b) in enumerate(pairwise(matched)):
        gap = (b.x - a.x) * show.ahead[0] + (b.y - a.y) * show.ahead[1] - a.width
        if gap > _WORD_GAP * show.height:
            # The room between two words, which has to stay between two words.
            was = "".join(ch.unicode_char for ch in characters[n : n + 2])
            if [c.isspace() for c in was] != [c.isspace() for c in new_text[n : n + 2]]:
                return None
            if not any(c.isspace() for c in was):
                return None
    if any((s.font, s.size, s.scaling) != (show.font, show.size, show.scaling) for s in shows):
        return None
    swap: dict[Key, tuple[bytes, Vec]] = {}
    move: dict[Key, Vec] = {}
    grown = ZERO
    for n, (token, own) in enumerate(zip(matched, shows, strict=True)):
        raw = codes[n * show.byte_width : (n + 1) * show.byte_width]
        move[token.key] = grown
        length_now, _ = glyph_length(raw, own, page, width_cache)
        advance = (length_now * own.ahead[0], length_now * own.ahead[1])
        swap[token.key] = (raw, advance)
        grown = (
            grown[0] + advance[0] - token.advance[0],
            grown[1] + advance[1] - token.advance[1],
        )
    growth = grown[0] * show.ahead[0] + grown[1] * show.ahead[1]
    return swap, move, growth


class _Line:
    """The line an edit stands on: what moves with it, and how far it can grow."""

    def __init__(
        self, text: PageText, page: pikepdf.Page, show: Show, matched: list[Token]
    ) -> None:
        self._text = text
        self._page = page
        self._start = matched[0].x
        self._end = max(t.x + t.width for t in matched)
        self._em = show.height
        self._base = matched[0].y
        self._last = max((k[0], k[1] or 0, k[2]) for k in (t.key for t in matched))
        self._matched = {t.key for t in matched}
        self._replaced = matched
        at, column = text.columns_at(matched[0], self._em)
        columns = text.columns(self._em)[at]
        self._column = columns[column].left  # where its column starts
        self._next_columns = [c.left for c in columns if c.left > self._end - 0.15 * self._em]
        self.before: list[Token] = []  # the sentence up to the edit
        self.behind: list[Token] = []  # and after it
        self.beside_columns = False  # other text stands on the same line
        self._stop = math.inf  # the first thing on the right that stays
        self._air = CLEARANCE  # ems kept in front of it
        self._wall = -math.inf  # the last thing on the left
        self._left_limit = -math.inf  # how far the line may grow that way
        self._tied: list[Drawn] = []
        self._tied_links: list[Any] = []
        self._collect()
        self._tie()
        self._left = min([self._start, *(t.x for t in self.before)])
        self._right = max([self._end, *(t.x + t.width for t in self.behind if not t.blank)])
        # Part of the growth that goes to the left: all of it when the line is
        # aligned on the right, half when it is centred.
        self.leftwards = self._alignment()
        self._limit = min(self._page_limit(), show.clip_right)
        tied = {box.first for box in self._tied}
        for box in text.drawn:
            if box.first not in tied and self._holds_the_line(box):
                # Keep as much air on the right as the frame has on the left.
                air = max(CLEARANCE * self._em, min(self._left - box.x0, 2 * self._em))
                self._limit = min(self._limit, max(self._right, box.x1 - air))
                self._left_limit = max(self._left_limit, box.x0 + air)

    @property
    def right(self) -> float:
        """Where the sentence ends now."""
        return self._right

    @property
    def limit(self) -> float:
        """Where text on this line has to end."""
        return min(self._limit, self._stop - self._air * self._em)

    def room(self) -> float:
        """How much longer the line can get."""
        right = max(0.0, self.limit - self._right)
        if self.leftwards == 0.0:
            return right
        left = max(0.0, self._left - self._left_limit)
        return left if self.leftwards == 1.0 else 2 * min(left, right)

    def tightness(self, growth: float) -> float:
        """The scale at which the longer line fits: all of it, not just the new words."""
        natural = max(EPS, self._right - self._left + growth)
        return max(0.01, (self._right - self._left + self.room()) / natural)

    def place(self, growth: float, factor: float) -> Callable[[float], float]:
        """Where each point of the line goes.

        Args:
            growth: How much longer the edited words are at their natural width.
            factor: Scale of the whole line after that, 1 when it fits.
        """
        lead = -self.leftwards * growth
        behind = growth + lead
        natural = self._right - self._left + growth
        # The point that keeps its place: left end, right end or middle.
        fixed = self._left + self.leftwards * (self._right - self._left)
        origin = self._left + lead + self.leftwards * natural
        edge = self._end - 0.1 * self._em

        def moved(x: float) -> float:
            return fixed + factor * (x + (behind if x >= edge else lead) - origin)

        return moved

    # The rest of the sentence ────────────────────────────────────────

    def _collect(self) -> None:
        """Find the text that continues the edit on both sides, up to the first gap."""
        em = self._em
        ahead: list[tuple[Token, Show]] = []
        back: list[tuple[Token, Show]] = []
        for show in self._text.shows.values():
            for token in show.glyphs():
                low, high = token.y - 0.15 * show.height, token.y + 0.65 * show.height
                if high <= self._base - 0.15 * em or low >= self._base + 0.65 * em:
                    continue
                if token.key in self._matched:
                    continue
                (back if token.x < self._end - 0.15 * em else ahead).append((token, show))

        right = self._end
        for token, show in sorted(ahead, key=lambda pair: pair[0].x):
            follows = (token.key[0], token.key[1] or 0, token.key[2]) > self._last
            another = token.x - right > SENTENCE_GAP * em or token.x in self._next_columns
            if another or not self._joins(token, show) or not follows:
                self._stop, self._air = token.x, _COLUMN_AIR
                self.beside_columns = True
                break
            self.behind.append(token)
            right = max(right, token.x + token.width)

        left = self._start
        for token, show in sorted(back, key=lambda pair: -pair[0].x):
            end = token.x + token.width
            another = left - end > SENTENCE_GAP * em or token.x < self._column - EPS
            if another or not self._joins(token, show):
                self._wall, self._left_limit = end, end + _COLUMN_AIR * em
                self.beside_columns = True
                break
            self.before.append(token)
            left = min(left, token.x)

    def _joins(self, token: Token, show: Show) -> bool:
        return show.upright and abs(token.y - self._base) <= 0.5 * self._em

    def _alignment(self) -> float:
        """0 for a line that starts at its place, 1 for one that ends there, 0.5 centred.

        Read off the other lines of the page: numbers in a column share their
        right edge, not their left one. In doubt a line starts at its place, which
        is on the right in Hebrew and Arabic.
        """
        letters = [t for t in self._own_glyphs() if not t.blank]
        from_right = 2 * sum(t.leftwards for t in letters) > len(letters)
        aligned = self._aligned()
        return 1.0 if from_right and aligned != 0.5 else aligned

    def _own_glyphs(self) -> list[Token]:
        return [*self.before, *self._replaced, *self.behind]

    def _aligned(self) -> float:
        tokens = [t for s in self._text.shows.values() if s.upright for t in s.glyphs()]
        page_left, page_right = min(t.x for t in tokens), right_edge(tokens)
        width = self._right - self._left
        # Half the text's width or more is a line of a paragraph, not a number.
        area = page_right - page_left
        wide = area > width + self._em and width > 0.5 * area
        others = [
            (column.left, column.right)
            for row in self._text.columns(self._em)
            for column in row
            if abs(column.y - self._base) > 0.5 * self._em
            and any(not token.blank for token, _ in column.cells)
        ]

        def same(a: float, b: float) -> bool:
            return abs(a - b) <= _ALIGNED

        lefts = [left for left, _ in others if same(left, self._left)]
        rights = sorted(left for left, right in others if same(right, self._right))
        # A column that shares its left edge with two more is set from the left.
        every_left = sorted(left for left, _ in others)
        own_left = any(near(every_left, left, _ALIGNED) <= 2 for left in rights)
        # Lines of a paragraph that share both edges are justified, whatever the edited
        # one does: its first line starts further in.
        same_left = max((near(rights, left, _ALIGNED) for left in rights), default=0)
        justified = same_left > 1 and 2 * same_left > len(rights) and width > _NUMBER * self._em
        if not wide and not justified and own_left and len(rights) > len(lefts):
            return 1.0
        if lefts or rights:
            return 0.0
        middle = (self._left + self._right) / 2
        edges = sheet(self._page)
        centred = [left for left, right in others if same((left + right) / 2, middle)]
        # A full line of text stands in the middle of the sheet as well.
        indented = self._left - page_left > 2 * self._em
        short = width < 0.6 * (edges[2] - edges[0])
        on_sheet = same((edges[0] + edges[2]) / 2, middle) and (indented or short)
        return 0.5 if centred or on_sheet else 0.0

    # What is drawn around it ─────────────────────────────────────────

    def _tie(self) -> None:
        """Sort drawings into those that belong to the sentence and those in its way."""
        em = self._em
        for box in sorted(self._text.drawn, key=lambda d: d.x0):
            if box.y1 < self._base - 0.35 * em or box.y0 > self._base + em:
                continue
            if self._belongs(box) and can_move(self._text, box):
                self._tied.append(box)
            elif box.x0 >= self._end - 0.1 * em:
                self._halt(box.x0)
            elif box.x1 <= self._start + 0.1 * em:
                self._hold_back(box.x1)
        for link in links(self._page):
            box = link_box(link)
            on_line = box.y0 < self._base + 0.3 * em < box.y1
            if on_line and self._belongs(box):
                self._tied_links.append(link)

    def _halt(self, x: float) -> None:
        """Something at ``x`` stays, and so does the text behind it."""
        if x < self._stop:
            self._stop, self._air = x, CLEARANCE
            self.behind = [t for t in self.behind if t.x + 0.5 * t.width < x]

    def _hold_back(self, x: float) -> None:
        """The same on the left."""
        if x > self._wall:
            self._wall = x
            self._left_limit = max(self._left_limit, x + CLEARANCE * self._em)
            self.before = [t for t in self.before if t.x + 0.5 * t.width > x]

    def _belongs(self, box: Drawn) -> bool:
        """True when ``box`` starts and ends with words of this sentence."""
        reach = _TIED * self._em
        spans = [(t.x, t.x + t.width) for t in [*self.before, *self.behind]]
        spans.append((self._start, self._end))
        starts = any(abs(box.x0 - left) <= reach for left, _ in spans)
        ends = any(abs(box.x1 - right) <= reach for _, right in spans)
        inside = any(box.x0 <= (left + right) / 2 <= box.x1 for left, right in spans)
        return starts and ends and inside

    def _holds_the_line(self, box: Drawn) -> bool:
        """True for a frame or background the whole line stands in."""
        return (
            box.x0 <= self._left
            and box.x1 >= self._right
            and box.y0 <= self._base
            and box.y1 >= self._base + 0.6 * self._em
        )

    def _page_limit(self) -> float:
        """Where text may end: as far from the right edge as it starts from the left."""
        box = sheet(self._page)
        if self.leftwards == 0.5:  # centred lines say nothing about the margins
            self._left_limit = max(self._left_limit, box[0] + 2 * self._em)
            return box[2] - 2 * self._em
        tokens = [t for s in self._text.shows.values() if s.upright for t in s.glyphs()]
        left = max(0.0, min(t.x for t in tokens) - box[0])
        widest = right_edge(tokens)
        # The same the other way round, for lines that grow to the left.
        edge = min(min(t.x for t in tokens), box[0] + max(0.0, box[2] - widest))
        self._left_limit = max(self._left_limit, edge)
        return min(box[2], max(widest, box[2] - left))

    def carry_drawings(self, moved: Callable[[float], float]) -> dict[int, list[Any]]:
        """Move or stretch the drawings and links that belong to the sentence."""
        patch: dict[int, list[Any]] = {}
        edited = (self._start, self._end)
        for box in self._tied:
            patch.update(shift_drawing(self._text, box, moved, _still, close=edited))
        for link in self._tied_links:
            shift_link(link, moved, _still)
        return patch


def _still(value: float) -> float:
    return value
