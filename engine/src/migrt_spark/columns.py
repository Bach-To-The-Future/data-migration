"""Column helpers that give SQL Server's answer where Spark's built-in gives another: comparing, grouping, ordering and
picking among strings under a collation, and `uniqueidentifier` values (Annex C, section 2). Generated code reaches them
as `ss.columns.<name>`.

An argument that is a `str` is a column name, as in `F.col`; a NULL stays NULL. `unit` is "bytes" for `varchar` and `char`
and "utf16_units" for `nvarchar` and `nchar`. A collation the library cannot reproduce exactly raises `UnsupportedCollation`
when the helper is called, and a character the ordering table does not cover fails the Spark query when the value is
evaluated, never a wrong answer. Every public function here is recorded in the API manifest (`registry`), with its own version.
SQL Server's tests of these helpers compare each with SQL Server, never with a table written here."""
from __future__ import annotations

import functools
import json
import operator
import sys
from importlib import resources
from typing import Union

from pyspark.sql import Column
from pyspark.sql import functions as F

from . import registry
from .errors import UnsupportedCollation
from .registry import helper

Value = Union[Column, str]

_UNSUPPORTED_TOKENS = {"AI", "KS", "WS", "SC", "VSS", "UTF8"}
_SUPPORTED_TOKENS = {"CI", "CS", "AS", "BIN", "BIN2"}
_ORDERED_COLLATION = "SQL_Latin1_General_CP1_CI_AS"
_EQUALITY = {"=": operator.eq, "<>": operator.ne}
_ORDERING = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}
_GUID = r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"

_ORDER_CAVEAT = ("Ordering is exact only under SQL_Latin1_General_CP1_CI_AS: for unit 'bytes' over the characters of code page 1252 "
                 "that a varchar holds, and for unit 'utf16_units' over the ASCII letters, digits and space only. A string with "
                 "any other character makes the Spark query fail when it is evaluated, naming the collation and the character. "
                 "Of two strings that are equal under the collation, MIN and MAX may return either spelling.")
_EQUAL_CAVEAT = ("Exact for varchar and char (code page 1252) values under SQL_Latin1_General_CP1_CI_AS, SQL_Latin1_General_CP1_CS_AS, "
                 "Latin1_General_CI_AS and Latin1_General_BIN2. For nvarchar and nchar, SQL Server compares by Windows rules even under an "
                 "SQL_ collation (for example the letters with a caron fold their case and the ligature of s and s equals 'ss'), and by "
                 "Latin1_General_CI_AS also ignores width; the key does not reproduce that beyond code page 1252. Any collation with an "
                 "accent-insensitive, kana-sensitive, width-sensitive, supplementary-character, variable-selector or UTF-8 form raises "
                 "UnsupportedCollation, and so does a case-insensitive collation the library has no case folding for.")


def _col(value: Value) -> Column:
    return F.col(value) if isinstance(value, str) else value


def _tokens(collation: str) -> set[str]:
    return set(collation.upper().replace("-", "_").split("_"))


def _case_insensitive(collation: str) -> bool:
    tokens = _tokens(collation)
    if tokens & _UNSUPPORTED_TOKENS or not tokens & _SUPPORTED_TOKENS:
        raise UnsupportedCollation(f"The support library cannot compare strings exactly under the collation {collation} yet.")
    return "CI" in tokens


def _unit(unit: str) -> str:
    if unit not in ("bytes", "utf16_units"):
        raise ValueError(f"unit must be 'bytes' or 'utf16_units', not {unit!r}")
    return unit


@functools.cache
def _data() -> dict:
    return json.loads(resources.files(__package__).joinpath("collation_weights.json").read_text(encoding="utf-8"))


def _known(table: dict, collation: str) -> dict | None:
    """The entry of a table keyed by collation name, whatever the case of `collation`."""
    return next((entry for name, entry in table.items() if name.lower() == collation.lower()), None)


def _ordering_key(value: Column, collation: str, unit: str) -> Column:
    """An array of two arrays of weights, accent-insensitive then accent-sensitive, each ended by the weight of the space
    that the shorter of two strings is padded with; Spark orders it as SQL Server orders the string. A character that
    sorts as two letters (such as the ligature of a and e) counts as those two letters, and its second letter weighs just
    more than every accented form of that letter. The accent-sensitive weights are doubled to make room for that."""
    if collation.lower() != _ORDERED_COLLATION.lower():
        raise UnsupportedCollation(f"The support library orders strings exactly only under SQL_Latin1_General_CP1_CI_AS, not {collation}.")
    unit_table = _data()["collations"][_ORDERED_COLLATION][_unit(unit)]
    table, expansions = unit_table["weights"], unit_table["expansions"]
    top = {}
    for sensitive, *insensitive in table.values():
        if len(insensitive) == 1:
            top[insensitive[0]] = max(top.get(insensitive[0], 0), sensitive)
    entries = []
    for char, (sensitive, *_) in table.items():
        letters = expansions.get(char, char)
        first = [F.lit(table[x][1]) for x in letters]
        second = [F.lit(2 * table[x][0]) for x in letters[:-1]] + [F.lit(2 * top[table[letters[-1]][1]] + 1 if char in expansions else 2 * sensitive)]
        entries += [F.lit(char), F.array(F.array(*first), F.array(*second))]
    weight = F.create_map(*entries)
    missing = F.lit(f"Collation {collation}, unit {unit}: the ordering table has no weight for the character ")
    chars = F.filter(F.split(F.rtrim(value), ""), lambda c: c != "")
    ranks = F.transform(chars, lambda c: F.coalesce(F.try_element_at(weight, c), F.raise_error(F.concat(missing, c))))
    space = table[" "]
    first = _padded(F.flatten(F.transform(ranks, lambda r: r[0])), space[1])
    second = _padded(F.flatten(F.transform(ranks, lambda r: r[1])), 2 * space[0])
    return F.when(value.isNotNull(), F.array(first, second))


def _padded(weights: Column, space: int) -> Column:
    """The weights of a string without trailing spaces, doubled and ended so that Spark's array order is the order of the
    string padded with spaces for ever: the weight 2*space ends the array, and a space is 2*space, or one less where the
    first character after its run of spaces weighs less than a space, so that this character is compared with the padding."""
    def step(acc: Column, w: Column) -> Column:
        is_space = w == space
        element = F.when(is_space, 2 * space - F.when(acc["low"], 1).otherwise(0)).otherwise(2 * w)
        return F.struct(F.concat(F.array(element), acc["out"]).alias("out"), F.when(is_space, acc["low"]).otherwise(w < space).alias("low"))

    start = F.struct(F.array().cast("array<int>").alias("out"), F.lit(False).alias("low"))
    return F.concat(F.aggregate(F.reverse(weights), start, step)["out"], F.array(F.lit(2 * space)))


@helper(family="comparison", version="1.0.0", differences=["2.1", "2.3", "2.4", "2.5", "2.7"],
        naive_built_in="Column == and !=, and Column <, <=, > and >= on strings", caveat=_ORDER_CAVEAT)
def compare(op: str, a: Value, b: Value, *, collation: str, unit: str) -> Column:
    """`a op b` as SQL Server compares strings under the collation: NULL if either side is NULL, trailing spaces never count."""
    if op in _EQUALITY:
        _unit(unit)
        return _EQUALITY[op](key(a, collation=collation), key(b, collation=collation))
    if op not in _ORDERING:
        raise ValueError(f"unknown comparison operator {op!r}")
    return _ORDERING[op](_ordering_key(_col(a), collation, unit), _ordering_key(_col(b), collation, unit))


@helper(family="comparison", version="1.0.0", differences=["2.1", "2.3", "2.4", "2.5"], naive_built_in="Column ==", caveat=_EQUAL_CAVEAT)
def equal(a: Value, b: Value, *, collation: str) -> Column:
    """`a = b` as SQL Server compares strings under the collation."""
    return key(a, collation=collation) == key(b, collation=collation)


@helper(family="comparison", version="1.0.0", differences=["2.1", "2.3", "2.4", "2.5"], naive_built_in="Column !=", caveat=_EQUAL_CAVEAT)
def not_equal(a: Value, b: Value, *, collation: str) -> Column:
    """`a <> b` as SQL Server compares strings under the collation."""
    return key(a, collation=collation) != key(b, collation=collation)


@helper(family="comparison", version="1.0.0", differences=["2.1", "2.2", "2.3", "2.4", "2.5"],
        naive_built_in="the string column itself as a join, GROUP BY or DISTINCT key", caveat=_EQUAL_CAVEAT)
def key(value: Value, *, collation: str) -> Column:
    """A value that equals another exactly when the two strings are equal under the collation, for joins, grouping and distinct."""
    v = _col(value)
    if not _case_insensitive(collation):
        return F.rtrim(v)
    folds = _known(_data()["equality_folds"], collation)
    if folds is None:
        raise UnsupportedCollation(f"The support library has no case folding for the collation {collation} yet, so it cannot "
                                   "compare strings exactly under it.")
    fold = F.create_map(*[F.lit(x) for pair in folds.items() for x in pair])
    chars = F.filter(F.split(v, ""), lambda c: c != "")
    return F.when(v.isNotNull(), F.rtrim(F.concat_ws("", F.transform(chars, lambda c: F.coalesce(F.try_element_at(fold, c), F.lower(c))))))


@helper(family="comparison", version="1.0.0", differences=["2.2"], naive_built_in="Column.isin", caveat=_EQUAL_CAVEAT)
def in_list(value: Value, items: list[Value], *, collation: str) -> Column:
    """`value IN (items)` as SQL Server compares strings under the collation: a NULL item makes a non-match unknown."""
    if not items:
        raise ValueError("in_list needs at least one item")
    return functools.reduce(operator.or_, [equal(value, item, collation=collation) for item in items])


@helper(family="comparison", version="1.0.0", differences=["2.1", "2.4"], naive_built_in="F.nullif", caveat=_EQUAL_CAVEAT)
def null_if_equal(a: Value, b: Value, *, collation: str) -> Column:
    """`NULLIF(a, b)` under the collation: NULL when the two are equal, else `a` as it was written."""
    return F.when(equal(a, b, collation=collation), F.lit(None)).otherwise(_col(a))


@helper(family="comparison", version="1.0.0", differences=["2.7"], naive_built_in="Column.between", caveat=_ORDER_CAVEAT)
def between(value: Value, low: Value, high: Value, *, collation: str, unit: str) -> Column:
    """`value BETWEEN low AND high` as SQL Server compares strings under the collation."""
    return compare(">=", value, low, collation=collation, unit=unit) & compare("<=", value, high, collation=collation, unit=unit)


@helper(family="comparison", version="1.0.0", differences=["2.7"], naive_built_in="orderBy on the string column", caveat=_ORDER_CAVEAT)
def sort_key(value: Value, *, collation: str, unit: str) -> Column:
    """A Column to `orderBy`: ascending order is SQL Server's `ORDER BY` under the collation."""
    return _ordering_key(_col(value), collation, unit)


@helper(family="comparison", version="1.0.0", differences=["2.7"], naive_built_in="F.min on the string column", caveat=_ORDER_CAVEAT)
def minimum(value: Value, *, collation: str, unit: str) -> Column:
    """The aggregate `MIN(value)` under the collation; of two spellings that are equal either may be returned."""
    return F.min_by(_col(value), _ordering_key(_col(value), collation, unit))


@helper(family="comparison", version="1.0.0", differences=["2.7"], naive_built_in="F.max on the string column", caveat=_ORDER_CAVEAT)
def maximum(value: Value, *, collation: str, unit: str) -> Column:
    """The aggregate `MAX(value)` under the collation; of two spellings that are equal either may be returned."""
    return F.max_by(_col(value), _ordering_key(_col(value), collation, unit))


def _guid_key(value: Column) -> Column:
    """The hex digits in the order SQL Server compares the 16 bytes of a uniqueidentifier: the last group, then the fourth,
    then the third, second and first with the bytes of each reversed."""
    h = F.lower(F.regexp_replace(value, "-", ""))
    parts = [h.substr(21, 12), h.substr(17, 4), h.substr(15, 2), h.substr(13, 2), h.substr(11, 2), h.substr(9, 2),
             h.substr(7, 2), h.substr(5, 2), h.substr(3, 2), h.substr(1, 2)]
    return F.when(value.isNull(), F.lit(None)).when(value.rlike(_GUID), F.concat(*parts)).otherwise(
        F.raise_error(F.concat(F.lit("Not a uniqueidentifier: "), value)))


@helper(family="comparison", version="1.0.0", differences=["2.14"], naive_built_in="Column ==, <> and <, <=, >, >= on the guid text")
def guid_compare(op: str, a: Value, b: Value) -> Column:
    """`a op b` over uniqueidentifier values given as `8-4-4-4-12` hex text, as SQL Server compares them."""
    if op not in _EQUALITY and op not in _ORDERING:
        raise ValueError(f"unknown comparison operator {op!r}")
    return {**_EQUALITY, **_ORDERING}[op](_guid_key(_col(a)), _guid_key(_col(b)))


@helper(family="comparison", version="1.0.0", differences=["2.14"], naive_built_in="orderBy on the guid text")
def guid_sort_key(value: Value) -> Column:
    """A Column to `orderBy`: ascending order is SQL Server's `ORDER BY` over uniqueidentifier values given as text."""
    return _guid_key(_col(value))


registry.require_all(sys.modules[__name__])
