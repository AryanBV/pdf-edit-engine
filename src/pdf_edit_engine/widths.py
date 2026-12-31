"""Shared glyph width utilities for pdf-edit-engine.

Extracted from locator.py so both locator and surgeon can access
glyph width lookups without code duplication.
"""

from __future__ import annotations

import logging
import math

import pikepdf

logger = logging.getLogger(__name__)

# Used only when no width is known at all: a simple font that has no ``/Widths``
# and is not one of the standard 14, or a font that cannot be read.
DEFAULT_WIDTH: float = 600.0

# ISO 32000-1 table 117: the width of a CID that ``/W`` does not list, when the
# CIDFont has no ``/DW`` either.
CID_DEFAULT_WIDTH: float = 1000.0

_LAST_CID = 0xFFFF  # codes are two bytes long; a range that goes on is a damaged one


class GlyphWidths(dict[int, float]):
    """Widths a font lists, plus the width it gives to every code it does not list.

    Chrome (Skia/PDF) leaves each glyph whose width equals ``/DW`` out of
    ``/W``, so in its files a code missing from the table is ordinary and its
    width is known. Look widths up with :meth:`width_of`, never with a default
    of your own.

    Attributes:
        default: Width in font units of a code that is not in the table.
    """

    def __init__(self, default: float = DEFAULT_WIDTH) -> None:
        super().__init__()
        self.default = default

    def width_of(self, char_code: int) -> float:
        """Return the width of ``char_code`` in font units."""
        return self.get(char_code, self.default)


def _default_width(value: object, missing: float) -> float:
    """``value`` as a width; ``missing`` when the file has no number there."""
    try:
        width = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return missing
    return width if math.isfinite(width) else missing


def parse_cid_widths(cid_font: pikepdf.Dictionary) -> GlyphWidths:
    """Parse a CIDFont's /W array and /DW into a CID -> width table.

    The /W array uses two formats:
    - [cid_start [w1 w2 ...]] — consecutive widths starting at cid_start
    - [cid_start cid_end width] — range of CIDs with the same width

    Args:
        cid_font: The CIDFont dictionary (DescendantFonts[0]).

    Returns:
        Table mapping CID integers to widths in font units.
    """
    widths = GlyphWidths(_default_width(cid_font.get("/DW"), CID_DEFAULT_WIDTH))
    if "/W" not in cid_font:
        return widths
    w_array: pikepdf.Array = cid_font["/W"]  # type: ignore[assignment]
    w_items: list[pikepdf.Object] = list(w_array)
    room = _LAST_CID + 1  # a table that lists more than all codes repeats itself
    i = 0
    while i < len(w_items):
        cid_start = int(w_items[i])
        i += 1
        if i >= len(w_items):
            break
        next_item = w_items[i]
        if isinstance(next_item, pikepdf.Array):
            # [cid_start [w1, w2, ...]]
            for j in range(len(next_item)):
                widths[cid_start + j] = float(next_item[j])
            i += 1
        else:
            # [cid_start cid_end width]
            if i + 1 >= len(w_items):
                break
            cid_end = int(next_item)
            width = float(w_items[i + 1])
            codes = range(max(cid_start, 0), min(cid_end, _LAST_CID) + 1)[:room]
            room -= len(codes)
            for cid in codes:
                widths[cid] = width
            i += 2
    return widths


def parse_simple_widths(font_dict: pikepdf.Dictionary) -> GlyphWidths:
    """Parse a simple font /Widths array into a char_code -> width table.

    Args:
        font_dict: The font dictionary.

    Returns:
        Table mapping character codes to widths in font units. A code outside
        ``/Widths`` gets the descriptor's ``/MissingWidth`` when there is one.
        A standard font may come without ``/Widths``: every reader has its
        metrics, and so do we.
    """
    if "/Widths" not in font_dict:
        return _standard_widths(font_dict)
    widths = GlyphWidths()
    descriptor = font_dict.get("/FontDescriptor")
    if isinstance(descriptor, pikepdf.Dictionary):
        widths.default = _default_width(descriptor.get("/MissingWidth"), DEFAULT_WIDTH)
    first_char_obj = font_dict.get("/FirstChar")
    first_char = int(first_char_obj) if first_char_obj is not None else 0
    w_arr: pikepdf.Array = font_dict["/Widths"]  # type: ignore[assignment]
    for i in range(len(w_arr)):
        widths[first_char + i] = float(w_arr[i])
    return widths


def _standard_widths(font_dict: pikepdf.Dictionary) -> GlyphWidths:
    """Widths of one of the standard 14 fonts, from the metrics pdfminer ships."""
    from pdfminer.encodingdb import EncodingDB, name2unicode
    from pdfminer.fontmetrics import FONT_METRICS

    widths = GlyphWidths()
    name = str(font_dict.get("/BaseFont", "")).lstrip("/")
    if name not in FONT_METRICS or name in ("Symbol", "ZapfDingbats"):
        return widths  # the two symbol fonts have an encoding of their own
    by_letter = FONT_METRICS[name][1]
    encoding = font_dict.get("/Encoding")
    base = "StandardEncoding"
    differences: list[object] = []
    if isinstance(encoding, pikepdf.Name):
        base = str(encoding).lstrip("/")
    elif isinstance(encoding, pikepdf.Dictionary):
        base = str(encoding.get("/BaseEncoding", "/StandardEncoding")).lstrip("/")
        differences = list(encoding.get("/Differences", []))
    letters = dict(EncodingDB.get_encoding(base))
    code = 0
    for item in differences:
        if isinstance(item, pikepdf.Name):
            try:
                letters[code] = name2unicode(str(item).lstrip("/"))
            except (KeyError, ValueError):
                letters.pop(code, None)
            code += 1
        else:
            code = int(item)  # type: ignore[call-overload]
    for code, letter in letters.items():
        if letter in by_letter:
            widths[code] = float(by_letter[letter])
    return widths


def width_cache_key(
    font_obj: pikepdf.Object,
    font_name: str,
) -> tuple[int, int, str]:
    """Compute a width-cache key from an already-resolved font dict.

    Mirrors :meth:`encoding.FontResolverCache._make_key` but takes the
    *already-resolved* font object directly — it does NOT perform the
    ``page['/Resources']['/Font']`` lookup itself. This keeps the helper
    resource-scope agnostic so future per-element resource-scope work
    (B.2) can reuse it without a second refactor.

    Two distinct font dictionaries that happen to share a resource name
    (e.g. ``/F1`` on different pages) get distinct objgen pairs and so do
    NOT alias in the width cache. Inline/direct font dicts have no
    ``objgen`` and fall back to ``(0, 0)``; the trailing ``font_name``
    disambiguates two distinct inline fonts that share that fallback.

    Args:
        font_obj: The resolved font dictionary object.
        font_name: Font resource name (e.g., 'F1').

    Returns:
        A ``(objgen[0], objgen[1], font_name)`` cache key.
    """
    try:
        objgen = font_obj.objgen
    except AttributeError:
        objgen = (0, 0)  # inline (direct) font dict — rare
    return (objgen[0], objgen[1], font_name)


class GlyphWidthCache:
    """Caches parsed font width tables for efficient per-glyph lookups.

    Keyed on the font dict's object generation pair (not the bare resource
    name), so two distinct same-named fonts (e.g. ``/F1`` on different
    pages) do not alias. See :func:`width_cache_key`.
    """

    def __init__(self) -> None:
        self._cache: dict[tuple[int, int, str], GlyphWidths] = {}

    def clear(self) -> None:
        """Discard all cached width tables."""
        self._cache.clear()

    def evict(self, page: pikepdf.Page, font_name: str) -> None:
        """Drop cached widths for a single font (e.g. after extend_subset).

        Use this when a font's ``/W`` (or ``/Widths``) array was mutated
        (new glyphs added via Tier 1 or Tier 1.5 extension) so that the
        next ``get_width`` call re-parses the fresh data instead of
        returning ``DEFAULT_WIDTH`` for newly-added CIDs. An in-place
        array mutation does NOT change the font dict's objgen, so the
        objgen re-key fixes aliasing but not staleness — this manual
        eviction remains required.

        Args:
            page: The page containing the font.
            font_name: Font resource name (e.g., 'F1').
        """
        font_obj = self._resolve_font_obj(page, font_name)
        if font_obj is None:
            return
        self._cache.pop(width_cache_key(font_obj, font_name), None)

    def get_width(
        self,
        page: pikepdf.Page,
        font_name: str,
        char_code: int,
    ) -> float:
        """Return glyph width in font units (divide by 1000 for text space).

        Args:
            page: The page containing the font.
            font_name: Font resource name (e.g., 'F1').
            char_code: The character/CID code.

        Returns:
            Width in font units: the listed one, else the font's own default
            (``/DW``, ``/MissingWidth``), else 600 when the font cannot be read.
        """
        return self.table(page, font_name).width_of(char_code)

    def table(self, page: pikepdf.Page, font_name: str) -> GlyphWidths:
        """Return all widths of a font at once, for code that measures whole pages."""
        font_obj = self._resolve_font_obj(page, font_name)
        if font_obj is None:
            return GlyphWidths()
        key = width_cache_key(font_obj, font_name)
        if key not in self._cache:
            self._cache[key] = self._parse_widths(font_obj, font_name)
        return self._cache[key]

    def _resolve_font_obj(
        self,
        page: pikepdf.Page,
        font_name: str,
    ) -> pikepdf.Object | None:
        """Resolve the font dict object from page resources, or ``None``."""
        font_key = font_name if font_name.startswith("/") else f"/{font_name}"
        try:
            return page["/Resources"]["/Font"][font_key]
        except (KeyError, TypeError):
            logger.warning("Font %s not found in page resources", font_name)
            return None

    def _parse_widths(
        self,
        font_obj: pikepdf.Object,
        font_name: str,
    ) -> GlyphWidths:
        font_dict = pikepdf.Dictionary(font_obj)  # type: ignore[arg-type]
        subtype_obj = font_dict.get("/Subtype")
        subtype = str(subtype_obj) if subtype_obj is not None else ""
        if subtype == "/Type0":
            # CIDFont — widths in DescendantFonts[0]/W
            try:
                cid_font = font_dict["/DescendantFonts"][0]
                return parse_cid_widths(
                    pikepdf.Dictionary(cid_font),  # type: ignore[arg-type]
                )
            except (KeyError, IndexError):
                logger.warning("Cannot parse /W for CIDFont %s", font_name)
                return GlyphWidths()
        else:
            return parse_simple_widths(font_dict)
