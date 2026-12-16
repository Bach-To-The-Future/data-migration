"""The support library's comparison and collation column helpers (`migrt_spark.columns`): each gives SQL Server's answer
for string and `uniqueidentifier` comparison, equality keys and ordering (Annex C 2.1 to 2.5 and 2.7, and the guid byte
order). SQL Server is the oracle for every expected value; the strings tried are inputs only. The API manifest lists
each helper with its version."""
from __future__ import annotations

import importlib.resources
import inspect
import itertools
import json
import pathlib
import random
import re
import tomllib

import pytest
from pyspark.sql import Column, DataFrame, functions as F

import migrt_spark as lib
import support_columns_cases as cases

ANNEX_C = pathlib.Path(__file__).parents[2] / "docs" / "spec" / "annex-c-differences-sql-server.md"
PYPROJECT = pathlib.Path(__file__).parents[1] / "pyproject.toml"
HELPERS = ["compare", "equal", "not_equal", "key", "in_list", "null_if_equal", "between", "sort_key", "minimum", "maximum",
           "guid_compare", "guid_sort_key"]
ORDERING_HELPERS = ["compare", "between", "sort_key", "minimum", "maximum"]
# The helpers given a `unit` (and `compare`, whose equality answer changed with it).
UNIT_HELPERS = ["key", "equal", "not_equal", "in_list", "null_if_equal"]
# Each helper with a twin for procedural values, and that twin; each of these took one more minor version with it.
TWINS = {"compare": "ss.twin.compare", "equal": "ss.twin.compare", "not_equal": "ss.twin.compare",
         "between": "ss.twin.between", "in_list": "ss.twin.in_list", "guid_compare": "ss.twin.guid_compare"}
VERSIONS = {**dict.fromkeys(HELPERS, "1.0.0"), "key": "1.1.0", "null_if_equal": "1.1.0", "compare": "1.2.0",
            "equal": "1.2.0", "not_equal": "1.2.0", "in_list": "1.2.0", "between": "1.1.0", "guid_compare": "1.1.0"}
UNITS = ["bytes", "utf16_units"]
OPS = {"=": "=", "<>": "<>", "<": "<", "<=": "<=", ">": ">", ">=": ">="}


# ---------------------------------------------------------------- the oracle's side

_CHARS: dict[int, str] = {}


def charmap(duo) -> dict[int, str]:
    """Byte of code page 1252 -> the Unicode character SQL Server holds there, as SQL Server says."""
    if not _CHARS:
        rows = duo.tsql("SELECT n, UNICODE(CAST(CAST(n AS binary(1)) AS varchar(1))) AS u FROM (SELECT TOP 256 "
                        "ROW_NUMBER() OVER (ORDER BY (SELECT 1)) - 1 AS n FROM sys.all_objects) t ORDER BY n")
        _CHARS.update({r["n"]: chr(r["u"]) for r in rows})
        assert len(_CHARS) == 256 and len(set(_CHARS.values())) == 256
    return _CHARS


def literal(duo, value: str | None, unit: str) -> str:
    """The T-SQL value of a string as varchar (its bytes) or nvarchar (its UTF-16 units), written as hex so no client
    conversion is involved."""
    if value is None:
        return "CAST(NULL AS varchar(8000))" if unit == "bytes" else "CAST(NULL AS nvarchar(4000))"
    if unit == "bytes":
        inverse = {c: b for b, c in charmap(duo).items()}
        return f"CAST(0x{bytes(inverse[c] for c in value).hex()} AS varchar(8000))"
    return f"CAST(0x{value.encode('utf-16-le').hex()} AS nvarchar(4000))"


def tri(condition: str) -> str:
    return f"CASE WHEN {condition} THEN 1 WHEN NOT ({condition}) THEN 0 END"


def boolean(value) -> bool | None:
    return None if value is None else bool(value)


def load(duo, name: str, unit: str, rows: list[tuple], columns: int = 1, grouped: bool = False) -> DataFrame:
    """The rows `(id, s0, s1, ...)` (with `grouped`, `(id, g, s0, ...)`) as a table on SQL Server (an int column g, and
    varchar or nvarchar columns c0, c1, ...) and as a Spark DataFrame with the same column names, the c columns STRING."""
    sql_type = "varchar(40)" if unit == "bytes" else "nvarchar(40)"
    lead = 2 if grouped else 1
    duo.tsql(f"CREATE TABLE {{s}}.[{name}] (id int NOT NULL PRIMARY KEY, " + ("g int NULL, " if grouped else "")
             + ", ".join(f"c{i} {sql_type} NULL" for i in range(columns)) + ")")
    for start in range(0, len(rows), 500):
        values = ", ".join("(" + ", ".join([str(x) for x in r[:lead]] + [literal(duo, s, unit) for s in r[lead:]]) + ")"
                           for r in rows[start:start + 500])
        duo.tsql(f"INSERT INTO {{s}}.[{name}] VALUES {values}")
    schema = "id int, " + ("g int, " if grouped else "") + ", ".join(f"c{i} string" for i in range(columns))
    return duo.spark.createDataFrame(rows, schema)


def oracle(duo, sql: str, names: list[str]) -> dict[int, tuple]:
    """`sql` selects `id` and the named columns; the result is id -> values."""
    return {r["id"]: tuple(r[n] for n in names) for r in duo.tsql(sql)}


def same(expected: dict, actual: dict, strings: dict | None = None) -> None:
    assert expected.keys() == actual.keys()
    wrong = [(k, expected[k], actual[k]) for k in expected if expected[k] != actual[k]]
    shown = [(strings[k] if strings else k, e, a) for k, e, a in wrong[:6]]
    assert not wrong, f"{len(wrong)} of {len(expected)} differ from SQL Server; first (input, SQL Server, library): {shown}"


def results(df: DataFrame, *columns: Column) -> dict[int, tuple]:
    return {r[0]: tuple(r[1:]) for r in df.select("id", *columns).collect()}


def is_bool_or_none(values) -> bool:
    return all(v is None or isinstance(v, bool) for v in values)


# ---------------------------------------------------------------- 1: the API manifest

def annex_c_ids() -> set[str]:
    return set(re.findall(r"^\| (\d+\.\d+) \|", ANNEX_C.read_text(encoding="utf-8"), re.M))


def public_functions() -> set[str]:
    return {n for n, f in inspect.getmembers(lib.columns, inspect.isfunction)
            if not n.startswith("_") and f.__module__ == lib.columns.__name__}


def test_c1_the_manifest_is_a_json_dict_with_the_library_version_and_its_helpers():
    manifest = lib.api_manifest()
    assert isinstance(manifest, dict) and set(manifest) == {"library_version", "helpers"}
    assert manifest["library_version"] == lib.VERSION
    assert isinstance(manifest["helpers"], list)
    assert json.loads(json.dumps(manifest)) == manifest


def test_c1_each_entry_has_the_documented_fields():
    ids = annex_c_ids()
    assert ids
    for entry in lib.api_manifest()["helpers"]:
        name = entry["name"]
        assert set(entry) == {"name", "family", "version", "signature", "meaning", "differences", "naive_built_in", "twin",
                              "caveat"}, name
        assert entry["family"] == "comparison", name
        assert entry["version"] == VERSIONS[name], name
        assert re.fullmatch(r"\d+\.\d+\.\d+", entry["version"]), name
        assert isinstance(entry["signature"], str) and entry["signature"].strip(), name
        assert isinstance(entry["meaning"], str) and entry["meaning"].strip() and "\n" not in entry["meaning"], name
        assert isinstance(entry["differences"], list), name
        assert entry["differences"], name
        assert (entry["differences"] == ["2.14"]) if name in ("guid_compare", "guid_sort_key") else True, name
        assert all(isinstance(i, str) and i in ids for i in entry["differences"]), (name, entry["differences"])
        assert entry["naive_built_in"] is None or (isinstance(entry["naive_built_in"], str) and entry["naive_built_in"].strip()), name
        assert entry["twin"] == TWINS.get(name), name
        assert entry["caveat"] is None or (isinstance(entry["caveat"], str) and entry["caveat"].strip()), name


def test_criterion_5_each_helper_with_a_twin_names_it_and_took_one_more_minor_version():
    by_name = {e["name"]: e for e in lib.api_manifest()["helpers"]}
    assert {n: e["twin"] for n, e in by_name.items() if e["twin"] is not None} == {
        "compare": "ss.twin.compare", "equal": "ss.twin.compare", "not_equal": "ss.twin.compare",
        "between": "ss.twin.between", "in_list": "ss.twin.in_list", "guid_compare": "ss.twin.guid_compare"}
    assert {n: by_name[n]["version"] for n in ("compare", "equal", "not_equal", "in_list", "between", "guid_compare")} == {
        "compare": "1.2.0", "equal": "1.2.0", "not_equal": "1.2.0", "in_list": "1.2.0", "between": "1.1.0",
        "guid_compare": "1.1.0"}


def test_c1_every_difference_a_helper_lists_is_an_entry_of_both_halves_of_the_catalogue():
    from migrt.sources.sqlserver import differences as source
    from migrt.targets.pyspark import differences as target
    listed = {i for entry in lib.api_manifest()["helpers"] for i in entry["differences"]}
    assert listed
    assert all(i in source.half() and i in target.half() for i in listed), sorted(listed)


def test_c1_the_manifest_lists_exactly_the_public_functions_of_the_columns_module():
    names = [e["name"] for e in lib.api_manifest()["helpers"]]
    assert len(names) == len(set(names))
    assert set(names) == public_functions()
    assert set(HELPERS) <= set(names)


def test_c1_helper_version_returns_the_manifest_version_of_each_helper():
    for entry in lib.api_manifest()["helpers"]:
        assert lib.helper_version(entry["name"]) == entry["version"]
    assert lib.helper_version("compare") == "1.2.0"
    assert lib.helper_version("between") == "1.1.0"
    assert lib.helper_version("key") == "1.1.0"
    assert lib.helper_version("sort_key") == "1.0.0"


def test_c1_the_ordering_helpers_say_in_their_caveat_which_repertoire_is_exact():
    by_name = {e["name"]: e for e in lib.api_manifest()["helpers"]}
    for name in ORDERING_HELPERS:
        caveat = by_name[name]["caveat"]
        assert caveat, name
        assert "1252" in caveat and "ASCII" in caveat, (name, caveat)
        assert "2.7" in by_name[name]["differences"], name


@pytest.mark.slow
def test_c1_a_sessions_columns_is_the_columns_module(duo):
    assert duo.session().columns is lib.columns


# ---------------------------------------------------------------- 2: equality and inequality

@pytest.mark.slow
@pytest.mark.parametrize("collation, unit", cases.EXACT_EQUALITY)
def test_c2_equality_and_inequality_equal_sql_servers_three_valued_answer(duo, collation, unit):
    ss = duo.session()
    pairs = cases.EQUALITY_PAIRS + (cases.EQUALITY_PAIRS_UNICODE if unit == "utf16_units" else [])
    rows = [(i, a, b) for i, (a, b) in enumerate(pairs)]
    df = load(duo, "eq", unit, rows, columns=2)
    expected = oracle(duo, f"SELECT id, {tri(f'c0 COLLATE {collation} = c1')} AS eq, {tri(f'c0 COLLATE {collation} <> c1')} AS ne "
                           "FROM {s}.[eq]", ["eq", "ne"])
    a, b = F.col("c0"), F.col("c1")
    got = results(df, ss.columns.compare("=", a, b, collation=collation, unit=unit),
                  ss.columns.compare("<>", a, b, collation=collation, unit=unit),
                  ss.columns.equal(a, b, collation=collation, unit=unit),
                  ss.columns.not_equal(a, b, collation=collation, unit=unit))
    strings = {i: (x, y) for i, x, y in rows}
    assert is_bool_or_none(v for r in got.values() for v in r)
    same({k: tuple(map(boolean, v)) for k, v in expected.items()}, {k: v[0:2] for k, v in got.items()}, strings)
    same({k: tuple(map(boolean, v)) for k, v in expected.items()}, {k: v[2:4] for k, v in got.items()}, strings)


@pytest.mark.slow
@pytest.mark.parametrize("collation", cases.UNSUPPORTED_COLLATIONS)
def test_c2_a_collation_the_library_cannot_compare_exactly_raises_when_the_helper_is_called(duo, collation):
    ss = duo.session()
    a, b = F.col("a"), F.col("b")
    for op in ("=", "<>"):
        for unit in UNITS:
            with pytest.raises(lib.UnsupportedCollation):
                ss.columns.compare(op, a, b, collation=collation, unit=unit)
    for unit in UNITS:
        with pytest.raises(lib.UnsupportedCollation):
            ss.columns.equal(a, b, collation=collation, unit=unit)
        with pytest.raises(lib.UnsupportedCollation):
            ss.columns.not_equal(a, b, collation=collation, unit=unit)


# ---------------------------------------------------------------- 3: keys, IN, NULLIF

@pytest.mark.slow
@pytest.mark.parametrize("collation, oracle_unit", cases.EXACT_EQUALITY)
def test_c3_two_strings_have_equal_keys_exactly_when_they_are_equal_under_the_collation(duo, collation, oracle_unit):
    ss = duo.session()
    rows = [(i, s) for i, s in enumerate(cases.KEY_STRINGS)]
    df = load(duo, "k", oracle_unit, rows)
    # SQL Server's equality of every pair, and its groups, distinct values and join size.
    pairs = oracle(duo, f"SELECT a.id * 1000 + b.id AS id, {tri(f'a.c0 COLLATE {collation} = b.c0')} AS eq "
                        "FROM {s}.[k] a CROSS JOIN {s}.[k] b", ["eq"])
    groups = sorted(r["n"] for r in duo.tsql(f"SELECT COUNT(*) AS n FROM {{s}}.[k] GROUP BY c0 COLLATE {collation}"))
    [distinct] = duo.tsql(f"SELECT COUNT(*) AS n FROM (SELECT DISTINCT c0 COLLATE {collation} AS k FROM {{s}}.[k]) d")
    [joined] = duo.tsql(f"SELECT COUNT(*) AS n FROM {{s}}.[k] a JOIN {{s}}.[k] b ON a.c0 COLLATE {collation} = b.c0")
    keyed = df.select("id", ss.columns.key(F.col("c0"), collation=collation, unit=oracle_unit).alias("key"))
    key = {r["id"]: r["key"] for r in keyed.collect()}
    for i, s in rows:
        assert (key[i] is None) == (s is None), (s, key[i])
    actual = {a * 1000 + b: (None if key[a] is None or key[b] is None else key[a] == key[b])
              for a, _ in rows for b, _ in rows}
    same({k: boolean(v[0]) for k, v in pairs.items()}, actual,
         {a * 1000 + b: (cases.KEY_STRINGS[a], cases.KEY_STRINGS[b]) for a, _ in rows for b, _ in rows})
    assert sorted(r["n"] for r in keyed.groupBy("key").count().withColumnRenamed("count", "n").collect()) == groups
    assert keyed.select("key").distinct().count() == distinct["n"]
    left = keyed.select(F.col("key").alias("lk"))
    right = df.select(ss.columns.key(F.col("c0"), collation=collation, unit=oracle_unit).alias("rk"))
    assert left.join(right, F.col("lk") == F.col("rk")).count() == joined["n"]


@pytest.mark.slow
@pytest.mark.parametrize("items", [1, 3])
@pytest.mark.parametrize("collation", cases.EQUALITY_COLLATIONS)
def test_c3_in_list_equals_sql_servers_in_with_unknown_for_a_null_item(duo, collation, items):
    ss = duo.session()
    rows = [(i, v, *(it + [None] * 3)[:3]) for i, (v, it) in enumerate(cases.IN_LIST_CASES)]
    df = load(duo, "il", "bytes", rows, columns=4)
    names = ", ".join(f"c{i}" for i in range(1, items + 1))
    expected = oracle(duo, f"SELECT id, {tri(f'c0 COLLATE {collation} IN ({names})')} AS r FROM {{s}}.[il]", ["r"])
    got = results(df, ss.columns.in_list(F.col("c0"), [F.col(f"c{i}") for i in range(1, items + 1)], collation=collation,
                                         unit="bytes"))
    assert is_bool_or_none(v for r in got.values() for v in r)
    same({k: (boolean(v[0]),) for k, v in expected.items()}, got, {r[0]: r[1:] for r in rows})


@pytest.mark.slow
@pytest.mark.parametrize("collation", cases.EQUALITY_COLLATIONS)
def test_c3_null_if_equal_equals_nullif_and_keeps_the_first_values_spelling(duo, collation):
    ss = duo.session()
    rows = [(i, a, b) for i, (a, b) in enumerate(cases.EQUALITY_PAIRS)]
    df = load(duo, "ne", "bytes", rows, columns=2)
    expected = oracle(duo, f"SELECT id, NULLIF(c0 COLLATE {collation}, c1) AS r FROM {{s}}.[ne]", ["r"])
    got = results(df, ss.columns.null_if_equal(F.col("c0"), F.col("c1"), collation=collation, unit="bytes"))
    same(expected, got, {i: (a, b) for i, a, b in rows})
    assert any(v[0] is None for v in expected.values()) and any(v[0] is not None for v in expected.values())


@pytest.mark.slow
@pytest.mark.parametrize("collation", cases.UNSUPPORTED_COLLATIONS)
def test_c3_key_in_list_and_null_if_equal_raise_for_a_collation_that_cannot_be_matched_exactly(duo, collation):
    ss = duo.session()
    a, b = F.col("a"), F.col("b")
    for unit in UNITS:
        with pytest.raises(lib.UnsupportedCollation):
            ss.columns.key(a, collation=collation, unit=unit)
        with pytest.raises(lib.UnsupportedCollation):
            ss.columns.in_list(a, [b], collation=collation, unit=unit)
        with pytest.raises(lib.UnsupportedCollation):
            ss.columns.null_if_equal(a, b, collation=collation, unit=unit)


@pytest.mark.slow
@pytest.mark.parametrize("collation", cases.NO_FOLD_TABLE_COLLATIONS)
def test_c3_a_case_insensitive_collation_without_a_fold_table_is_never_compared_by_lower(spark, collation):
    a, b = F.col("a"), F.col("b")
    calls = {
        "key": lambda: lib.columns.key(a, collation=collation, unit="bytes"),
        "equal": lambda: lib.columns.equal(a, b, collation=collation, unit="utf16_units"),
        "not_equal": lambda: lib.columns.not_equal(a, b, collation=collation, unit="bytes"),
        "compare =": lambda: lib.columns.compare("=", a, b, collation=collation, unit="bytes"),
        "compare <>": lambda: lib.columns.compare("<>", a, b, collation=collation, unit="utf16_units"),
        "in_list": lambda: lib.columns.in_list(a, [b], collation=collation, unit="utf16_units"),
        "null_if_equal": lambda: lib.columns.null_if_equal(a, b, collation=collation, unit="bytes"),
    }
    for name, call in calls.items():
        with pytest.raises(lib.UnsupportedCollation, match=collation):
            call()


@pytest.mark.slow
@pytest.mark.parametrize("collation", ["Latin1_General_100_BIN2", "Latin1_General_BIN", "SQL_Latin1_General_CP850_BIN"])
def test_c3_a_binary_collation_needs_no_fold_table(spark, collation):
    for unit in UNITS:
        assert lib.columns.key(F.col("a"), collation=collation, unit=unit) is not None


@pytest.mark.slow
def test_c3_the_write_wrapper_refuses_to_compare_a_column_of_such_a_collation(duo):
    from support_harness import C
    duo.table("NF", [C("Id", "int"), C("Name", "varchar(10)", collation="Latin1_General_100_CI_AS")],
              uniques=(lib.Unique("UQ_NF", ("Name",)),))
    ss = duo.session()
    with pytest.raises(lib.UnsupportedCollation, match=r"(?i)Name.*Latin1_General_100_CI_AS"):
        ss.insert_values(duo.target("NF"), [{"Id": 1, "Name": "a"}])
    assert duo.spark.table(duo.target("NF")).count() == 0


# ---------------------------------------------------------------- 4: ordering

def ordering_rows(duo, unit: str) -> list[tuple]:
    return [(i, s) for i, s in enumerate(cases.ordering_sample(list(charmap(duo).values()), unit))]


@pytest.mark.slow
@pytest.mark.parametrize("unit", UNITS)
def test_c4_sort_key_orders_strings_as_sql_servers_order_by(duo, unit):
    ss = duo.session()
    rows = ordering_rows(duo, unit) + [(10 ** 6, None), (10 ** 6 + 1, None)]
    df = load(duo, "o", unit, rows)
    rank = {r["id"]: r["r"] or 0 for r in duo.tsql(f"SELECT id, DENSE_RANK() OVER (ORDER BY c0 COLLATE {cases.ORDER_COLLATION}) "
                                                   "AS r FROM {s}.[o]")}
    ordered = [r["id"] for r in df.orderBy(ss.columns.sort_key(F.col("c0"), collation=cases.ORDER_COLLATION, unit=unit)).collect()]
    assert sorted(ordered) == sorted(rank)
    ranks = [rank[i] for i in ordered]
    text = dict(rows)
    bad = [(text[a], text[b]) for a, b in zip(ordered, ordered[1:]) if rank[a] > rank[b]]
    assert not bad, f"{len(bad)} neighbours out of SQL Server's order, first (earlier, later): {bad[:6]}"
    assert ranks == sorted(ranks)


@pytest.mark.slow
@pytest.mark.parametrize("unit", UNITS)
def test_c4_ordering_comparisons_equal_sql_servers_for_every_pair(duo, unit):
    ss = duo.session()
    chars = list(charmap(duo).values())
    pool = cases.ordering_pool(chars, unit, 140, seed=3)
    if unit == "bytes":
        pool = list(dict.fromkeys(pool + chars[::9]))
    rows = [(i, s) for i, s in enumerate(pool)]
    df = load(duo, "p", unit, rows)
    ops = {"lt": "<", "le": "<=", "gt": ">", "ge": ">="}
    selects = ", ".join(f"{tri(f'a.c0 COLLATE {cases.ORDER_COLLATION} {sym} b.c0')} AS {n}" for n, sym in ops.items())
    expected = oracle(duo, f"SELECT a.id * 100000 + b.id AS id, {selects} FROM {{s}}.[p] a CROSS JOIN {{s}}.[p] b", list(ops))
    left = df.select(F.col("id").alias("ai"), F.col("c0").alias("a"))
    right = duo.spark.createDataFrame(rows, "id int, c0 string").select(F.col("id").alias("bi"), F.col("c0").alias("b"))
    pairs = left.crossJoin(right).select(
        (F.col("ai") * 100000 + F.col("bi")).alias("id"),
        *[ss.columns.compare(sym, F.col("a"), F.col("b"), collation=cases.ORDER_COLLATION, unit=unit).alias(n)
          for n, sym in ops.items()])
    got = {r["id"]: tuple(r[n] for n in ops) for r in pairs.collect()}
    assert is_bool_or_none(v for r in got.values() for v in r)
    text = dict(rows)
    same({k: tuple(map(boolean, v)) for k, v in expected.items()}, got,
         {k: (text[k // 100000], text[k % 100000]) for k in expected})


@pytest.mark.slow
@pytest.mark.parametrize("unit", UNITS)
def test_c4_between_equals_sql_servers_three_valued_between(duo, unit):
    ss = duo.session()
    chars = list(charmap(duo).values())
    pool = cases.ordering_pool(chars, unit, 90, seed=8)
    rng = random.Random(21)
    rows = [(i, rng.choice(pool), rng.choice(pool), rng.choice(pool)) for i in range(2500)]
    df = load(duo, "b", unit, rows, columns=3)
    expected = oracle(duo, f"SELECT id, {tri(f'c0 COLLATE {cases.ORDER_COLLATION} BETWEEN c1 AND c2')} AS r FROM {{s}}.[b]", ["r"])
    got = results(df, ss.columns.between(F.col("c0"), F.col("c1"), F.col("c2"), collation=cases.ORDER_COLLATION, unit=unit))
    assert is_bool_or_none(v for r in got.values() for v in r)
    assert {boolean(v[0]) for v in expected.values()} == {True, False, None}
    same({k: (boolean(v[0]),) for k, v in expected.items()}, got, {r[0]: r[1:] for r in rows})


@pytest.mark.slow
@pytest.mark.parametrize("unit", UNITS)
def test_c4_minimum_and_maximum_return_what_sql_servers_min_and_max_return(duo, unit):
    ss = duo.session()
    chars = list(charmap(duo).values())
    pool = cases.ordering_pool(chars, unit, 160, seed=17)
    rng = random.Random(4)
    rows, i = [], 0
    for g in range(80):
        for _ in range(rng.randint(1, 9)):
            rows.append((i, g, rng.choice(pool)))
            i += 1
    rows += [(i + k, 80, None) for k in range(3)]                       # a group of NULLs only
    df = load(duo, "g", unit, rows, grouped=True)
    collation = cases.ORDER_COLLATION
    rank_of: dict[str | None, int] = {}
    for r in duo.tsql(f"SELECT c0, DENSE_RANK() OVER (ORDER BY c0 COLLATE {collation}) AS r FROM {{s}}.[g]"):
        rank_of[r["c0"]] = r["r"]
    expected = {r["g"]: (r["mn"], r["mx"]) for r in duo.tsql(f"SELECT g, MIN(c0 COLLATE {collation}) AS mn, "
                                                              f"MAX(c0 COLLATE {collation}) AS mx FROM {{s}}.[g] GROUP BY g")}
    column = F.col("c0")
    grouped = df.groupBy("g").agg(ss.columns.minimum(column, collation=collation, unit=unit).alias("mn"),
                                  ss.columns.maximum(column, collation=collation, unit=unit).alias("mx")).collect()
    assert {r["g"] for r in grouped} == set(expected)
    for r in grouped:
        for got, want, what in ((r["mn"], expected[r["g"]][0], "MIN"), (r["mx"], expected[r["g"]][1], "MAX")):
            assert (got is None) == (want is None), (what, r["g"], got, want)
            if want is not None:
                assert rank_of[got] == rank_of[want], (what, r["g"], got, want)
    [whole] = df.agg(ss.columns.minimum(column, collation=collation, unit=unit).alias("mn"),
                     ss.columns.maximum(column, collation=collation, unit=unit).alias("mx")).collect()
    [sql_whole] = duo.tsql(f"SELECT MIN(c0 COLLATE {collation}) AS mn, MAX(c0 COLLATE {collation}) AS mx FROM {{s}}.[g]")
    assert rank_of[whole["mn"]] == rank_of[sql_whole["mn"]] and rank_of[whole["mx"]] == rank_of[sql_whole["mx"]]


@pytest.mark.slow
@pytest.mark.parametrize("unit", UNITS)
def test_c4_a_character_outside_the_table_fails_the_query_naming_the_collation_and_the_character(duo, unit):
    ss = duo.session()
    collation = cases.ORDER_COLLATION
    df = duo.spark.createDataFrame([(1, "ab", "a漢"), (2, "ab", "ab")], "id int, c0 string, c1 string")
    a, b = F.col("c0"), F.col("c1")
    built = {
        "compare": ss.columns.compare("<", a, b, collation=collation, unit=unit),
        "between": ss.columns.between(b, a, a, collation=collation, unit=unit),
        "sort_key": ss.columns.sort_key(b, collation=collation, unit=unit),
    }
    for name, column in built.items():
        with pytest.raises(Exception) as raised:
            df.select(column).collect()
        message = str(raised.value)
        assert collation in message and ("漢" in message or "6F22" in message.upper()), (name, message[:400])
    for name, aggregate in (("minimum", ss.columns.minimum(b, collation=collation, unit=unit)),
                            ("maximum", ss.columns.maximum(b, collation=collation, unit=unit))):
        with pytest.raises(Exception) as raised:
            df.agg(aggregate).collect()
        message = str(raised.value)
        assert collation in message and ("漢" in message or "6F22" in message.upper()), (name, message[:400])
    # NULL is not a character, and a string inside the repertoire is untouched.
    ok = duo.spark.createDataFrame([(1, "ab"), (2, None)], "id int, c0 string")
    assert [r["id"] for r in ok.orderBy(ss.columns.sort_key(F.col("c0"), collation=collation, unit=unit)).collect()] == [2, 1]


@pytest.mark.slow
@pytest.mark.parametrize("collation", cases.UNORDERED_COLLATIONS)
def test_c4_ordering_under_another_collation_raises_when_the_helper_is_called(duo, collation):
    ss = duo.session()
    a, b, c = F.col("a"), F.col("b"), F.col("c")
    for unit in UNITS:
        for op in ("<", "<=", ">", ">="):
            with pytest.raises(lib.UnsupportedCollation):
                ss.columns.compare(op, a, b, collation=collation, unit=unit)
        with pytest.raises(lib.UnsupportedCollation):
            ss.columns.between(a, b, c, collation=collation, unit=unit)
        with pytest.raises(lib.UnsupportedCollation):
            ss.columns.sort_key(a, collation=collation, unit=unit)
        with pytest.raises(lib.UnsupportedCollation):
            ss.columns.minimum(a, collation=collation, unit=unit)
        with pytest.raises(lib.UnsupportedCollation):
            ss.columns.maximum(a, collation=collation, unit=unit)


def test_c4_the_weights_are_data_in_the_package_and_listed_in_package_data():
    data = importlib.resources.files("migrt_spark").joinpath("collation_weights.json")
    assert data.is_file()
    assert json.loads(data.read_text(encoding="utf-8"))
    listed = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["setuptools"]["package-data"]["migrt_spark"]
    assert "collation_weights.json" in listed


# ---------------------------------------------------------------- 5: uniqueidentifier

def load_guids(duo, guids: list[str | None]) -> tuple[DataFrame, list[tuple]]:
    rows = [(i, g) for i, g in enumerate(guids)]
    duo.tsql("CREATE TABLE {s}.[u] (id int NOT NULL PRIMARY KEY, c0 uniqueidentifier NULL)")
    for start in range(0, len(rows), 200):
        values = ", ".join(f"({i}, " + ("NULL" if g is None else f"CAST('{g}' AS uniqueidentifier)") + ")"
                           for i, g in rows[start:start + 200])
        duo.tsql(f"INSERT INTO {{s}}.[u] VALUES {values}")
    return duo.spark.createDataFrame(rows, "id int, c0 string"), rows


@pytest.mark.slow
def test_c5_guid_compare_equals_sql_servers_operators_for_every_pair(duo):
    ss = duo.session()
    df, rows = load_guids(duo, cases.guid_sample())
    ops = {"eq": "=", "ne": "<>", "lt": "<", "le": "<=", "gt": ">", "ge": ">="}
    selects = ", ".join(f"{tri(f'a.c0 {sym} b.c0')} AS {n}" for n, sym in ops.items())
    expected = oracle(duo, f"SELECT a.id * 1000 + b.id AS id, {selects} FROM {{s}}.[u] a CROSS JOIN {{s}}.[u] b", list(ops))
    left = df.select(F.col("id").alias("ai"), F.col("c0").alias("a"))
    right = duo.spark.createDataFrame(rows, "id int, c0 string").select(F.col("id").alias("bi"), F.col("c0").alias("b"))
    pairs = left.crossJoin(right).select(
        (F.col("ai") * 1000 + F.col("bi")).alias("id"),
        *[ss.columns.guid_compare(sym, F.col("a"), F.col("b")).alias(n) for n, sym in ops.items()])
    got = {r["id"]: tuple(r[n] for n in ops) for r in pairs.collect()}
    assert is_bool_or_none(v for r in got.values() for v in r)
    text = dict(rows)
    same({k: tuple(map(boolean, v)) for k, v in expected.items()}, got, {k: (text[k // 1000], text[k % 1000]) for k in expected})


@pytest.mark.slow
def test_c5_guid_sort_key_orders_as_sql_servers_order_by(duo):
    ss = duo.session()
    df, rows = load_guids(duo, cases.guid_sample(seed=9))
    rank = {r["id"]: r["r"] or 0 for r in duo.tsql("SELECT id, DENSE_RANK() OVER (ORDER BY c0) AS r FROM {s}.[u]")}
    ordered = [r["id"] for r in df.orderBy(ss.columns.guid_sort_key(F.col("c0"))).collect()]
    assert sorted(ordered) == sorted(rank)
    text = dict(rows)
    bad = [(text[a], text[b]) for a, b in zip(ordered, ordered[1:]) if rank[a] > rank[b]]
    assert not bad, f"{len(bad)} neighbours out of SQL Server's order, first (earlier, later): {bad[:4]}"
    # Equal values in either case have the same key.
    keys = {r["id"]: r["k"] for r in df.select("id", ss.columns.guid_sort_key(F.col("c0")).alias("k")).collect()}
    by_rank: dict[int, set] = {}
    for i, k in keys.items():
        by_rank.setdefault(rank[i], set()).add(k)
    assert all(len(v) == 1 for v in by_rank.values())
    assert max(len(list(g)) for _, g in itertools.groupby(sorted(rank.values()))) >= 2


# ---------------------------------------------------------------- criterion 1 of the generator wiring: `unit` and exactness

def test_criterion_1_the_equality_helpers_take_a_required_keyword_unit():
    for name in UNIT_HELPERS:
        parameter = inspect.signature(getattr(lib.columns, name)).parameters.get("unit")
        assert parameter is not None, name
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY and parameter.default is inspect.Parameter.empty, name
    with pytest.raises(TypeError):
        lib.columns.key("a", collation="Latin1_General_BIN2")              # type: ignore[call-arg]
    with pytest.raises(TypeError):
        lib.columns.equal("a", "b", collation="Latin1_General_BIN2")      # type: ignore[call-arg]
    with pytest.raises(TypeError):
        lib.columns.in_list("a", ["b"], collation="Latin1_General_BIN2")  # type: ignore[call-arg]
    # The ordering helpers keep their signatures.
    for name in ("compare", "between", "sort_key", "minimum", "maximum"):
        parameters = inspect.signature(getattr(lib.columns, name)).parameters
        assert {"collation", "unit"} <= set(parameters), name


def repertoire(duo) -> list[str]:
    """Every character of code page 1252 alone, then the strings where one letter may equal two, and the empty string."""
    return list(dict.fromkeys(list(charmap(duo).values()) + cases.LIGATURES + [""]))


@pytest.mark.slow
@pytest.mark.parametrize("collation, unit", cases.EXACT_EQUALITY)
def test_criterion_1_keys_split_every_1252_character_and_the_two_letter_equivalents_as_sql_server_does(duo, collation, unit):
    ss = duo.session()
    strings = repertoire(duo)
    rows = [(i, s) for i, s in enumerate(strings)]
    df = load(duo, "r", unit, rows)
    # Each string's representative: the lowest id of the strings SQL Server finds equal to it.
    expected = oracle(duo, f"SELECT a.id, (SELECT MIN(b.id) FROM {{s}}.[r] b WHERE b.c0 COLLATE {collation} = a.c0) AS rep "
                           "FROM {s}.[r] a", ["rep"])
    keys = {r["id"]: r["k"] for r in df.select("id", ss.columns.key(F.col("c0"), collation=collation, unit=unit).alias("k")).collect()}
    first: dict = {}
    for i in sorted(keys):
        first.setdefault(keys[i], i)
    same(expected, {i: (first[k],) for i, k in keys.items()}, dict(rows))


@pytest.mark.slow
@pytest.mark.parametrize("collation, unit", cases.EXACT_EQUALITY)
def test_criterion_1_equal_not_equal_compare_in_list_and_null_if_equal_answer_as_sql_server_does(duo, collation, unit):
    ss = duo.session()
    chars = list(charmap(duo).values())
    words = cases.LIGATURES
    pairs = [(a, b) for a in words for b in words]
    held = set(chars)
    pairs += [(c, v) for c in chars for v in dict.fromkeys([c.upper(), c.lower(), c + " ", "ss", "ae", "th"])
              if v != c and set(v) <= held]
    pairs += [(None, "ss"), ("ß", None), (None, None)]
    rows = [(i, a, b, words[(i * 7) % len(words)]) for i, (a, b) in enumerate(pairs)]
    df = load(duo, "q", unit, rows, columns=3)
    on = f"c0 COLLATE {collation}"
    expected = oracle(duo, f"SELECT id, {tri(f'{on} = c1')} AS eq, {tri(f'{on} <> c1')} AS ne, {tri(f'{on} IN (c1, c2)')} AS il, "
                           f"NULLIF({on}, c1) AS ni FROM {{s}}.[q]", ["eq", "ne", "il", "ni"])
    a, b, c = F.col("c0"), F.col("c1"), F.col("c2")
    got = results(df, ss.columns.equal(a, b, collation=collation, unit=unit),
                  ss.columns.not_equal(a, b, collation=collation, unit=unit),
                  ss.columns.in_list(a, [b, c], collation=collation, unit=unit),
                  ss.columns.null_if_equal(a, b, collation=collation, unit=unit),
                  ss.columns.compare("=", a, b, collation=collation, unit=unit),
                  ss.columns.compare("<>", a, b, collation=collation, unit=unit))
    strings = {r[0]: r[1:] for r in rows}
    want = {k: (boolean(v[0]), boolean(v[1]), boolean(v[2]), v[3]) for k, v in expected.items()}
    same(want, {k: v[:4] for k, v in got.items()}, strings)
    same({k: v[:2] for k, v in want.items()}, {k: v[4:6] for k, v in got.items()}, strings)


@pytest.mark.slow
@pytest.mark.parametrize("collation, unit", cases.NOT_EXACT_EQUALITY)
def test_criterion_1_a_case_that_is_not_exact_raises_when_any_comparison_helper_is_called(spark, collation, unit):
    a, b, c = F.col("a"), F.col("b"), F.col("c")
    calls = {
        "key": lambda: lib.columns.key(a, collation=collation, unit=unit),
        "equal": lambda: lib.columns.equal(a, b, collation=collation, unit=unit),
        "not_equal": lambda: lib.columns.not_equal(a, b, collation=collation, unit=unit),
        "in_list": lambda: lib.columns.in_list(a, [b], collation=collation, unit=unit),
        "null_if_equal": lambda: lib.columns.null_if_equal(a, b, collation=collation, unit=unit),
        "compare =": lambda: lib.columns.compare("=", a, b, collation=collation, unit=unit),
        "compare <>": lambda: lib.columns.compare("<>", a, b, collation=collation, unit=unit),
        "compare <": lambda: lib.columns.compare("<", a, b, collation=collation, unit=unit),
        "between": lambda: lib.columns.between(a, b, c, collation=collation, unit=unit),
        "sort_key": lambda: lib.columns.sort_key(a, collation=collation, unit=unit),
        "minimum": lambda: lib.columns.minimum(a, collation=collation, unit=unit),
        "maximum": lambda: lib.columns.maximum(a, collation=collation, unit=unit),
    }
    for name, call in calls.items():
        with pytest.raises(lib.UnsupportedCollation):
            call()
            pytest.fail(f"{name} built a column under {collation}, {unit}")


@pytest.mark.slow
@pytest.mark.parametrize("collation, unit", cases.EXACT_EQUALITY)
def test_criterion_1_an_exact_case_builds_every_equality_helper_and_orders_only_under_sql_latin1_cp1_ci_as(spark, collation, unit):
    a, b = F.col("a"), F.col("b")
    for column in (lib.columns.key(a, collation=collation, unit=unit), lib.columns.equal(a, b, collation=collation, unit=unit),
                   lib.columns.not_equal(a, b, collation=collation, unit=unit),
                   lib.columns.in_list(a, [b], collation=collation, unit=unit),
                   lib.columns.null_if_equal(a, b, collation=collation, unit=unit)):
        assert isinstance(column, Column)
    if collation == cases.ORDER_COLLATION:
        assert isinstance(lib.columns.sort_key(a, collation=collation, unit=unit), Column)
    else:
        with pytest.raises(lib.UnsupportedCollation):
            lib.columns.sort_key(a, collation=collation, unit=unit)
