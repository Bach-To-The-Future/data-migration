"""Column helpers that give SQL Server's answer where Spark's built-in gives another: comparing, grouping, ordering and
picking among strings under a collation, and `uniqueidentifier` values (Annex C, section 2). Generated code reaches them
as `ss.columns.<name>`.

An argument that is a `str` is a column name, as in `F.col`; a NULL stays NULL. `unit` is "bytes" for `varchar` and `char`
and "utf16_units" for `nvarchar` and `nchar`. A collation the library cannot reproduce exactly raises `UnsupportedCollation`
when the helper is called. A character the ordering table does not cover, and for equality a character beyond code page
1252 in an nvarchar string under a collation that is not binary, fails the Spark query when the value is evaluated, never a
wrong answer. Every public function here is recorded in the API manifest (`registry`), with its own version.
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

from . import code_pages, exactness, registry
from .registry import helper

Value = Union[Column, str]

_EQUALITY = {"=": operator.eq, "<>": operator.ne}
_ORDERING = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}
_GUID = r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"

_ORDER_CAVEAT = ("Ordering is exact only under SQL_Latin1_General_CP1_CI_AS: for unit 'bytes' over the characters of code page 1252 "
                 "that a varchar holds, and for unit 'utf16_units' over the ASCII letters, digits and space only. A string with "
                 "any other character makes the Spark query fail when it is evaluated, naming the collation and the character. "
                 "Of two strings that are equal under the collation, MIN and MAX may return either spelling.")
_EQUAL_CAVEAT = ("Exact over the characters of code page 1252 under any binary (_BIN, _BIN2) collation, Latin1_General_CI_AS, "
                 "Latin1_General_CS_AS, SQL_Latin1_General_CP1_CI_AS and SQL_Latin1_General_CP1_CS_AS. For unit 'utf16_units' SQL Server "
                 "compares by Windows rules even under an SQL_ collation, and under a collation that is not binary a character beyond "
                 "code page 1252 in an nvarchar string makes the Spark query fail when the value is evaluated, naming the collation and the character. Every other case "
                 "raises UnsupportedCollation.")


def _col(value: Value) -> Column:
    return F.col(value) if isinstance(value, str) else value


@functools.cache
def _data() -> dict:
    return json.loads(resources.files(__package__).joinpath("collation_weights.json").read_text(encoding="utf-8"))


@functools.cache
def _covered() -> list[str]:
    """The 256 characters that a varchar of code page 1252 holds: the characters equality is exact for."""
    return list(_data()["collations"][exactness.ORDERED_COLLATION]["bytes"]["weights"])


def _equality_check(value: Column, collation: str, unit: str) -> Column:
    """True for every value, but fails the Spark query on a character beyond code page 1252 in an nvarchar string whose
    equality is folded."""
    message = exactness.missing_equality(collation, unit)
    if message is None:
        return F.lit(True)
    chars = F.filter(F.split(value, ""), lambda c: c != "")
    ok = F.forall(chars, lambda c: F.when(c.isin(_covered()), True).otherwise(F.raise_error(F.concat(F.lit(message), c))))
    return F.coalesce(ok, F.lit(True))


def _ordering_key(value: Column, collation: str, unit: str) -> Column:
    """An array of two arrays of weights, accent-insensitive then accent-sensitive, each ended by the weight of the space
    that the shorter of two strings is padded with; Spark orders it as SQL Server orders the string. A character that
    sorts as two letters (such as the ligature of a and e) counts as those two letters, and its second letter weighs just
    more than every accented form of that letter. The accent-sensitive weights are doubled to make room for that."""
    exactness.check_ordering(collation)
    exactness.fold_table(collation, unit)     # refuses a unit that is neither
    ranked, space = _ranks(unit)
    entries = []
    for char, (first, second) in ranked.items():
        entries += [F.lit(char), F.array(F.array(*map(F.lit, first)), F.array(*map(F.lit, second)))]
    weight = F.create_map(*entries)
    missing = F.lit(f"Collation {collation}, unit {unit}: the ordering table has no weight for the character ")
    chars = F.filter(F.split(F.rtrim(value), ""), lambda c: c != "")
    ranks = F.transform(chars, lambda c: F.coalesce(F.try_element_at(weight, c), F.raise_error(F.concat(missing, c))))
    first = _padded(F.flatten(F.transform(ranks, lambda r: r[0])), space[1])
    second = _padded(F.flatten(F.transform(ranks, lambda r: r[1])), 2 * space[0])
    return F.when(value.isNotNull(), F.array(first, second))


@functools.cache
def _ranks(unit: str) -> tuple[dict[str, tuple[list[int], list[int]]], list[int]]:
    """For each character the ordering table covers, its accent-insensitive and accent-sensitive weights; and the table's
    entry for the space."""
    unit_table = _data()["collations"][exactness.ORDERED_COLLATION][unit]
    table, expansions = unit_table["weights"], unit_table["expansions"]
    top = {}
    for sensitive, *insensitive in table.values():
        if len(insensitive) == 1:
            top[insensitive[0]] = max(top.get(insensitive[0], 0), sensitive)
    ranked = {}
    for char, (sensitive, *_) in table.items():
        letters = expansions.get(char, char)
        first = [table[x][1] for x in letters]
        second = [2 * table[x][0] for x in letters[:-1]] + [2 * top[table[letters[-1]][1]] + 1 if char in expansions else 2 * sensitive]
        ranked[char] = (first, second)
    return ranked, table[" "]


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


@helper(family="comparison", version="1.3.0", twin="ss.twin.compare", differences=["2.1", "2.3", "2.4", "2.5", "2.7"],
        naive_built_in="Column == and !=, and Column <, <=, > and >= on strings",
        caveat=_ORDER_CAVEAT + " For nvarchar equality (= and <>) under a collation that is not binary, a character beyond code page 1252 "
        "also fails the query.")
def compare(op: str, a: Value, b: Value, *, collation: str, unit: str) -> Column:
    """`a op b` as SQL Server compares strings under the collation: NULL if either side is NULL, trailing spaces never count."""
    if op in _EQUALITY:
        return _EQUALITY[op](key(a, collation=collation, unit=unit), key(b, collation=collation, unit=unit))
    if op not in _ORDERING:
        raise ValueError(f"unknown comparison operator {op!r}")
    return _ORDERING[op](_ordering_key(_col(a), collation, unit), _ordering_key(_col(b), collation, unit))


@helper(family="comparison", version="1.3.0", twin="ss.twin.compare", differences=["2.1", "2.3", "2.4", "2.5"], naive_built_in="Column ==", caveat=_EQUAL_CAVEAT)
def equal(a: Value, b: Value, *, collation: str, unit: str) -> Column:
    """`a = b` as SQL Server compares strings under the collation."""
    return key(a, collation=collation, unit=unit) == key(b, collation=collation, unit=unit)


@helper(family="comparison", version="1.3.0", twin="ss.twin.compare", differences=["2.1", "2.3", "2.4", "2.5"], naive_built_in="Column !=", caveat=_EQUAL_CAVEAT)
def not_equal(a: Value, b: Value, *, collation: str, unit: str) -> Column:
    """`a <> b` as SQL Server compares strings under the collation."""
    return key(a, collation=collation, unit=unit) != key(b, collation=collation, unit=unit)


@helper(family="comparison", version="1.2.0", differences=["2.1", "2.2", "2.3", "2.4", "2.5"],
        naive_built_in="the string column itself as a join, GROUP BY or DISTINCT key", caveat=_EQUAL_CAVEAT)
def key(value: Value, *, collation: str, unit: str) -> Column:
    """A value that equals another exactly when the two strings are equal under the collation, for joins, grouping and distinct."""
    v = _col(value)
    table = exactness.fold_table(collation, unit)
    if table is None:
        return F.rtrim(v)
    folds = _data()["equality_folds"][table]
    fold = F.create_map(*[F.lit(x) for pair in folds.items() for x in pair])
    chars = F.filter(F.split(v, ""), lambda c: c != "")
    return F.when(v.isNotNull() & _equality_check(v, collation, unit), F.rtrim(F.concat_ws("", F.transform(chars, lambda c: F.coalesce(F.try_element_at(fold, c), c if "_CS_" in table else F.lower(c))))))


@helper(family="comparison", version="1.3.0", twin="ss.twin.in_list", differences=["2.2"], naive_built_in="Column.isin", caveat=_EQUAL_CAVEAT)
def in_list(value: Value, items: list[Value], *, collation: str, unit: str) -> Column:
    """`value IN (items)` as SQL Server compares strings under the collation: a NULL item makes a non-match unknown."""
    if not items:
        raise ValueError("in_list needs at least one item")
    return functools.reduce(operator.or_, [equal(value, item, collation=collation, unit=unit) for item in items])


@helper(family="comparison", version="1.2.0", differences=["2.1", "2.4"], naive_built_in="F.nullif", caveat=_EQUAL_CAVEAT)
def null_if_equal(a: Value, b: Value, *, collation: str, unit: str) -> Column:
    """`NULLIF(a, b)` under the collation: NULL when the two are equal, else `a` as it was written."""
    return F.when(equal(a, b, collation=collation, unit=unit), F.lit(None)).otherwise(_col(a))


@helper(family="comparison", version="1.1.0", twin="ss.twin.between", differences=["2.7"], naive_built_in="Column.between", caveat=_ORDER_CAVEAT)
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


@helper(family="comparison", version="1.1.0", twin="ss.twin.guid_compare", differences=["2.14"], naive_built_in="Column ==, <> and <, <=, >, >= on the guid text")
def guid_compare(op: str, a: Value, b: Value) -> Column:
    """`a op b` over uniqueidentifier values given as `8-4-4-4-12` hex text, as SQL Server compares them."""
    if op not in _EQUALITY and op not in _ORDERING:
        raise ValueError(f"unknown comparison operator {op!r}")
    return {**_EQUALITY, **_ORDERING}[op](_guid_key(_col(a)), _guid_key(_col(b)))


@helper(family="comparison", version="1.0.0", differences=["2.14"], naive_built_in="orderBy on the guid text")
def guid_sort_key(value: Value) -> Column:
    """A Column to `orderBy`: ascending order is SQL Server's `ORDER BY` over uniqueidentifier values given as text."""
    return _guid_key(_col(value))


@helper(family="string", version="1.0.0", twin="ss.twin.to_string", differences=["2.15"],
        naive_built_in="the string as it is")
def to_code_page(value: Value, *, code_page: int) -> Column:
    """The value as a varchar of the code page holds it: NULL stays NULL. Under a page that is not 1252, 1258 or 65001 a
    value that is not ASCII fails the Spark query when it is evaluated."""
    v = _col(value)
    if code_page == code_pages.UTF8:
        return v
    if code_page not in code_pages.SUPPORTED:
        message = F.lit(f"The support library cannot convert text to code page {code_page} yet.")
        return F.when(v.isNull() | v.rlike(r"^[\x00-\x7F]*$"), v).otherwise(F.raise_error(message))
    held, best_fit = code_pages._conversion(code_page)
    kept = "".join(f"\\x{{{ord(c):X}}}" for c in held)
    # a character beyond the BMP is two UTF-16 units, so two question marks
    paired = F.regexp_replace(v, r"[\x{10000}-\x{10FFFF}]", "??")
    return F.regexp_replace(F.translate(paired, "".join(best_fit), "".join(best_fit.values())), f"[^{kept}]", "?")


registry.require_all(sys.modules[__name__])
