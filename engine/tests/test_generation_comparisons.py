"""Generated column code compares, orders and groups strings and `uniqueidentifier` values through the support library's
comparison helpers (`ss.columns`), and never generates a case the library cannot do exactly (spec section 6, "Collation").

Exact cases: equality under any binary collation, `Latin1_General_CI_AS` and `SQL_Latin1_General_CP1_CI_AS` for both units,
and `SQL_Latin1_General_CP1_CS_AS` for varchar; ordering under `SQL_Latin1_General_CP1_CI_AS` only. Every other case is a
manual item that waits for the library to cover it.

SQL Server is the oracle: each generated view or procedure runs on the sandbox's local Spark over the rows a test made, the
same query runs on SQL Server over the same rows, and the two results are compared. Expected values never come from here."""
from __future__ import annotations

import datetime as dt
import re

import pytest

from generation_helpers import generate_text
from support_columns_cases import guid_text
from test_procedural_generation import Tables

TICKET = re.compile(r"#\d+")
READ = re.compile(r'spark\.read\.table\("([^"]+)"\)')

# ---------------------------------------------------------------- the tables, on both sides

CUSTOMER_SQL = ("CREATE TABLE {s}.Customer (CustomerId int NOT NULL PRIMARY KEY, CustomerCode varchar(10) NOT NULL, "
                "Name nvarchar(100) NOT NULL, Email varchar(100) NULL, Region char(5) NOT NULL)")
CUSTOMER_SPARK = ("CustomerId int, CustomerCode string, Name string, Email string, Region string, CreditLimit decimal(19, 4), "
                  "IsActive boolean, CreatedAt timestamp_ntz, DeletedAt timestamp_ntz")
# (CustomerId, CustomerCode, Name, Email, Region): spellings equal under some rules and not others.
CUSTOMERS = [
    (1, "straße", "Straße", "a@x", "emea"), (2, "STRASSE", "STRASSE", None, "EMEA"), (3, "strasse ", "strasse ", "A@X", "apac"),
    (4, "Æsir", "Æsir", "æ@x", "amer"), (5, "AESIR", "aesir", "ae@x", "emea"), (6, "Œuvre", "Œuvre", None, "apac"),
    (7, "oeuvre", "OEUVRE", "oe@x", "amer"), (8, "Þór", "Þór", "þ@x", "emea"), (9, "THÓR", "thór", "th@x", "emea"),
    (10, "café", "café", "c@x", "apac"), (11, "CAFÉ", "CAFÉ", None, "amer"), (12, "cafe", "cafe", "c@x ", "emea"),
    (13, "Šárka", "Šárka", "s@x", "apac"), (14, "šárka", "ŠÁRKA", "S@X", "amer"), (15, "abc", "abc", "", "emea"),
    (16, "ABC  ", "ABC  ", "  ", "emea"), (17, "abd", "abd", "x", "apac"), (18, "", "", None, "amer"),
    (19, "thor", "thor", "Th@x", "emea"), (20, "ss", "ss", "ss", "apac"),
]
# Ordering rows: the nvarchar names keep to ASCII letters, digits and space (what nvarchar ordering covers), the varchar
# codes to code page 1252.
ORDERED = [
    (1, "é", "b", "a", "emea"), (2, "E", "B ", None, "emea"), (3, "e", "a", "b", "apac"), (4, "f", "A1", "B", "amer"),
    (5, "æ", "a 1", "ab", "emea"), (6, "ae", "Zeta", "a", "apac"), (7, "AF", "zeta", "Z", "amer"), (8, "ß", "abc", "_", "emea"),
    (9, "ss", "ABD", "-", "apac"), (10, "st", "ab", "a-", "amer"), (11, "Š", "a b", "1", "emea"), (12, "S", "10", "9", "apac"),
    (13, "_a", "9", "é", "amer"), (14, "-a", "", None, "emea"), (15, "a-", " x", "E", "apac"), (16, "Ø", "ABC  ", "e", "amer"),
    (17, "o", "Ab", "f", "emea"), (18, "z", "abd ", "F", "apac"),
]
ADDRESS_TYPE_SQL = ("CREATE TABLE {s}.AddressType (AddressTypeID int NOT NULL PRIMARY KEY, Name nvarchar(50) NOT NULL, "
                    "rowguid uniqueidentifier NOT NULL, ModifiedDate datetime NOT NULL)")
ADDRESS_TYPE_SPARK = "AddressTypeID int, Name string, rowguid string, ModifiedDate timestamp_ntz"


def _guid(position: int, value: int = 0xFF) -> str:
    raw = [0] * 16
    raw[position] = value
    return guid_text(raw)


# Guids whose text order is not SQL Server's order, one value twice in different case, and one byte that differs at
# each end of the value.
GUIDS = [_guid(15), _guid(0), _guid(10), _guid(7), _guid(8), _guid(5), _guid(0).lower(), _guid(9).lower(), _guid(3, 0x01)]


def customers(duo, rows=CUSTOMERS):
    duo.tsql(CUSTOMER_SQL)
    duo.tsql("INSERT {s}.Customer VALUES " + ", ".join(
        f"({i}, '{code}', N'{name}', {'NULL' if email is None else repr(email)}, '{region}')"
        for i, code, name, email, region in rows))
    when = dt.datetime(2026, 1, 1)
    return {"Customer": duo.spark.createDataFrame([(i, c, n, e, r.ljust(5), None, True, when, None) for i, c, n, e, r in rows],
                                                  CUSTOMER_SPARK)}


def address_types(duo):
    when = dt.datetime(2026, 1, 1)
    rows = [(i + 1, f"t{i}", g, when) for i, g in enumerate(GUIDS)]
    duo.tsql(ADDRESS_TYPE_SQL)
    duo.tsql("INSERT {s}.AddressType VALUES " + ", ".join(f"({i}, N'{n}', '{g}', '2026-01-01')" for i, n, g, _ in rows))
    return {"AddressType": duo.spark.createDataFrame(rows, ADDRESS_TYPE_SPARK)}


# ---------------------------------------------------------------- running both sides

def generated(corpus_snapshot, select: str, *, database="RetailSample", schema="sales", kind="view"):
    """The view (or a procedure holding the one statement) generated from `select`, and the function it defines."""
    if kind == "view":
        sql = f"CREATE VIEW {schema}.vTest AS {select}"
        name = "vTest"
    else:
        sql = f"CREATE PROCEDURE {schema}.uspTest AS BEGIN\n{select};\nEND"
        name = "uspTest"
    file = generate_text(corpus_snapshot, sql, kind=kind, name=name, schema=schema, database=database)
    assert file.layer1.passed, file.layer1.failures
    namespace: dict = {}
    exec(compile(file.text, f"{name}.py", "exec"), namespace)
    return file, namespace[name]


def on_spark(duo, file, function, frames: dict) -> list[tuple]:
    ss = duo.session()
    ss.spark = Tables(ss.spark, {n: frames[n.split(".")[-1].strip("`")] for n in READ.findall(file.text)})
    result = function(ss)
    frame = result if hasattr(result, "collect") else result.result_sets[0]
    return [tuple(r) for r in frame.collect()]


def on_sql_server(duo, select: str) -> list[tuple]:
    sql = select.replace("ref.", "{s}.").replace("Person.", "{s}.")
    return [tuple(r.values()) for r in duo.tsql(sql)]


def bag(rows: list[tuple], normal=lambda v: v) -> list[tuple]:
    return sorted((tuple(normal(v) for v in r) for r in rows), key=repr)


def guid_value(v):
    return None if v is None else str(v).lower()


def check_all(failures: list) -> None:
    assert not failures, "\n".join(str(f) for f in failures)


def no_manual_and_calls_the_helpers(file, helper: str = "ss.columns.") -> str | None:
    if file.file.manual_items:
        return f"manual items: {[m.reason for m in file.file.manual_items]}"
    if helper not in file.text:
        return f"{helper} is not called:\n{file.text}"
    return None


def representative(duo, column: str, table: str = "Customer", key: str = "CustomerId") -> dict:
    """Each spelling of the column -> the lowest key of the rows SQL Server finds equal to it."""
    rows = duo.tsql(f"SELECT a.{column} AS v, (SELECT MIN(b.{key}) FROM {{s}}.{table} b WHERE b.{column} = a.{column}) AS rep "
                    f"FROM {{s}}.{table} a")
    return {r["v"]: r["rep"] for r in rows}


# ---------------------------------------------------------------- 2: equality in an exact case

EQUALITY = {
    "=": "SELECT c.CustomerId FROM ref.Customer AS c WHERE c.Name = N'strasse'",
    "= varchar": "SELECT c.CustomerId FROM ref.Customer AS c WHERE c.CustomerCode = 'Cafe'",
    "<>": "SELECT c.CustomerId FROM ref.Customer AS c WHERE c.CustomerCode <> 'Strasse'",
    "<> nvarchar": "SELECT c.CustomerId FROM ref.Customer AS c WHERE c.Name <> N'THOR'",
    "IN": "SELECT c.CustomerId FROM ref.Customer AS c WHERE c.Name IN (N'AESIR', N'thor', N'oeuvre ')",
    "NOT IN": "SELECT c.CustomerId FROM ref.Customer AS c WHERE c.Email NOT IN ('A@x', 'C@X')",
    "NULLIF": "SELECT c.CustomerId, NULLIF(c.Name, N'STRASSE') AS N, NULLIF(c.Email, 'a@X') AS E FROM ref.Customer AS c",
    "simple CASE": "SELECT c.CustomerId, CASE c.CustomerCode WHEN 'ABC' THEN 1 WHEN 'CAFE' THEN 2 WHEN 'æsir' THEN 3 "
                   "ELSE 0 END AS K FROM ref.Customer AS c",
    "join nvarchar": "SELECT a.CustomerId AS A, b.CustomerId AS B FROM ref.Customer AS a JOIN ref.Customer AS b ON a.Name = b.Name",
    "join varchar": "SELECT a.CustomerId AS A, b.CustomerId AS B FROM ref.Customer AS a JOIN ref.Customer AS b "
                    "ON a.CustomerCode = b.CustomerCode",
    "COUNT(DISTINCT)": "SELECT COUNT(DISTINCT c.Name) AS N, COUNT(DISTINCT c.CustomerCode) AS M, COUNT(DISTINCT c.Email) AS E "
                       "FROM ref.Customer AS c",
}
# A join under each exact case named in the query: (collation, column).
EXPLICIT = [("Latin1_General_CI_AS", "Name"), ("Latin1_General_CI_AS", "CustomerCode"),
            ("SQL_Latin1_General_CP1_CS_AS", "CustomerCode"), ("Latin1_General_BIN2", "Name"),
            ("Latin1_General_100_BIN2", "CustomerCode"), ("Latin1_General_BIN", "Name"), ("SQL_Latin1_General_CP1_CI_AS", "Name"),
            ("Latin1_General_CS_AS", "Name"), ("Latin1_General_CS_AS", "CustomerCode"), ("SQL_Latin1_General_CP1_CS_AS", "Name")]
for _collation, _column in EXPLICIT:
    EQUALITY[f"join {_column} COLLATE {_collation}"] = (
        f"SELECT a.CustomerId AS A, b.CustomerId AS B FROM ref.Customer AS a JOIN ref.Customer AS b "
        f"ON a.{_column} COLLATE {_collation} = b.{_column}")


@pytest.mark.slow
def test_criterion_2_equality_over_strings_in_an_exact_case_calls_the_helpers_and_returns_sql_servers_rows(corpus_snapshot, duo):
    frames = customers(duo)
    failures = []
    for name, select in EQUALITY.items():
        file, function = generated(corpus_snapshot, select)
        problem = no_manual_and_calls_the_helpers(file)
        if problem:
            failures.append((name, problem))
            continue
        expected, actual = bag(on_sql_server(duo, select)), bag(on_spark(duo, file, function, frames))
        if expected != actual:
            failures.append((name, "SQL Server", expected, "generated", actual))
    check_all(failures)


@pytest.mark.slow
def test_criterion_2_group_by_a_string_returns_sql_servers_groups_each_under_one_of_its_spellings(corpus_snapshot, duo):
    frames = customers(duo)
    failures = []
    for column in ("Name", "CustomerCode", "Email"):
        select = f"SELECT c.{column} AS V, COUNT(*) AS N FROM ref.Customer AS c GROUP BY c.{column}"
        file, function = generated(corpus_snapshot, select)
        problem = no_manual_and_calls_the_helpers(file)
        if problem:
            failures.append((column, problem))
            continue
        rep = representative(duo, column)
        expected = sorted((((rep[v] if v is not None else None), n) for v, n in on_sql_server(duo, select)), key=repr)
        actual = on_spark(duo, file, function, frames)
        unknown = [v for v, _ in actual if v is not None and v not in rep]
        if unknown:
            failures.append((column, "not an original spelling", unknown))
            continue
        got = sorted((((rep[v] if v is not None else None), n) for v, n in actual), key=repr)
        if got != expected:
            failures.append((column, "SQL Server", expected, "generated", got))
    check_all(failures)


# ---------------------------------------------------------------- 3: ordering in an exact case

ORDERING = {
    "<": "SELECT c.CustomerId FROM ref.Customer AS c WHERE c.Name < N'B'",
    ">=": "SELECT c.CustomerId FROM ref.Customer AS c WHERE c.CustomerCode >= 'ae'",
    "<= join": "SELECT a.CustomerId AS A, b.CustomerId AS B FROM ref.Customer AS a JOIN ref.Customer AS b ON a.Name <= b.Name",
    "> join": "SELECT a.CustomerId AS A, b.CustomerId AS B FROM ref.Customer AS a JOIN ref.Customer AS b "
              "ON a.CustomerCode > b.CustomerCode",
    "BETWEEN": "SELECT c.CustomerId FROM ref.Customer AS c WHERE c.CustomerCode BETWEEN 'E' AND 'ss' "
               "OR c.Name BETWEEN N'a' AND N'ab'",
    "BETWEEN nullable": "SELECT c.CustomerId FROM ref.Customer AS c WHERE c.Email BETWEEN 'a' AND 'b'",
}


@pytest.mark.slow
def test_criterion_3_ordering_comparisons_in_an_exact_case_call_the_helpers_and_return_sql_servers_rows(corpus_snapshot, duo):
    frames = customers(duo, ORDERED)
    failures = []
    for name, select in ORDERING.items():
        file, function = generated(corpus_snapshot, select)
        problem = no_manual_and_calls_the_helpers(file)
        if problem:
            failures.append((name, problem))
            continue
        expected, actual = bag(on_sql_server(duo, select)), bag(on_spark(duo, file, function, frames))
        if expected != actual:
            failures.append((name, "SQL Server", expected, "generated", actual))
    check_all(failures)


@pytest.mark.slow
def test_criterion_3_min_and_max_of_strings_return_a_value_sql_server_finds_equal_to_its_own(corpus_snapshot, duo):
    frames = customers(duo, ORDERED)
    select = ("SELECT MIN(c.Name) AS A, MAX(c.Name) AS B, MIN(c.CustomerCode) AS C, MAX(c.CustomerCode) AS D, "
              "MIN(c.Email) AS E, MAX(c.Email) AS F FROM ref.Customer AS c")
    file, function = generated(corpus_snapshot, select)
    assert no_manual_and_calls_the_helpers(file) is None, no_manual_and_calls_the_helpers(file)
    [expected] = on_sql_server(duo, select)
    [actual] = on_spark(duo, file, function, frames)
    reps = [representative(duo, c) for c in ("Name", "Name", "CustomerCode", "CustomerCode", "Email", "Email")]
    assert [r[v] for r, v in zip(reps, actual)] == [r[v] for r, v in zip(reps, expected)], (expected, actual)


@pytest.mark.slow
@pytest.mark.parametrize("column, direction", [("Name", "ASC"), ("CustomerCode", "DESC"), ("Email", "ASC")])
def test_criterion_3_order_by_a_string_lists_rows_in_sql_servers_order(corpus_snapshot, duo, column, direction):
    frames = customers(duo, ORDERED)
    select = f"SELECT c.CustomerId, c.{column} AS V FROM ref.Customer AS c ORDER BY c.{column} {direction}"
    file, function = generated(corpus_snapshot, select, kind="procedure")
    assert no_manual_and_calls_the_helpers(file) is None, no_manual_and_calls_the_helpers(file)
    rep = representative(duo, column)

    def runs(rows):
        """The rows cut into runs of keys SQL Server finds equal, each run a set: ties have no defined order."""
        out: list[tuple] = []
        for i, v in rows:
            key = None if v is None else rep[v]
            if out and out[-1][0] == key:
                out[-1][1].add(i)
            else:
                out.append((key, {i}))
        return out

    assert runs(on_spark(duo, file, function, frames)) == runs(on_sql_server(duo, select))


# ---------------------------------------------------------------- 4: a case that is not exact

NOT_EXACT = [
    ("= under a collation without exact equality", "SELECT c.CustomerId FROM ref.Customer AS c "
     "WHERE c.Name COLLATE Latin1_General_100_CI_AS = N'x'", "Latin1_General_100_CI_AS", "view", "RetailSample"),
    ("= case-sensitive nvarchar", "SELECT c.CustomerId FROM ref.Customer AS c "
     "WHERE c.Name COLLATE Latin1_General_100_CS_AS = N'x'", "Latin1_General_100_CS_AS", "view", "RetailSample"),
    ("= accent-insensitive", "SELECT c.CustomerId FROM ref.Customer AS c WHERE c.CustomerCode COLLATE Latin1_General_CI_AI = 'x'",
     "Latin1_General_CI_AI", "view", "RetailSample"),
    ("IN", "SELECT p.ProductId FROM ref.Product AS p WHERE p.Sku COLLATE Latin1_General_100_CS_AS IN ('a', 'b')",
     "Latin1_General_100_CS_AS", "view", "RetailSample"),
    ("NULLIF", "SELECT p.ProductId, NULLIF(p.Sku COLLATE Latin1_General_100_CI_AS, 'x') AS N FROM ref.Product AS p",
     "Latin1_General_100_CI_AS", "view", "RetailSample"),
    ("join", "SELECT a.ProductId AS A, b.ProductId AS B FROM ref.Product AS a JOIN ref.Product AS b "
     "ON a.Sku COLLATE Latin1_General_100_CS_AS = b.Sku", "Latin1_General_100_CS_AS", "view", "RetailSample"),
    ("COUNT(DISTINCT) under a database's collation", "SELECT COUNT(DISTINCT c.ColorName) AS N FROM Warehouse.Colors AS c",
     "Latin1_General_100_CI_AS", "view", "WideWorldImporters"),
    ("ordering under a case-sensitive collation", "SELECT p.ProductId FROM ref.Product AS p WHERE p.Sku > 'm'",
     "Latin1_General_CS_AS", "view", "RetailSample"),
    ("ordering under an equality-only collation", "SELECT c.CustomerId FROM ref.Customer AS c "
     "WHERE c.CustomerCode COLLATE Latin1_General_CI_AS < 'm'", "Latin1_General_CI_AS", "view", "RetailSample"),
    ("BETWEEN under a binary collation", "SELECT c.CustomerId FROM ref.Customer AS c "
     "WHERE c.Name COLLATE Latin1_General_BIN2 BETWEEN N'a' AND N'm'", "Latin1_General_BIN2", "view", "RetailSample"),
    ("MIN", "SELECT MIN(p.Sku) AS M FROM ref.Product AS p", "Latin1_General_CS_AS", "view", "RetailSample"),
    ("ORDER BY", "SELECT p.ProductId FROM ref.Product AS p ORDER BY p.Sku", "Latin1_General_CS_AS", "procedure", "RetailSample"),
    ("GROUP BY under a database's collation", "SELECT c.ColorName, COUNT(*) AS N FROM Warehouse.Colors AS c GROUP BY c.ColorName",
     "Latin1_General_100_CI_AS", "view", "WideWorldImporters"),
]
# A Spark sort, group or comparison of the refused string column (an empty `groupBy()` groups nothing, so it is allowed).
_REFUSED = r'F\.col\("\w+\.(Sku|Name|CustomerCode|ColorName)"\)'
SPARK_SORT_OR_GROUP = re.compile(rf"\.(orderBy|groupBy)\(\s*{_REFUSED}|{_REFUSED}\.(isin|between|asc\w*|desc\w*)\("
                                 rf"|F\.(nullif|count_distinct|countDistinct|min|max|min_by|max_by)\({_REFUSED}")
RAW_COMPARE = re.compile(r'F\.col\("\w+\.(Sku|Name|CustomerCode|ColorName)"\)\s*(==|!=|<=|>=|<|>)'
                         r'|(==|!=|<=|>=|<|>)\s*F\.col\("\w+\.(Sku|Name|CustomerCode|ColorName)"\)')


@pytest.mark.parametrize("select, collation, kind, database", [c[1:] for c in NOT_EXACT], ids=[c[0] for c in NOT_EXACT])
def test_criterion_4_a_case_that_is_not_exact_is_manual_work_that_names_the_collation_and_is_never_generated(
        corpus_snapshot, select, collation, kind, database):
    schema = {"RetailSample": "sales", "WideWorldImporters": "Warehouse"}[database]
    sql = f"CREATE VIEW {schema}.vTest AS {select}" if kind == "view" else \
        f"CREATE PROCEDURE {schema}.uspTest AS BEGIN\n{select};\nEND"
    file = generate_text(corpus_snapshot, sql, kind=kind, name="vTest" if kind == "view" else "uspTest", schema=schema,
                         database=database)

    assert file.layer1.passed, file.layer1.failures
    items = file.file.manual_items
    assert items, file.text
    # the Vietnamese collations ticket covers these two of the cases' collations
    ticket = "#264" if collation in ("Latin1_General_CI_AS", "Latin1_General_100_CI_AS") else "#89"
    waiting = [m for m in items if m.waits_for == (ticket,)]
    assert waiting, [(m.reason, m.waits_for) for m in items]
    assert all(collation.lower() in m.reason.lower() for m in waiting), [m.reason for m in waiting]
    assert not any(TICKET.search(m.reason) for m in items), [m.reason for m in items]
    assert not re.search(rf"ss\.columns\.\w+\([^\n]*{collation}", file.text), file.text
    assert not SPARK_SORT_OR_GROUP.search(file.text), file.text
    assert not RAW_COMPARE.search(file.text), file.text


# ---------------------------------------------------------------- 5: uniqueidentifier

GUID_QUERIES = {
    "<": "SELECT a.AddressTypeID AS A, b.AddressTypeID AS B FROM Person.AddressType AS a JOIN Person.AddressType AS b "
         "ON a.rowguid < b.rowguid",
    "= and >=": "SELECT a.AddressTypeID AS A, b.AddressTypeID AS B FROM Person.AddressType AS a JOIN Person.AddressType AS b "
                "ON a.rowguid = b.rowguid OR a.rowguid >= b.rowguid",
    "<>": "SELECT a.AddressTypeID AS A, b.AddressTypeID AS B FROM Person.AddressType AS a JOIN Person.AddressType AS b "
          "ON a.AddressTypeID < b.AddressTypeID WHERE a.rowguid <> b.rowguid",
    "IN": "SELECT a.AddressTypeID AS A, b.AddressTypeID AS B FROM Person.AddressType AS a JOIN Person.AddressType AS b "
          "ON a.AddressTypeID < b.AddressTypeID JOIN Person.AddressType AS c ON c.AddressTypeID = b.AddressTypeID "
          "WHERE a.rowguid IN (b.rowguid, c.rowguid)",
    "BETWEEN": "SELECT a.AddressTypeID AS A, b.AddressTypeID AS B, c.AddressTypeID AS C FROM Person.AddressType AS a "
               "JOIN Person.AddressType AS b ON a.AddressTypeID <> b.AddressTypeID "
               "JOIN Person.AddressType AS c ON c.rowguid BETWEEN a.rowguid AND b.rowguid",
    "NULLIF": "SELECT a.AddressTypeID AS A, b.AddressTypeID AS B, NULLIF(a.rowguid, b.rowguid) AS N "
              "FROM Person.AddressType AS a JOIN Person.AddressType AS b ON a.AddressTypeID <= b.AddressTypeID",
    "COUNT(DISTINCT)": "SELECT COUNT(DISTINCT a.rowguid) AS N FROM Person.AddressType AS a",
}


@pytest.mark.slow
def test_criterion_5_comparisons_of_uniqueidentifiers_use_the_guid_helpers_and_return_sql_servers_rows(corpus_snapshot, duo):
    frames = address_types(duo)
    failures = []
    for name, select in GUID_QUERIES.items():
        file, function = generated(corpus_snapshot, select, database="AdventureWorks2022", schema="Person")
        problem = no_manual_and_calls_the_helpers(file, "ss.columns.guid_")
        if problem:
            failures.append((name, problem))
            continue
        expected = bag(on_sql_server(duo, select), guid_value)
        actual = bag(on_spark(duo, file, function, frames), guid_value)
        if expected != actual:
            failures.append((name, "SQL Server", expected, "generated", actual))
    check_all(failures)


@pytest.mark.slow
def test_criterion_5_group_by_and_order_by_a_uniqueidentifier_follow_sql_server(corpus_snapshot, duo):
    frames = address_types(duo)
    grouped = "SELECT a.rowguid AS G, COUNT(*) AS N FROM Person.AddressType AS a GROUP BY a.rowguid"
    file, function = generated(corpus_snapshot, grouped, database="AdventureWorks2022", schema="Person")
    assert no_manual_and_calls_the_helpers(file, "ss.columns.guid_") is None, no_manual_and_calls_the_helpers(file, "ss.columns.guid_")
    actual = on_spark(duo, file, function, frames)
    assert all(g in GUIDS for g, _ in actual), actual                     # one of the original spellings
    assert bag(actual, guid_value) == bag(on_sql_server(duo, grouped), guid_value)

    ordered = "SELECT a.AddressTypeID AS A, a.rowguid AS G FROM Person.AddressType AS a ORDER BY a.rowguid DESC"
    file, function = generated(corpus_snapshot, ordered, database="AdventureWorks2022", schema="Person", kind="procedure")
    assert "ss.columns.guid_sort_key" in file.text and not file.file.manual_items, file.text

    def runs(rows):
        out: list[tuple] = []
        for i, g in rows:
            if out and out[-1][0] == guid_value(g):
                out[-1][1].add(i)
            else:
                out.append((guid_value(g), {i}))
        return out

    assert runs(on_spark(duo, file, function, frames)) == runs(on_sql_server(duo, ordered))


# ---------------------------------------------------------------- 6: varchar meeting nvarchar, and the nvarchar assumption

@pytest.mark.slow
def test_criterion_6_a_varchar_compared_with_an_nvarchar_is_generated_with_no_manual_item(corpus_snapshot, duo):
    frames = customers(duo)
    failures = []
    # Whichever side is written first, the comparison is an nvarchar one (Windows rules: 'straße' equals 'STRASSE').
    for select in ("SELECT c.CustomerId FROM ref.Customer AS c WHERE c.CustomerCode = N'STRASSE'",
                   "SELECT c.CustomerId FROM ref.Customer AS c WHERE N'STRASSE' = c.CustomerCode",
                   "SELECT c.CustomerId FROM ref.Customer AS c WHERE c.CustomerCode <> N'aesir'",
                   "SELECT c.CustomerId FROM ref.Customer AS c WHERE c.CustomerCode IN (N'aesir', N'THOR')",
                   "SELECT a.CustomerId AS A, b.CustomerId AS B FROM ref.Customer AS a JOIN ref.Customer AS b "
                   "ON a.CustomerCode = b.Name",
                   "SELECT a.CustomerId AS A, b.CustomerId AS B FROM ref.Customer AS a JOIN ref.Customer AS b "
                   "ON a.Name = b.CustomerCode"):
        file, function = generated(corpus_snapshot, select)
        assert any(n.kind == "implicit_convert" for n in file.artefact.nodes()), select      # lowering widened the varchar
        problem = no_manual_and_calls_the_helpers(file)
        if problem:
            failures.append((select, problem))
            continue
        expected, actual = bag(on_sql_server(duo, select)), bag(on_spark(duo, file, function, frames))
        if expected != actual:
            failures.append((select, "SQL Server", expected, "generated", actual))
    check_all(failures)


def assumption_text(file, collation: str) -> str:
    """The assumption the generator records for nvarchar strings compared under a non-binary collation (ticket 47, slice 3b)."""
    return (f"{file.artefact.identity}: nvarchar strings compared under the collation {collation} are exact for the "
            "characters of code page 1252 only: equality and ordering fail the query on any character beyond it, and ordering "
            "on any character but the ASCII letters, digits and space")


@pytest.mark.parametrize("select, collation", [
    ("SELECT c.CustomerId FROM ref.Customer AS c WHERE c.Name = N'x' OR c.Name <> N'y' OR c.Name IN (N'a', N'b')",
     "SQL_Latin1_General_CP1_CI_AS"),
    ("SELECT a.CustomerId AS A FROM ref.Customer AS a JOIN ref.Customer AS b ON a.Name COLLATE Latin1_General_CI_AS = b.Name",
     "Latin1_General_CI_AS"),
    ("SELECT c.CustomerId FROM ref.Customer AS c WHERE c.CustomerCode = N'x'", "SQL_Latin1_General_CP1_CI_AS"),
    ("SELECT c.CustomerId FROM ref.Customer AS c WHERE N'x' = c.CustomerCode", "SQL_Latin1_General_CP1_CI_AS"),
    ("SELECT c.CustomerId FROM ref.Customer AS c WHERE c.Name COLLATE SQL_Latin1_General_CP1_CS_AS = N'x'",
     "SQL_Latin1_General_CP1_CS_AS"),
    ("SELECT c.CustomerId FROM ref.Customer AS c WHERE c.Name COLLATE Latin1_General_CS_AS IN (N'x', N'y')",
     "Latin1_General_CS_AS"),
])
def test_criterion_6_comparing_nvarchar_under_a_non_binary_collation_records_one_assumption(corpus_snapshot, select,
                                                                                                    collation):
    file = generate_text(corpus_snapshot, f"CREATE VIEW sales.vTest AS {select}")

    assert file.layer1.passed, file.layer1.failures
    assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]
    named = [a for a in file.file.assumptions if collation in a]
    assert len(named) == 1, file.file.assumptions
    assert "1252" in named[0] and not TICKET.search(named[0]), named[0]
    assert named[0] == assumption_text(file, collation), named[0]


@pytest.mark.parametrize("select, kind, collation", [
    ("SELECT c.CustomerId FROM ref.Customer AS c WHERE c.Name < N'm'", "view", "SQL_Latin1_General_CP1_CI_AS"),
    ("SELECT c.CustomerId FROM ref.Customer AS c ORDER BY c.Name", "procedure", "SQL_Latin1_General_CP1_CI_AS"),
    ("SELECT c.CustomerId FROM ref.Customer AS c WHERE c.Name BETWEEN N'a' AND N'm'", "view", "SQL_Latin1_General_CP1_CI_AS"),
    ("SELECT c.CustomerId FROM ref.Customer AS c WHERE c.Name <> N'x'", "procedure", "SQL_Latin1_General_CP1_CI_AS"),
    ("SELECT a.CustomerId AS A FROM ref.Customer AS a JOIN ref.Customer AS b ON a.Name COLLATE Latin1_General_CS_AS = b.Name",
     "view", "Latin1_General_CS_AS"),
])
def test_criterion_5_47b_the_assumption_text_is_exact_for_each_comparison_and_artefact_kind(corpus_snapshot, select, kind,
                                                                                          collation):
    if kind == "view":
        sql, name = f"CREATE VIEW sales.vTest AS {select}", "vTest"
    else:
        sql, name = f"CREATE PROCEDURE sales.uspTest AS BEGIN\n{select};\nEND", "uspTest"
    file = generate_text(corpus_snapshot, sql, kind=kind, name=name)

    assert file.layer1.passed, file.layer1.failures
    assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]
    named = [a for a in file.file.assumptions if "nvarchar strings compared" in a]
    assert named == [assumption_text(file, collation)], file.file.assumptions
    assert "lower-cases" not in named[0] and "as written" not in named[0]


@pytest.mark.parametrize("select", [
    "SELECT c.CustomerId FROM ref.Customer AS c WHERE c.CustomerCode = 'x'",                          # varchar only
    "SELECT p.ProductId FROM ref.Product AS p WHERE p.Sku = 'x'",                                    # varchar, case-sensitive
    "SELECT c.CustomerId FROM ref.Customer AS c WHERE c.Name COLLATE Latin1_General_BIN2 = N'x'",       # binary
])
def test_criterion_6_no_such_assumption_without_an_nvarchar_compared_under_a_non_binary_collation(corpus_snapshot, select):
    file = generate_text(corpus_snapshot, f"CREATE VIEW sales.vTest AS {select}")

    assert file.layer1.passed, file.layer1.failures
    assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]
    assert not [a for a in file.file.assumptions if "1252" in a], file.file.assumptions


@pytest.mark.parametrize("select, expected", [
    ("SELECT c.Name AS V, COUNT(*) AS N FROM ref.Customer AS c GROUP BY c.Name", 1),
    ("SELECT c.Name AS V, c.CustomerCode AS W, COUNT(*) AS N FROM ref.Customer AS c GROUP BY c.Name, c.CustomerCode", 1),
    ("SELECT c.CustomerId AS V, COUNT(*) AS N FROM ref.Customer AS c GROUP BY c.CustomerId", 0),
])
def test_group_by_a_string_records_that_the_spelling_returned_is_not_fixed(corpus_snapshot, select, expected):
    file = generate_text(corpus_snapshot, f"CREATE VIEW sales.vTest AS {select}")

    assert file.layer1.passed, file.layer1.failures
    assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]
    assert len([a for a in file.file.assumptions if "spelling" in a]) == expected, file.file.assumptions
