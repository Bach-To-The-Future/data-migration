"""Which string comparisons the support library reproduces exactly: the one place that the library's column helpers and
the generator ask. A case that is not exact raises `UnsupportedCollation`."""
from __future__ import annotations

from .errors import UnsupportedCollation

ORDERED_COLLATION = "SQL_Latin1_General_CP1_CI_AS"
_WINDOWS_COLLATION = "Latin1_General_CI_AS"
_WINDOWS_CS_COLLATION = "Latin1_General_CS_AS"


def fold_table(collation: str, unit: str) -> str | None:
    """The fold table that equality uses for strings of this unit ("bytes" or "utf16_units") under the collation; None where
    only trailing spaces are dropped. Unicode strings compare by Windows rules even under an SQL_ collation."""
    if unit not in ("bytes", "utf16_units"):
        raise ValueError(f"unit must be 'bytes' or 'utf16_units', not {unit!r}")
    name = collation.lower()
    if name.endswith(("_bin", "_bin2")) or (name == "sql_latin1_general_cp1_cs_as" and unit == "bytes"):
        return None
    if name in (_WINDOWS_CS_COLLATION.lower(), "sql_latin1_general_cp1_cs_as"):
        return _WINDOWS_CS_COLLATION
    if name == ORDERED_COLLATION.lower():
        return ORDERED_COLLATION if unit == "bytes" else _WINDOWS_COLLATION
    if name == _WINDOWS_COLLATION.lower():
        return _WINDOWS_COLLATION
    raise UnsupportedCollation(f"The support library cannot compare strings exactly under the collation {collation} yet.")


def missing_equality(collation: str, unit: str) -> str | None:
    """The message, less the character, with which equality refuses a character beyond code page 1252; None where no
    character is refused (unit "bytes", or nothing but trailing spaces is dropped)."""
    if fold_table(collation, unit) is None or unit != "utf16_units":
        return None
    return f"Collation {collation}, unit {unit}: the equality table has no entry for the character "


def check_ordering(collation: str) -> None:
    """Raise unless the library orders strings exactly under the collation."""
    if collation.lower() != ORDERED_COLLATION.lower():
        raise UnsupportedCollation(f"The support library orders strings exactly only under {ORDERED_COLLATION}, not {collation}.")
