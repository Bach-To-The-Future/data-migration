"""What a varchar or char holds: SQL Server's conversion of text to the code page of a collation (Annex C 2.15).

The conversion takes each UTF-16 unit to one byte: the character itself, the character the page fits it to (1252 holds
the Polish L with stroke as L), or `?`. UTF-8 (65001) keeps everything, and no page changes ASCII. The data
(`code_pages.json`) is read from SQL Server by `tools/code_pages.py`."""
from __future__ import annotations

import functools
import json
from importlib import resources

from .errors import UnsupportedCollation

UTF8 = 65001
SUPPORTED = (1252, 1258, UTF8)
UNCONVERTIBLE = "The support library cannot convert text to code page {} yet."


@functools.cache
def _data() -> dict:
    return json.loads(resources.files(__package__).joinpath("code_pages.json").read_text(encoding="utf-8"))


@functools.cache
def _pages() -> dict[str, int]:
    return {name.lower(): int(page) for page, names in _data()["collations"].items() for name in names.split()}


@functools.cache
def conversion(page: int) -> tuple[str, dict[str, str]]:
    """The characters the page holds, and what it fits others to."""
    table = _data()["tables"][str(page)]
    return table["held"], dict(zip(table["best_fit_from"], table["best_fit_to"]))


def code_page(collation: str) -> int | None:
    """SQL Server's `COLLATIONPROPERTY(collation, 'CodePage')`; None for a name it does not have."""
    return _pages().get(collation.lower())


def convert(text: str, page: int) -> str:
    """The text as a varchar of the code page holds it. ASCII is the same under every page; other text under a page that
    is not 1252, 1258 or 65001 raises `UnsupportedCollation`."""
    if text.isascii() or page == UTF8:
        return text
    if page not in SUPPORTED:
        raise UnsupportedCollation(UNCONVERTIBLE.format(page))
    held, best_fit = conversion(page)
    kept = set(held)
    return "".join(c if c in kept else best_fit.get(c, "??" if c > "\uffff" else "?") for c in text)
