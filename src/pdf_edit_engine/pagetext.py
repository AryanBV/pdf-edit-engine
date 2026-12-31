"""PageText module — a page as glyphs with their place on it, and back.

PDF producers write one and the same line in very different ways: a single
operator, an operator per glyph placed by ``Td`` on a page that is scaled and
flipped (Chrome), a ``Tm`` per word, words that follow the cursor. This module
hides that. :func:`read_page` walks the content stream once and records where
every glyph lands, in page coordinates. :func:`write_change` takes a decision
made on those glyphs (:class:`Change`: which go, what comes, which move) and
writes it into whichever operators place them, leaving all others as they are.

What to change is decided in ``placement`` and ``rewrap``.
"""

from __future__ import annotations

import math
import unicodedata
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import pairwise
from typing import TYPE_CHECKING, Any

import pikepdf

from pdf_edit_engine.state import GraphicsStateTracker

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pdf_edit_engine.encoding import FontResolver, FontResolverCache
    from pdf_edit_engine.widths import GlyphWidthCache, GlyphWidths

_Ops = list[Any]
Vec = tuple[float, float]
Linear = tuple[float, float, float, float]
# A glyph's address: instruction, string within its array (None for Tj), byte.
Key = tuple[int, int | None, int]

ZERO: Vec = (0.0, 0.0)

_SHOW = frozenset({"Tj", "TJ", "'", '"'})
_NEXT_LINE_SHOW = frozenset({"'", '"'})
_MOVES = frozenset({"Tm", "Td", "TD", "T*"})
_FRAME = _MOVES | {"BT", "cm", "q", "Q", "Tf", "Tz"}  # what a text frame depends on
_PATH = frozenset({"m", "l", "c", "v", "y", "re", "h"})
_PAINT = frozenset({"S", "s", "f", "F", "f*", "B", "b", "B*", "b*"})

_IMAGE = frozenset({"Do", "INLINE IMAGE"})
_NO_MATRIX = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
_NEUTRAL = (1.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

# Distances in ems (heights of the edited text).
SENTENCE_GAP = 0.8  # text closer than this continues the sentence; further is a column
CLEARANCE = 0.25  # air kept in front of whatever does not move
_NARROW = 0.1  # the least gap that can part two columns, when the next line has it too
_NEXT_ROW = 3.0  # rows of a table stand no further apart
_SPACED = 0.03  # share of space glyphs on a page that parts its words with them

_ON_WORDS = frozenset({"/Link", "/Highlight", "/Underline", "/StrikeOut", "/Squiggly"})
_HIDDEN = 2 | 32  # annotation flags: hidden, no view

EPS = 0.005  # points; below this a correction is noise
_FAR = 1e9  # points; no page reaches that far, but a damaged number does
_FLAT = 1e-9  # what a matrix scales by when it leaves nothing to see


class Instruction:
    """One content-stream instruction, converted from pikepdf once.

    A page is read again after every edit, and asking pikepdf for operands
    costs more than everything done with them.
    """

    __slots__ = ("_pieces", "last_read", "name", "operands", "operator", "source")

    def __init__(self, operands: list[Any], operator: Any, source: Any = None) -> None:
        self.operands = operands
        self.operator = operator
        self.source = source  # what pikepdf read, to be written back digit for digit
        self.name = str(operator)
        self._pieces: list[bytes | float] | None = None
        # The text state it was last read under, with what it showed then.
        self.last_read: tuple[tuple[object, ...], Show, float] | None = None

    @property
    def pieces(self) -> list[bytes | float]:
        """What a show operator shows: strings as bytes, spacing as numbers."""
        if self._pieces is None:
            shown = self.operands[0] if self.name == "TJ" else self.operands[-1:]
            pieces = (_piece(item) for item in shown)
            self._pieces = [piece for piece in pieces if piece is not None]
        return self._pieces


def _piece(item: Any) -> bytes | float | None:
    """A string or a number of a show operator; ``None`` for what has no business there."""
    if isinstance(item, pikepdf.String):
        return bytes(item)
    try:
        return float(item)
    except (TypeError, ValueError):
        return None


def instructions(ops: _Ops) -> _Ops:
    """Parsed instructions of a page in the form this module reads fastest."""
    return [Instruction(list(inst.operands), inst.operator, inst) for inst in ops]


class Bundle(list[Any]):
    """Several instructions that took the place of one.

    Match objects address instructions by index, so an edit must not shift the
    instructions of the edits still to come. An instruction that has to become
    more than one therefore stays in its slot as a ``Bundle`` until the stream
    is written out (:func:`expand`).
    """


class PageOps(list[Any]):
    """The instructions of a page that takes several edits one after the other.

    An edit can fill the last line of a paragraph, and the next one could no
    longer tell that the paragraph ends there. So the page is kept as it was read
    before the first edit, with the slot each of its instructions stands in.
    """

    first: tuple[PageText, list[int]] | None = None


def expand(ops: _Ops) -> _Ops:
    """Return the plain instruction list: what pikepdf writes and others read."""
    flat: _Ops = []
    for slot in ops:
        for inst in slot if isinstance(slot, Bundle) else [slot]:
            if not isinstance(inst, Instruction):
                flat.append(inst)
            elif inst.source is not None:
                flat.append(inst.source)
            else:
                flat.append((inst.operands, inst.operator))
    return flat


@dataclass(frozen=True)
class TextFrame:
    """How a piece of text sits on the page.

    Attributes:
        linear: Linear part of the text matrix times the page matrix.
        neutral: Neither matrix changes anything but the starting point of the
            text, so page coordinates can be written into the stream as they are.
        upright: The text runs left to right on the page.
    """

    linear: Linear
    neutral: bool
    upright: bool


def text_frame(ops: _Ops, index: int) -> TextFrame:
    """Return the frame of the text shown by instruction ``index``."""
    tracker = GraphicsStateTracker()
    for inst in expand(ops[:index]):
        op = _op(inst)
        if op in _FRAME:
            tracker.process_operator(op, _operands(inst))
    linear = tracker.text_to_page()
    neutral = all(
        abs(have - want) < 1e-3
        for have, want in zip((*linear, *tracker.ctm), _NEUTRAL, strict=True)
    )
    ahead = _ahead(linear, tracker.font_size * tracker.horizontal_scaling)
    return TextFrame(linear, neutral, _is_upright(ahead))


def final_matrix(ops: _Ops) -> tuple[float, ...]:
    """Page matrix in force after the last instruction, where appended text lands."""
    tracker = GraphicsStateTracker()
    for inst in expand(ops):
        op = _op(inst)
        if op in ("cm", "q", "Q"):
            tracker.process_operator(op, _operands(inst))
    return tracker.ctm


def _ahead(linear: Linear, size: float) -> Vec:
    """The way text runs on the page, as a vector of length 1.

    A negative font size turns it round. Some files write one, together with a
    matrix that turns the page round as well. Text pressed to nothing runs nowhere.
    """
    length = math.copysign(math.hypot(linear[0], linear[1]), size)
    return (linear[0] / length, linear[1] / length) if length else ZERO


def _is_upright(ahead: Vec) -> bool:
    return ahead[0] > 0 and abs(ahead[1]) <= 1e-3


# ── What a damaged file may hold ──────────────────────────────────────


def _in_reach(*values: float) -> bool:
    """False for a number no page has, and for what comes of calculating with one."""
    return all(abs(value) < _FAR for value in values)


def _numbers(values: Any) -> list[float] | None:
    """The numbers of an array; ``None`` when it holds anything else."""
    try:
        found = [float(value) for value in values]
    except (TypeError, ValueError):
        return None
    return found if _in_reach(*found) else None


def sheet(page: pikepdf.Page) -> list[float]:
    """Left, bottom, right and top edge of what is seen of the page."""
    for box in (page.cropbox, page.mediabox):
        edges = _numbers(box)
        if edges is not None and len(edges) == 4:
            return edges
    return [0.0, 0.0, 612.0, 792.0]


# ── Reading the page ──────────────────────────────────────────────────


@dataclass(slots=True)
class Token:
    """One glyph or one spacing number of a show operator."""

    key: Key
    raw: bytes  # the glyph's code; empty for a number
    number: float
    x: float
    y: float
    width: float  # visible width along the line
    advance: Vec  # how far the cursor moves
    blank: bool = False  # a space: it takes room, but nobody sees where it ends
    leftwards: bool = False  # a letter of a script that runs from right to left


@dataclass(slots=True)
class Show:
    """A show operator with the text state it runs under."""

    index: int
    linear: Linear  # text space to page
    line: Vec  # start of the text line, which Td moves from
    size: float
    char_spacing: float
    word_spacing: float
    scaling: float
    font: str
    byte_width: int
    clip_right: float
    clip_bottom: float
    leading: float = 0.0  # line distance the file states, on the page; 0 for none
    tokens: list[Token] = field(default_factory=list)
    # Asked for every glyph of the page after every edit, so worked out once.
    ahead: Vec = field(init=False)  # the way the text runs on the page, length 1
    upright: bool = field(init=False)  # it runs left to right on the page
    height: float = field(init=False)  # one em across the line
    _glyphs: list[Token] | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        a, b, c, d = self.linear
        self.ahead = _ahead(self.linear, self.size * self.scaling)
        self.upright = _is_upright(self.ahead)
        self.height = abs(self.size) * abs(a * d - b * c) / math.hypot(a, b)

    @property
    def per_em(self) -> float:
        """Length on the page of one em along the line; 0 for text without width."""
        return math.hypot(self.linear[0], self.linear[1]) * abs(self.size * self.scaling)

    def glyphs(self) -> list[Token]:
        """The tokens that show something, once all have been read."""
        if self._glyphs is None:
            self._glyphs = [t for t in self.tokens if t.raw]
        return self._glyphs

    def along(self, text_units: float) -> Vec:
        """A distance along the line in text space, as a vector on the page."""
        return (text_units * self.linear[0], text_units * self.linear[1])

    def number_for(self, page_units: float, tighter: float) -> Decimal | int:
        """The TJ number that moves the cursor ahead by ``page_units``.

        ``tighter`` is the extra horizontal scale in force, as a factor.
        """
        return _number(-page_units * 1000.0 / (self.per_em * tighter))


@dataclass(slots=True)
class Drawn:
    """A painted path (a rule, an underline, a border, a background), a picture or a form."""

    x0: float
    y0: float
    x1: float
    y1: float
    first: int  # instructions that belong to this drawing alone
    last: int


@dataclass(slots=True)
class PageText:
    """The page as glyphs, positioning operators and drawings."""

    ops: _Ops
    shows: dict[int, Show]
    moves: dict[int, tuple[Linear, Linear]]  # text to page, user space to page
    paths: dict[int, tuple[float, ...]]  # matrix each path operator runs under
    drawn: list[Drawn]
    # Before the first edit: that page, its slots, and the slots of this one.
    earlier: tuple[PageText, list[int], list[int]] | None = None
    _rows: dict[float, list[Row]] = field(default_factory=dict)
    _columns: dict[float, list[list[Row]]] = field(default_factory=dict)

    def rows(self, em: float) -> list[Row]:
        """All upright text of the page as lines, top to bottom (:func:`_rows_of`)."""
        if em not in self._rows:
            self._rows[em] = _rows_of(self, em)
        return self._rows[em]

    def columns(self, em: float) -> list[list[Row]]:
        """Each of :meth:`rows`, cut into its columns (:func:`_columns_of`)."""
        if em not in self._columns:
            self._columns[em] = _columns_of(self.rows(em), em)
        return self._columns[em]

    def earlier_end(self, glyph: Token, em: float) -> float | None:
        """Where the line above ended before the first edit, if the glyph began a line then."""
        if self.earlier is None:
            return None
        first, first_slots, slots = self.earlier
        slot = slots[glyph.key[0]]
        for upper, lower in pairwise(first.columns(em)):
            for column in lower:
                start = column.cells[0][0]
                if first_slots[start.key[0]] != slot or start.raw != glyph.raw:
                    continue
                over = [c for c in upper if c.left < column.right and c.right > column.left]
                return over[0].right if over else None
        return None

    def columns_at(self, glyph: Token, em: float) -> tuple[int, int]:
        """Row and column the glyph stands in."""
        return next(
            (n, k)
            for n, row in enumerate(self.columns(em))
            if abs(row[0].y - glyph.y) <= em
            for k, column in enumerate(row)
            if any(token.key == glyph.key for token, _ in column.cells)
        )


def _op(inst: Any) -> str:
    if isinstance(inst, Instruction):
        return inst.name
    return str(inst.operator if hasattr(inst, "operator") else inst[1])


def _operands(inst: Any) -> list[Any]:
    """The operands; copy before changing them."""
    if isinstance(inst, Instruction):
        return inst.operands
    return list(inst.operands if hasattr(inst, "operands") else inst[0])


def _number(value: float) -> Decimal | int:
    """A PDF number: four decimals, never an exponent."""
    rounded = round(value, 4)
    if rounded == int(rounded):
        return int(rounded)
    return Decimal(f"{rounded:.4f}")


def _instruction(operator: str, *operands: object) -> Instruction:
    return Instruction(list(operands), pikepdf.Operator(operator))


def _solve(linear: Linear, vector: Vec) -> Vec:
    """Coordinates, in the space ``linear`` maps from, of a vector on the page."""
    a, b, c, d = linear
    det = a * d - b * c
    x, y = vector
    return ((x * d - y * c) / det, (y * a - x * b) / det)


def read_page(
    ops: _Ops,
    page: pikepdf.Page,
    resolver_cache: FontResolverCache,
    width_cache: GlyphWidthCache,
) -> PageText:
    """Walk the instructions once and record where everything lands."""
    tracker = GraphicsStateTracker()
    fonts = _Fonts(page, resolver_cache, width_cache)
    text = PageText(ops, {}, {}, {}, [])
    clip = (math.inf, -math.inf)  # right and bottom edge
    clips: list[tuple[float, float]] = []
    path: list[tuple[float, float]] = []
    path_start = 0
    clipping = False

    for i, inst in enumerate(ops):
        op = _op(inst)
        if op in _SHOW:
            show = _read_show(i, inst, op, tracker, fonts, clip)
            if show is not None:
                text.shows[i] = show
            if op in _NEXT_LINE_SHOW:
                text.moves[i] = (tracker.text_to_page(), _linear(tracker.ctm))
            continue
        if op in _PATH:
            if not path:
                path_start = i
            points = _path_points(op, _operands(inst), tracker.ctm)
            if _in_reach(*(v for point in points for v in point)):
                text.paths[i] = tracker.ctm
            path.extend(points)
            continue
        if op in ("W", "W*"):
            clipping = True
            continue
        if op in _PAINT or op == "n":
            if path:
                xs, ys = [p[0] for p in path], [p[1] for p in path]
                if clipping:
                    clip = (min(clip[0], max(xs)), max(clip[1], min(ys)))
                if op != "n" and _in_reach(*xs, *ys):
                    box = Drawn(min(xs), min(ys), max(xs), max(ys), path_start, i)
                    text.drawn.append(box)
            path, clipping = [], False
            continue
        if op in _IMAGE:
            corners = _form_corners(page, inst) if op == "Do" else None
            corners = corners or _path_points("re", [0, 0, 1, 1], _NO_MATRIX)
            a, b, c, d, e, f = tracker.ctm
            xs = [x * a + y * c + e for x, y in corners]
            ys = [x * b + y * d + f for x, y in corners]
            if _in_reach(*xs, *ys):
                text.drawn.append(Drawn(min(xs), min(ys), max(xs), max(ys), i, i))
            continue
        if op == "q":
            clips.append(clip)
        elif op == "Q" and clips:
            clip = clips.pop()
        tracker.process_operator(op, _operands(inst))
        if op in _MOVES:
            text.moves[i] = (tracker.text_to_page(), _linear(tracker.ctm))
    return text


def _form_corners(page: pikepdf.Page, inst: Any) -> list[Vec] | None:
    """The corners of a form's box in user space; ``None`` for a picture, which is 1 by 1."""
    try:
        form = page["/Resources"]["/XObject"][str(_operands(inst)[0])]
        if form.get("/Subtype") != "/Form":
            return None
        x0, y0, x1, y1 = (float(v) for v in form["/BBox"])
        matrix = tuple(float(v) for v in form.get("/Matrix", _NO_MATRIX))
        return _path_points("re", [x0, y0, x1 - x0, y1 - y0], matrix)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError):
        return None


def _linear(matrix: tuple[float, ...]) -> Linear:
    return (matrix[0], matrix[1], matrix[2], matrix[3])


def _path_points(op: str, operands: list[Any], ctm: tuple[float, ...]) -> list[tuple[float, float]]:
    v = [float(o) for o in operands]
    if op == "re" and len(v) == 4:
        v = [v[0], v[1], v[0] + v[2], v[1] + v[3], v[0], v[1] + v[3], v[0] + v[2], v[1]]
    a, b, c, d, e, f = ctm
    return [(x * a + y * c + e, x * b + y * d + f) for x, y in zip(v[0::2], v[1::2], strict=False)]


def _read_show(
    index: int,
    inst: Instruction,
    op: str,
    tracker: GraphicsStateTracker,
    fonts: _Fonts,
    clip: tuple[float, float],
) -> Show | None:
    """Read one show operator; ``None`` when nobody can say what it shows, or where."""
    operands = _operands(inst)
    if op == '"' and len(operands) == 3:
        tracker.process_operator("Tw", operands[0:1])
        tracker.process_operator("Tc", operands[1:2])
    if op in _NEXT_LINE_SHOW:
        tracker.process_operator("T*", [])
    linear = tracker.text_to_page()
    a, b, c, d = linear
    font = fonts.get(tracker.font_name)
    if font is None or not operands or abs(a * d - b * c) < 1e-9:
        return None
    byte_width, widths = font.byte_width, font.widths

    size, scaling = tracker.font_size, tracker.horizontal_scaling
    char_spacing, word_spacing = tracker.char_spacing, tracker.word_spacing
    x, y = tracker.get_text_position()
    line = tracker.line_origin()
    state = (
        *(index, x, y, line, linear, size, scaling, char_spacing, word_spacing),
        *(tracker.font_name, id(widths), clip, tracker.declared_leading),
    )
    if inst.last_read is not None and inst.last_read[0] == state:
        _, show, gone = inst.last_read
        tracker.advance_by(gone)
        return show
    spacing = (char_spacing, word_spacing, size * scaling)
    if not _in_reach(x, y, *line, *linear, a * d - b * c, size, scaling, *spacing):
        return None
    show = Show(
        index=index,
        linear=linear,
        line=line,
        size=size,
        char_spacing=char_spacing,
        word_spacing=word_spacing,
        scaling=scaling,
        font=tracker.font_name or "",
        byte_width=byte_width,
        clip_right=clip[0],
        clip_bottom=clip[1],
        leading=abs(tracker.declared_leading * (a * d - b * c)) / math.hypot(a, b),
    )
    visible = size * scaling * math.hypot(a, b) / 1000.0
    gone = 0.0  # text units shown so far
    fragment = -1
    in_array = op == "TJ"
    tokens = show.tokens
    for item in inst.pieces:
        if isinstance(item, float):
            tx = -item / 1000.0 * size * scaling
            key = (index, fragment, -1)
            here = (x + gone * a, y + gone * b)
            tokens.append(Token(key, b"", item, *here, 0.0, (tx * a, tx * b)))
            gone += tx
            continue
        fragment += 1
        for at in range(0, len(item) - byte_width + 1, byte_width):
            glyph = item[at : at + byte_width]
            code = int.from_bytes(glyph, "big")
            width = widths.width_of(code)
            tx = width / 1000.0 * size + char_spacing
            if code == 0x20 and byte_width == 1:
                tx += word_spacing
            tx *= scaling
            tokens.append(
                Token(
                    (index, fragment if in_array else None, at),
                    glyph,
                    0.0,
                    x + gone * a,
                    y + gone * b,
                    abs(width * visible),
                    (tx * a, tx * b),
                    *font.kind(glyph),
                )
            )
            gone += tx
    if not _in_reach(gone, *(v for t in tokens for v in (t.x, t.y, t.width, *t.advance))):
        return None
    tracker.advance_by(gone)
    inst.last_read = (state, show, gone)
    return show


class _Font:
    """Code length and widths of a font, and what kind of letter a code shows."""

    def __init__(self, resolver: FontResolver, widths: GlyphWidths) -> None:
        self.byte_width = resolver.byte_width
        self.widths = widths
        self._resolver = resolver
        self._kinds: dict[bytes, tuple[bool, bool]] = {}

    def kind(self, code: bytes) -> tuple[bool, bool]:
        """Whether the code shows a space, and whether a letter written right to left."""
        known = self._kinds.get(code)
        if known is None:
            try:
                letters = self._resolver.decode(code)
            except KeyError:
                letters = ""
            leftwards = any(unicodedata.bidirectional(ch) in ("R", "AL") for ch in letters)
            known = self._kinds[code] = (letters.isspace(), leftwards)
        return known


class _Fonts:
    """The page's fonts, looked up once each."""

    def __init__(
        self, page: pikepdf.Page, resolver_cache: FontResolverCache, width_cache: GlyphWidthCache
    ) -> None:
        self._page = page
        self._resolver_cache = resolver_cache
        self._width_cache = width_cache
        self._known: dict[str | None, _Font | None] = {None: None}

    def get(self, name: str | None) -> _Font | None:
        """``None`` for a font that cannot be read."""
        if name is not None and name not in self._known:
            try:
                resolver = self._resolver_cache.get_resolver(self._page, name)
                table = self._width_cache.table(self._page, name)
                self._known[name] = _Font(resolver, table)
            except (KeyError, TypeError, ValueError):
                self._known[name] = None
        return self._known[name]


# ── Writing the page back ─────────────────────────────────────────────


@dataclass(slots=True)
class Run:
    """New text that stands on one line."""

    raw: bytes
    x: float
    y: float
    length: float  # on the page, spacing included, after the squeeze


@dataclass(slots=True)
class NewText:
    """The text that replaces the dropped glyphs."""

    at: Key  # the first dropped glyph, whose place in the stream it takes
    runs: list[Run]


@dataclass
class Change:
    """An edit, decided: what goes, what comes, and what moves where."""

    move: dict[Key, Vec] = field(default_factory=dict)
    swap: dict[Key, tuple[bytes, Vec]] = field(default_factory=dict)  # new code, new advance
    drop: set[Key] = field(default_factory=set)
    new: NewText | None = None
    widow: str = ""  # a short word that now stands alone on the last line
    tight: set[Key] = field(default_factory=set)  # glyphs set tighter, with the new text
    tighter: float = 1.0  # by this factor

    def span(self) -> tuple[int, int]:
        """First and last instruction that shows something of the edit."""
        touched = [key[0] for keys in (self.move, self.swap, self.drop) for key in keys]
        return min(touched), max(touched)


def write_change(text: PageText, change: Change) -> dict[int, list[Any]]:
    """Write ``change`` into the operators that place its glyphs.

    Returns:
        The instructions that replace each changed instruction.
    """
    patch: dict[int, list[Any]] = {}
    first, last = change.span()
    line = ZERO  # how far the start of the text line is from where it was
    cursor = ZERO  # the same for the cursor

    for i in range(first, len(text.ops)):
        op = _op(text.ops[i])
        if op == "BT":
            line = cursor = ZERO
        elif op == "ET":
            if i > last:
                break
        elif op in _MOVES or op in _NEXT_LINE_SHOW:
            wanted = _displacement_after(text, i, change)
            linear, user = text.moves[i]
            by = wanted if op == "Tm" else (wanted[0] - line[0], wanted[1] - line[1])
            if math.hypot(*by) > EPS:
                patch[i] = _shift_move(text.ops[i], op, by, linear, user)
            line = cursor = wanted
        if op in _SHOW and i in text.shows:
            written, cursor, line = _write_show(text, text.shows[i], op, cursor, line, change)
            if written is not None:
                before = patch.pop(i, None)
                patch[i] = [*(before[:-1] if before else []), *written]
    return patch


def _displacement_after(text: PageText, i: int, change: Change) -> Vec:
    """How far the text that instruction ``i`` positions has to move.

    That is the move of the first glyph still shown there, plus the room of the
    glyphs in front of it that are gone.
    """
    gone_x = gone_y = 0.0
    start = i if _op(text.ops[i]) in _NEXT_LINE_SHOW else i + 1
    for j in range(start, len(text.ops)):
        op = _op(text.ops[j])
        if j != i and (op in _MOVES or op in _NEXT_LINE_SHOW or op == "ET"):
            break
        show = text.shows.get(j)
        if show is None:
            continue
        for token, dropped in _with_drops(show, change):
            if dropped:
                if change.new is not None and token.key == change.new.at:
                    run = change.new.runs[0]
                    return (run.x - token.x, run.y - token.y)
                gone_x, gone_y = gone_x + token.advance[0], gone_y + token.advance[1]
            elif token.raw:
                dx, dy = change.move.get(token.key, ZERO)
                return (dx + gone_x, dy + gone_y)
    return ZERO


def _with_drops(show: Show, change: Change) -> Iterator[tuple[Token, bool]]:
    """Tokens with whether they go. A number goes when both its neighbours do."""
    glyphs = [t for t in show.tokens if t.raw]
    if not any(t.key in change.drop for t in glyphs):
        yield from ((t, False) for t in show.tokens)
        return
    going = [bool(t.raw) and t.key in change.drop for t in show.tokens]
    first = going.index(True)
    last = len(going) - 1 - going[::-1].index(True)
    for n, token in enumerate(show.tokens):
        yield token, going[n] or (not token.raw and first < n < last)


def _shift_move(inst: Any, op: str, by: Vec, linear: Linear, user: Linear) -> list[Any]:
    """The positioning instruction ``inst``, moved by ``by`` on the page."""
    operands = list(_operands(inst))
    if op in ("Tm", "Td", "TD") and _numbers(operands) is None:
        return [inst]  # it leads nowhere, wherever it starts
    if op == "Tm":
        x, y = _solve(user, by)
        operands[4] = _number(float(operands[4]) + x)
        operands[5] = _number(float(operands[5]) + y)
        return [_instruction("Tm", *operands)]
    x, y = _solve(linear, by)
    if op in ("Td", "TD"):
        moved = [_number(float(operands[0]) + x), _number(float(operands[1]) + y)]
        if op == "TD" and moved[1] != _number(float(operands[1])):
            # TD also sets the leading, which has to stay what it was.
            leading = _instruction("TL", _number(-float(operands[1])))
            return [leading, _instruction("Td", *moved)]
        return [_instruction(op, *moved)]
    # T*, ' and " carry no x of their own: move the line first.
    return [_instruction("Td", _number(x), _number(y)), inst]


class _Array:
    """A TJ array being written, one glyph at a time."""

    def __init__(self) -> None:
        self.items: list[object] = []
        self._string = bytearray()

    def glyph(self, raw: bytes) -> None:
        self._string += raw

    def number(self, value: Decimal | int | float) -> None:
        if value:
            self._close()
            self.items.append(value)

    def _close(self) -> None:
        if self._string:
            self.items.append(pikepdf.String(bytes(self._string)))
            self._string = bytearray()

    def items_so_far(self) -> list[object]:
        self._close()
        return self.items

    def take(self) -> list[Any]:
        """The instruction for what was written so far, and an empty array again."""
        self._close()
        items, self.items = self.items, []
        if not items:
            return []
        if len(items) == 1 and isinstance(items[0], pikepdf.String):
            return [_instruction("Tj", items[0])]
        return [_instruction("TJ", pikepdf.Array(items))]


def _write_show(
    text: PageText, show: Show, op: str, cursor: Vec, line: Vec, change: Change
) -> tuple[list[Any] | None, Vec, Vec]:
    """Rewrite a show operator so that each glyph lands where it should.

    Args:
        text: The page.
        show: The operator, as read.
        op: Its name.
        cursor: How far the cursor is from where it was when this operator ran.
        line: The same for the start of the text line.
        change: The edit.

    Returns:
        The instructions, or ``None`` when the operator can stay as it is, then
        ``cursor`` and ``line`` once it has run.
    """
    ux, uy = show.ahead
    array = _Array()
    out: list[Any] = []
    changed = False
    tighter = 1.0  # the extra scale in force

    def tighten(factor: float) -> None:
        nonlocal tighter
        if factor != tighter:
            out.extend(array.take())
            out.append(_instruction("Tz", _number(100.0 * factor * show.scaling)))
            tighter = factor

    def go(at: Vec, to: Vec) -> bool:
        """Bring the cursor from ``at`` to ``to`` on the page, if it is not there."""
        nonlocal line
        dx, dy = to[0] - at[0], to[1] - at[1]
        if abs(dy * ux - dx * uy) <= EPS:
            off = dx * ux + dy * uy
            if abs(off) <= EPS:
                return False
            if show.per_em > 1e-6:  # else a number would move nothing
                array.number(show.number_for(off, tighter))
                return True
        out.extend(array.take())
        start = (show.line[0] + line[0], show.line[1] + line[1])
        x, y = _solve(show.linear, (to[0] - start[0], to[1] - start[1]))
        out.append(_instruction("Td", _number(x), _number(y)))
        line = (to[0] - show.line[0], to[1] - show.line[1])
        return True

    for token, dropped in _with_drops(show, change):
        at = (token.x + cursor[0], token.y + cursor[1])
        if dropped:
            changed = True
            new = change.new
            if new is not None and token.key == new.at:
                tighten(change.tighter)
                for run in new.runs:
                    go(at, (run.x, run.y))
                    array.glyph(run.raw)
                    at = (run.x + run.length * ux, run.y + run.length * uy)
                cursor = (at[0] - token.x, at[1] - token.y)
            cursor = (cursor[0] - token.advance[0], cursor[1] - token.advance[1])
            continue
        if not token.raw:
            array.number(token.number)
            cursor = _less(cursor, token.advance, 1.0 - tighter)
            continue
        tighten(change.tighter if token.key in change.tight else 1.0)
        wanted = change.move.get(token.key, ZERO)
        if go(at, (token.x + wanted[0], token.y + wanted[1])):
            changed = True
            cursor = wanted
        raw, advance = change.swap.get(token.key, (token.raw, token.advance))
        if token.key in change.swap:
            changed = True
            cursor = (
                cursor[0] + advance[0] - token.advance[0],
                cursor[1] + advance[1] - token.advance[1],
            )
        array.glyph(raw)
        if tighter != 1.0:
            changed = True
            cursor = _less(cursor, advance, 1.0 - tighter)

    if not changed:
        return None, cursor, line
    tighten(1.0)
    out += array.take()
    if op in _NEXT_LINE_SHOW:
        out = [_instruction("T*"), *out]
        if op == '"':
            word, char, _ = _operands(text.ops[show.index])
            out = [_instruction("Tw", word), _instruction("Tc", char), *out]
    return out, cursor, line


def without_glyphs(text: PageText, index: int, keys: set[Key]) -> Any:
    """Show operator ``index`` without some of its glyphs.

    The operator stays, with an empty operand if nothing is left: removing it
    would shift the instructions other matches point to (INV-B-10, INV-B-11).
    What followed the glyphs in the same operator closes up.
    """
    inst = text.ops[index]
    operands = list(_operands(inst))
    array = _Array()
    kept = b""
    for token, dropped in _with_drops(text.shows[index], Change(drop=keys)):
        if dropped:
            continue
        kept += token.raw
        if token.raw:
            array.glyph(token.raw)
        else:
            array.number(token.number)
    op = _op(inst)
    operands[-1] = pikepdf.Array(array.items_so_far()) if op == "TJ" else pikepdf.String(kept)
    return _instruction(op, *operands)


def _less(cursor: Vec, advance: Vec, part: float) -> Vec:
    return (cursor[0] - part * advance[0], cursor[1] - part * advance[1])


# ── Drawings and links that belong to text ────────────────────────────

_Shift = Callable[[float], float]


def can_move(text: PageText, box: Drawn) -> bool:
    """True for a path whose own coordinates run along the page's; never for a picture."""
    if not any(i in text.paths for i in range(box.first, box.last)):
        return False
    frames = [text.paths[i] for i in _own_paths(text, box)]
    return all(
        abs(m[1]) < 1e-6 and abs(m[2]) < 1e-6 and m[0] > _FLAT and abs(m[3]) > _FLAT for m in frames
    )


def _own_paths(text: PageText, box: Drawn) -> Iterator[int]:
    """Path instructions of ``box``, with the clip drawn for it alone.

    Chrome interrupts an underline where a letter crosses it, by clipping:
    ``q (page minus the letters) W* n q (underline) f Q Q``. The clip has to
    move with the line it cuts.
    """
    first = box.first
    depth = 0
    for i in range(box.first - 1, -1, -1):
        op = _op(text.ops[i])
        if op in ("Q", "ET") or op in _PAINT:
            break
        if op == "q":
            depth += 1
            first = i
            if depth == 2:
                break
    return (i for i in range(first, box.last) if i in text.paths)


def shift_drawing(
    text: PageText, box: Drawn, fx: _Shift, fy: _Shift, *, close: tuple[float, float] | None = None
) -> dict[int, list[Any]]:
    """Move a drawing: ``fx`` and ``fy`` give the new page coordinates of its points.

    ``close`` is a stretch of the line whose letters are replaced: gaps cut into
    an underline there, where the old letters crossed it, are closed.
    """
    patch: dict[int, list[Any]] = {}
    around: set[int] = set()  # the sheet the clip is cut from stays as it is
    for shape in _gaps(text, box):
        points = _points(text, shape)
        xs, ys = [x for x, _ in points], [y for _, y in points]
        gap = min(xs) >= box.x0 - EPS and max(xs) <= box.x1 + EPS
        if min(xs) <= box.x0 and max(xs) >= box.x1 and min(ys) <= box.y0 and max(ys) >= box.y1:
            around.update(shape)
        elif gap and close and min(xs) >= close[0] - EPS and max(xs) <= close[1] + EPS:
            patch.update(dict.fromkeys(shape, []))
    for i in _own_paths(text, box):
        if i in around or i in patch:
            continue
        a, _, _, d, e, f = text.paths[i]
        op = _op(text.ops[i])
        v = [float(o) for o in _operands(text.ops[i])]
        if op == "re":
            x0, x1 = fx(v[0] * a + e), fx((v[0] + v[2]) * a + e)
            y0, y1 = fy(v[1] * d + f), fy((v[1] + v[3]) * d + f)
            v = [(x0 - e) / a, (y0 - f) / d, (x1 - x0) / a, (y1 - y0) / d]
        else:
            v[0::2] = [(fx(x * a + e) - e) / a for x in v[0::2]]
            v[1::2] = [(fy(y * d + f) - f) / d for y in v[1::2]]
        patch[i] = [_instruction(op, *(_number(n) for n in v))]
    return patch


def _points(text: PageText, shape: list[int]) -> list[Vec]:
    return [
        point
        for i in shape
        for point in _path_points(_op(text.ops[i]), _operands(text.ops[i]), text.paths[i])
    ]


def _gaps(text: PageText, box: Drawn) -> list[list[int]]:
    """The separate shapes of the clip drawn for ``box``, as instruction indices."""
    shapes: list[list[int]] = []
    for i in _own_paths(text, box):
        if i >= box.first:
            break
        if _op(text.ops[i]) in ("m", "re"):
            shapes.append([])
        if shapes:
            shapes[-1].append(i)
    return shapes


def shift_link(link: Any, fx: _Shift, fy: _Shift) -> None:
    """Move the clickable area of a link."""
    x0, y0, x1, y1 = (float(v) for v in link["/Rect"])
    link["/Rect"] = pikepdf.Array([fx(x0), fy(y0), fx(x1), fy(y1)])
    points = _numbers(link.get("/QuadPoints"))
    if points is not None:
        points[0::2] = [fx(x) for x in points[0::2]]
        points[1::2] = [fy(y) for y in points[1::2]]
        link["/QuadPoints"] = pikepdf.Array(points)


def link_box(link: Any) -> Drawn:
    x0, y0, x1, y1 = (float(v) for v in link["/Rect"])
    return Drawn(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1), 0, 0)


def links(page: pikepdf.Page) -> list[Any]:
    """Annotations that belong to words and move with them: links, highlights, underlines."""
    return [a for a in _annotations(page) if str(a.get("/Subtype")) in _ON_WORDS]


def notes(page: pikepdf.Page) -> list[Drawn]:
    """Where stamps, form fields and other visible annotations stand."""
    return [
        link_box(a)
        for a in _annotations(page)
        if str(a.get("/Subtype")) not in _ON_WORDS | {"/Popup", "/Text"}
        and not int((_numbers([a.get("/F", 0)]) or [0])[0]) & _HIDDEN
    ]


def _annotations(page: pikepdf.Page) -> list[Any]:
    """The annotations of the page that have a place; damaged entries are left out."""
    annots = page.get("/Annots")
    if not isinstance(annots, pikepdf.Array):
        return []
    dictionaries = [a for a in annots if isinstance(a, pikepdf.Dictionary)]
    return [a for a in dictionaries if len(_numbers(a.get("/Rect")) or []) == 4]


# ── Lines and columns ─────────────────────────────────────────────────


@dataclass(slots=True)
class Row:
    """Glyphs that stand on one line, left to right, with the operator of each."""

    y: float
    cells: list[tuple[Token, Show]]

    @property
    def left(self) -> float:
        return self.cells[0][0].x

    @property
    def right(self) -> float:
        """Where the last letter ends. Word puts a space behind every line."""
        return right_edge([t for t, _ in self.cells])


def right_edge(tokens: list[Token]) -> float:
    """Where the last visible glyph ends; the last of all when none is visible."""
    return max(t.x + t.width for t in [t for t in tokens if not t.blank] or tokens)


def _rows_of(text: PageText, em: float) -> list[Row]:
    """All upright text of the page as lines, top to bottom.

    Raised and lowered letters belong to the fuller line they stand next to.
    """
    cells = [(t, s) for s in text.shows.values() if s.upright for t in s.glyphs()]
    cells.sort(key=lambda c: -c[0].y)
    exact: list[Row] = []
    for cell in cells:
        if exact and exact[-1].y - cell[0].y <= 0.1 * em:
            exact[-1].cells.append(cell)
        else:
            exact.append(Row(cell[0].y, [cell]))
    rows: list[Row] = []
    for row in exact:
        if rows and rows[-1].y - row.y <= 0.5 * em:
            above = rows[-1]
            fuller = above.y if len(above.cells) >= len(row.cells) else row.y
            rows[-1] = Row(fuller, [*above.cells, *row.cells])
        else:
            rows.append(row)
    for row in rows:
        row.cells.sort(key=lambda c: c[0].x)
    return rows


def near(ordered: list[float], value: float, by: float) -> int:
    """How many of the ``ordered`` values are within ``by`` of ``value``."""
    return bisect_right(ordered, value + by) - bisect_left(ordered, value - by)


def _edges(row: list[Row]) -> tuple[list[float], list[float], list[float]]:
    """Left edges, right edges and (twice the) middles of the pieces of a line, in order."""
    lefts, rights = [piece.left for piece in row], [piece.right for piece in row]
    middles = [left + right for left, right in zip(lefts, rights, strict=True)]
    return sorted(lefts), sorted(rights), sorted(middles)


def _columns_of(rows: list[Row], em: float) -> list[list[Row]]:
    """Each line cut into its columns.

    A gap too wide for a sentence is one between columns. So is a narrow one
    without a space glyph when a line close by has an edge at the same place: a
    table in plain HTML has its columns 3 points apart. On a page that has no
    space glyphs at all (LaTeX) every word would do that sooner or later, so
    there the next line has to be cut at all the same places.
    """
    tokens = [token for row in rows for token, _ in row.cells]
    spaced = sum(token.blank for token in tokens) > _SPACED * len(tokens)
    pieces: list[list[Row]] = []
    wide: list[list[bool]] = []  # the gap in front of each piece
    for row in rows:
        cut, gaps = [Row(row.y, [row.cells[0]])], [True]
        before = row.cells[0][0]
        end = before.x + before.width
        for cell in row.cells[1:]:
            gap = cell[0].x - end
            too_wide = gap > SENTENCE_GAP * em
            if too_wide or (gap > _NARROW * em and not before.blank and not cell[0].blank):
                cut.append(Row(row.y, []))
                gaps.append(too_wide)
            cut[-1].cells.append(cell)
            before, end = cell[0], max(end, cell[0].x + cell[0].width)
        pieces.append(cut)
        wide.append(gaps)

    def alike(n: int, m: int) -> bool:
        if not 0 <= m < len(rows) or len(pieces[n]) != len(pieces[m]) or len(pieces[n]) < 2:
            return False
        if abs(rows[n].y - rows[m].y) > _NEXT_ROW * em:
            return False
        pairs = list(zip(pieces[n], pieces[m], strict=True))[1:]
        return all(abs(a.left - b.left) <= 0.1 or abs(a.right - b.right) <= 0.1 for a, b in pairs)

    edges = [_edges(row) for row in pieces]

    def edge_nearby(n: int, piece: Row) -> bool:
        own = (piece.left, piece.right, piece.left + piece.right)
        for step in (-1, 1):
            m = n + step
            while 0 <= m < len(rows) and abs(rows[n].y - rows[m].y) <= _NEXT_ROW * em:
                if any(near(theirs, mine, 0.1) for theirs, mine in zip(edges[m], own, strict=True)):
                    return True
                m += step
        return False

    columns: list[list[Row]] = []
    for n, cut in enumerate(pieces):
        narrow = [piece for piece, too_wide in zip(cut, wide[n], strict=True) if not too_wide]
        if spaced:
            table = any(edge_nearby(n, piece) for piece in narrow)
        else:
            table = bool(narrow) and (alike(n, n - 1) or alike(n, n + 1))
        joined = [cut[0]]
        for piece, too_wide in zip(cut[1:], wide[n][1:], strict=True):
            if too_wide or table:
                joined.append(piece)
            else:
                joined[-1] = Row(piece.y, [*joined[-1].cells, *piece.cells])
        columns.append(joined)
    return columns


# ── Lengths ───────────────────────────────────────────────────────────


def glyph_length(
    codes: bytes, show: Show, page: pikepdf.Page, width_cache: GlyphWidthCache
) -> tuple[float, float]:
    """Length of ``codes`` on the page: with and without the spacing after the last."""
    total = spacing = 0.0
    for at in range(0, len(codes), show.byte_width):
        code = int.from_bytes(codes[at : at + show.byte_width], "big")
        width = width_cache.get_width(page, show.font, code) / 1000.0
        widened = code == 0x20 and show.byte_width == 1
        spacing = show.char_spacing + (show.word_spacing if widened else 0.0)
        total += width * show.size + spacing
    unit = math.hypot(show.linear[0], show.linear[1]) * abs(show.scaling)
    unit = math.copysign(unit, show.size)
    return total * unit, (total - spacing) * unit
