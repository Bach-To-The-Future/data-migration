"""Generated code never keeps a character that SQL Server's conversion to a varchar's code page would change (issues
#257 and #258; Annex C 2.15): non-N literals, string parameters, and values meeting another code page. What cannot be
converted is manual work.

SQL Server is the oracle: each generated view or procedure runs on the sandbox's local Spark while the same T-SQL runs on
SQL Server, under a database of the collation the snapshot says. Expected values never come from here."""
from __future__ import annotations

import dataclasses
import os
import re
import types
from typing import Any

import pytest

from conftest import RUN, sa_connection
from generation_helpers import generate_text
from lowering_helpers import synthetic_module
from migrt.core.catalog import Snapshot
from support_harness import C, Duo, Oracle
from test_generation_comparisons import bag, customers, generated, on_spark, on_sql_server
from test_procedural_generation import Tables, procedure
from test_procedural_strings import called, created, on_target, text_parameter
from test_procedural_writes import generated_procedure, install, server, world

TICKET = re.compile(r"#\d+")
ERROR_LOG = ["ErrorLogId", "ProcName", "ErrorNumber", "ErrorMessage"]


# ---------------------------------------------------------------- snapshots and databases of another collation

def rebuilt(snapshot, change):
    """The snapshot with `change(object, fact)` applied to every fact."""
    return Snapshot.of("test", [dataclasses.replace(o, facts=tuple(change(o, f) for f in o.facts)) for o in snapshot.objects])


def recollated(snapshot, collation: str):
    """RetailSample as a database of the collation, its string columns included."""
    def change(o, f):
        if "RetailSample" not in o.identity:
            return f
        if f.name == "collation":
            return dataclasses.replace(f, value=collation)
        if f.name == "columns":
            return dataclasses.replace(f, value=[{**c, "collation": collation} if isinstance(c, dict) and c.get("collation")
                                                 else c for c in f.value])
        return f
    return rebuilt(snapshot, change)


def with_columns(snapshot, table: str, changes: dict[str, dict]):
    def change(o, f):
        if o.identity != table or f.name != "columns":
            return f
        return dataclasses.replace(f, value=[{**c, **changes.get(c["name"], {})} for c in f.value])
    return rebuilt(snapshot, change)


@pytest.fixture
def collated(spark, request):
    """A `Duo` over a scratch database of the collation the test names."""
    collation = request.param
    name = f"MigrtCodePageTest_{RUN}_{collation}"

    def drop(master):
        master.query(f"IF DB_ID(N'{name}') IS NOT NULL BEGIN ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK "
                     f"IMMEDIATE; DROP DATABASE [{name}]; END")

    with sa_connection() as master:
        drop(master)
        master.query(f"CREATE DATABASE [{name}] COLLATE {collation}")
    oracle = Oracle(os.environ.get("MSSQL_HOST", "sqlserver"), 1433, "sa", os.environ["MSSQL_SA_PASSWORD"], name)
    d = Duo(spark, oracle, name)
    yield d
    d.close()
    oracle.close()
    with sa_connection() as master:
        drop(master)


# ---------------------------------------------------------------- running and checking

def held(duo, text: str) -> str:
    """What SQL Server holds for a non-N literal of the text."""
    [row] = duo.tsql("SELECT CAST('" + text.replace("'", "''") + "' AS nvarchar(400)) AS v")
    return row["v"]


def unnamed(duo, assumptions, literals) -> list[str]:
    """The literals SQL Server changes that no assumption names together with what they became, and the unchanged ones
    that an assumption names as changed."""
    out = []
    for literal in literals:
        became = held(duo, literal)
        if became != literal and not any(literal in a and became in a for a in assumptions):
            out.append(f"no assumption says {literal!r} became {became!r}")
        if became == literal and any(literal in a for a in assumptions):
            out.append(f"an assumption names the unchanged {literal!r}")
    return out


def queries(snapshot, duo, frames, cases: dict) -> None:
    """Each case is (query, its non-N non-ASCII literals): generated with no manual item, the assumptions naming each
    changed literal, and run with SQL Server's rows."""
    failures = []
    for name, (select, literals) in cases.items():
        file, function = generated(snapshot, select)
        if file.file.manual_items:
            failures.append((name, "manual", [m.reason for m in file.file.manual_items]))
            continue
        failures += [(name, p) for p in unnamed(duo, file.file.assumptions, literals)]
        try:
            actual = bag(on_spark(duo, file, function, frames))
        except Exception as e:                                                  # reported with the other cases
            failures.append((name, f"{type(e).__name__}: {str(e)[:300]}"))
            continue
        expected = bag(on_sql_server(duo, select))
        if expected != actual:
            failures.append((name, "SQL Server", expected, "generated", actual))
    assert not failures, "\n".join(str(f) for f in failures)


def is_manual(file, *names: str) -> str | None:
    """None if the file holds manual work waiting for the collation matrix whose reason has every name."""
    items = file.file.manual_items
    if not items:
        return f"no manual item:\n{file.text}"
    waiting = [m for m in items if "#89" in m.waits_for and all(n.lower() in m.reason.lower() for n in names)]
    if not waiting:
        return f"no manual item waits and names {names}: {[(m.reason, m.waits_for) for m in items]}"
    if any(TICKET.search(m.reason) for m in items):
        return f"a reason holds a ticket number: {[m.reason for m in items]}"
    if not file.layer1.passed:
        return f"layer 1: {file.layer1.failures}"
    return None


def view(snapshot, select: str):
    return generate_text(snapshot, f"CREATE VIEW sales.vTest AS {select}")


def compiled_procedure(snapshot, sql: str, parameters=()):
    return generate_text(snapshot, sql, kind="procedure", name="uspTest", parameters=list(parameters))


# ---------------------------------------------------------------- 2: non-N literals in column code

# (CustomerId, CustomerCode, Name, Email, Region), every character in code page 1252.
ROWS = [(1, "abL", "abL", "abL", "emea"), (2, "ab?", "ab?", "a??", "emea"), (3, "a??", "a??", None, "apac"),
        (4, "OA", "OA", "?", "amer"), (5, "abc", "abc", "x-y", "emea"), (6, "L", "L", None, "apac"),
        (7, "abã", "abã", "d", "amer"), (8, "Lódz?", "Lódz?", "a", "emea")]
FROM = " FROM ref.Customer AS c"
COLUMN_LITERALS = {
    "=": ("SELECT c.CustomerId" + FROM + " WHERE c.CustomerCode = 'abŁ'", ["abŁ"]),
    "surrogate pair": ("SELECT c.CustomerId" + FROM + " WHERE c.CustomerCode = 'a\U0001f600'", ["a\U0001f600"]),
    "<> with the literal first": ("SELECT c.CustomerId" + FROM + " WHERE 'ΩĀ' <> c.CustomerCode", ["ΩĀ"]),
    "IN": ("SELECT c.CustomerId" + FROM + " WHERE c.CustomerCode IN ('abŁ', 'ΩĀ', 'zz')", ["abŁ", "ΩĀ"]),
    "NOT IN": ("SELECT c.CustomerId" + FROM + " WHERE c.CustomerCode NOT IN ('Łódź日', 'a\U0001f600')",
               ["Łódź日", "a\U0001f600"]),
    "nvarchar column": ("SELECT c.CustomerId" + FROM + " WHERE c.Name = 'abŁ'", ["abŁ"]),
    "select list": ("SELECT c.CustomerId, 'abŁ日' AS S, 'đā‐ſ\U0001f600' AS T, 'café' AS U" + FROM,
                    ["abŁ日", "đā‐ſ\U0001f600", "café"]),
    "COALESCE": ("SELECT c.CustomerId, COALESCE(c.Email, 'Łódź日') AS E" + FROM, ["Łódź日"]),
    "CASE": ("SELECT c.CustomerId, CASE WHEN c.CustomerId < 3 THEN 'ā' ELSE 'Ω' END AS K" + FROM, ["ā", "Ω"]),
    "literal COLLATE UTF-8 is converted from the database's page first":
        ("SELECT c.CustomerId, 'abŁ日' COLLATE Latin1_General_100_CI_AS_SC_UTF8 AS S" + FROM, ["abŁ日"]),
    "literal COLLATE another page is converted from the database's page first":
        ("SELECT c.CustomerId" + FROM + " WHERE c.CustomerCode = 'abŁ' COLLATE Vietnamese_BIN2", ["abŁ"]),
    "literal COLLATE converts again": ("SELECT c.CustomerId" + FROM + " WHERE c.CustomerCode = 'abã' COLLATE "
                                       "Vietnamese_BIN2", []),
}


@pytest.mark.slow
def test_257_c2_a_non_n_literal_in_column_code_behaves_as_in_sql_server_and_is_reported(corpus_snapshot, duo):
    queries(corpus_snapshot, duo, customers(duo, ROWS), COLUMN_LITERALS)


@pytest.mark.slow
@pytest.mark.parametrize("collated", ["Vietnamese_BIN2"], indirect=True)
def test_257_c2_a_non_n_literal_in_a_vietnamese_database_takes_code_page_1258(corpus_snapshot, collated):
    rows = [(1, "ab?", "ab?", "a", "emea"), (2, "abc", "abc", None, "emea"), (3, "đ", "đ", "d", "apac"),
            (4, "?", "?", "x", "amer")]
    where = "SELECT c.CustomerId" + FROM + " WHERE "
    cases = {f"= {text}": (where + f"c.CustomerCode = '{text}'", [text]) for text in ("abã", "abõ", "abŠ", "abþ", "đ")}
    cases |= {"IN": (where + "c.CustomerCode IN ('abã', 'Ł')", ["abã", "Ł"]),
              "nvarchar column": (where + "c.Name = 'abþ'", ["abþ"]),
              "select list": ("SELECT c.CustomerId, 'abãđŁ' AS S" + FROM, ["abãđŁ"])}
    queries(recollated(corpus_snapshot, "Vietnamese_BIN2"), collated, customers(collated, rows), cases)


@pytest.mark.slow
def test_257_c2_n_literals_ascii_and_unchanged_literals_generate_as_before(corpus_snapshot, duo):
    """Guards what already works: nothing is converted and nothing is reported."""
    frames = customers(duo, ROWS)
    select = "SELECT c.CustomerId, N'abŁ日' AS S, 'abc?' AS A, 'café€' AS B" + FROM + " WHERE c.CustomerCode <> 'abc'"
    file, function = generated(corpus_snapshot, select)

    assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]
    assert not [a for a in file.file.assumptions if any(t in a for t in ("abŁ日", "abc?", "café€"))], file.file.assumptions
    assert bag(on_spark(duo, file, function, frames)) == bag(on_sql_server(duo, select))


# ---------------------------------------------------------------- 2: non-N literals in procedural code

LITERALS = (
    "CREATE PROCEDURE sales.uspLit @p varchar(10), @ov varchar(20) OUTPUT, @on nvarchar(20) OUTPUT, "
    "@os varchar(20) OUTPUT, @oc varchar(20) OUTPUT, @ok varchar(20) OUTPUT, @od nvarchar(20) OUTPUT, "
    "@dn nvarchar(10) = 'abþŁ' AS BEGIN\n"
    "DECLARE @v varchar(10) = 'abŁ';\n"
    "DECLARE @n nvarchar(10);\n"
    "SET @n = 'ΩĀ日';\n"
    "DECLARE @r int = 0;\n"
    "IF @p = 'abŁ' SET @r = @r + 1;\n"
    "IF @p IN ('zz', 'ΩĀ') SET @r = @r + 2;\n"
    "IF @v = N'abL' SET @r = @r + 4;\n"
    "IF 'a\U0001f600' = @p SET @r = @r + 8;\n"
    "SET @ov = @v;\n"
    "SET @on = @n;\n"
    "SET @os = 'Łódź日';\n"
    "SET @oc = COALESCE(@p, 'ſ‐');\n"
    "IF @p IS NULL SET @ok = 'ā'; ELSE SET @ok = 'Ω\U0001f600';\n"
    "SET @od = @dn;\n"
    "RETURN @r;\nEND")
OUTPUTS = {"ov": "varchar(20)", "on": "nvarchar(20)", "os": "varchar(20)", "oc": "varchar(20)", "ok": "varchar(20)",
           "od": "nvarchar(20)"}
LITERAL_PARAMETERS = ([text_parameter("@p", "varchar", 10)]
                      + [text_parameter(f"@{n}", t.split("(")[0], 20, direction="output") for n, t in OUTPUTS.items()]
                      + [text_parameter("@dn", "nvarchar", 10)])


@pytest.mark.slow
def test_257_c2_non_n_literals_in_comparisons_variables_and_output_parameters_behave_as_in_sql_server(corpus_snapshot, duo):
    file, function = procedure(corpus_snapshot, LITERALS, LITERAL_PARAMETERS, name="uspLit")
    assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]
    changed = ["abþŁ", "abŁ", "ΩĀ日", "ΩĀ", "a\U0001f600", "Łódź日", "ſ‐", "ā", "Ω\U0001f600"]
    assert not unnamed(duo, file.file.assumptions, changed), (unnamed(duo, file.file.assumptions, changed),
                                                             file.file.assumptions)
    created(duo, LITERALS)

    for p in ("abL", "OA", "a??", "zz", None):
        arguments = {"p": p, **dict.fromkeys(OUTPUTS)}
        expected = called(duo, "uspLit", arguments, OUTPUTS)
        assert on_target(duo, function, arguments, OUTPUTS) == expected, p


@pytest.mark.slow
def test_257_c2_non_n_literals_in_inserts_updates_and_select_lists_store_what_sql_server_stores(corpus_snapshot, duo):
    world(duo)
    sql = ("CREATE PROCEDURE sales.uspWrite AS BEGIN\n"
           "INSERT audit.ErrorLog (ProcName, ErrorNumber, ErrorMessage) VALUES ('Łódź日', 1, N'Łódź'), "
           "('zed', 2, 'ā\U0001f600');\n"
           "UPDATE audit.ErrorLog SET ErrorMessage = 'abŁ' WHERE ProcName = 'zed';\n"
           "INSERT audit.ErrorLog (ProcName, ErrorNumber, ErrorMessage) SELECT 'ΩĀ', e.ErrorNumber + 10, 'đ‐ſ' "
           "FROM audit.ErrorLog AS e WHERE e.ErrorNumber = 2;\nEND")
    file, function = generated_procedure(corpus_snapshot, duo, sql, name="uspWrite")
    assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]
    changed = ["Łódź日", "ā\U0001f600", "abŁ", "ΩĀ", "đ‐ſ"]
    assert not unnamed(duo, file.file.assumptions, changed), (unnamed(duo, file.file.assumptions, changed),
                                                             file.file.assumptions)
    duo.tsql(server(sql).replace("sales.", "{s}."))
    duo.tsql("EXEC {s}.uspWrite")

    function(duo.session())

    duo.assert_same("ErrorLog", ERROR_LOG)


def secret_settings(name: str, value: str) -> dict:
    return {"format": "migrt-settings/1", "secrets": {name: {"value": value}}}


@pytest.mark.slow
def test_257_c2_a_literal_inside_a_marked_secret_is_converted_at_run_time(corpus_snapshot, duo):
    frames = customers(duo, ROWS[:2])
    source = "Password=Łunter2日!;"
    # The setting is filled in at deployment: its value is converted, not the text the source held.
    value = "Password=Ω\U0001f600abŁ!;"
    file, function = generated(corpus_snapshot, f"SELECT c.CustomerId, '{source}' AS Conn" + FROM)
    assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]
    [setting] = file.artefact.secret_settings
    for secret in ("unter2",):
        assert secret not in file.text and not [a for a in file.file.assumptions if secret in a], file.file.assumptions
    ss = duo.session(settings=secret_settings(setting, value))
    ss.spark = Tables(ss.spark, {n: frames["Customer"] for n in re.findall(r'spark\.read\.table\("([^"]+)"\)', file.text)})
    assert sorted(tuple(r) for r in function(ss).collect()) == [(i, held(duo, value)) for i in (1, 2)]

    sql = f"CREATE PROCEDURE sales.uspTest @o varchar(40) OUTPUT AS BEGIN\nSET @o = '{source}';\nEND"
    file, run = procedure(corpus_snapshot, sql, [text_parameter("@o", "varchar", 40, direction="output")])
    assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]
    [setting] = file.artefact.secret_settings
    assert "unter2" not in file.text and not [a for a in file.file.assumptions if "unter2" in a]
    result = run(duo.session(settings=secret_settings(setting, value)), o=None)
    assert result.outputs["o"] == held(duo, value)


# ---------------------------------------------------------------- 3: varchar and char parameters

PARAMETERS = ("CREATE PROCEDURE sales.uspHold @v varchar(3), @c char(5), @m varchar(max), @n nvarchar(3), "
              "@rv varchar(3) OUTPUT, @rc char(5) OUTPUT, @rm varchar(max) OUTPUT, @rn nvarchar(3) OUTPUT AS BEGIN\n"
              "SET @rv = @v;\nSET @rc = @c;\nSET @rm = @m;\nSET @rn = @n;\nEND")
HELD = {"rv": "varchar(3)", "rc": "char(5)", "rm": "varchar(max)", "rn": "nvarchar(3)"}
HELD_PARAMETERS = ([text_parameter("@v", "varchar", 3), text_parameter("@c", "char", 5),
                    text_parameter("@m", "varchar", -1), text_parameter("@n", "nvarchar", 3),
                    text_parameter("@rv", "varchar", 3, direction="output"),
                    text_parameter("@rc", "char", 5, direction="output"),
                    text_parameter("@rm", "varchar", -1, direction="output"),
                    text_parameter("@rn", "nvarchar", 3, direction="output")])
GIVEN = [("abã", "abõ", "abŠ abþ đ", "abŁ"), ("abõ", "abã", "ăâêôơư", "abã"), ("abŠ", "đŁ", "Łódź ‐ſ\U0001f600", "日本"),
         ("abþ", "þ", "ΩĀ€™œ日本", "Ω"), ("abŁ", "Łą", "a\u0301 ＡＢ", "þ"), ("đab", "\U0001f600ab", "", "đ"),
         ("\U0001f600\U0001f600", "abcdefŁ", "abc", "abc"), (None, None, None, None)]


def held_as_sql_server_holds(corpus_snapshot, duo) -> None:
    file, function = procedure(corpus_snapshot, PARAMETERS, HELD_PARAMETERS, name="uspHold")
    assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]
    created(duo, PARAMETERS)
    failures = []
    for values in GIVEN:
        arguments = {**dict(zip(("v", "c", "m", "n"), values)), **dict.fromkeys(HELD)}
        expected = called(duo, "uspHold", arguments, HELD)["outputs"]
        try:
            actual = on_target(duo, function, arguments, HELD)["outputs"]
        except Exception as e:                                                  # reported with the other cases
            actual = f"{type(e).__name__}: {str(e)[:200]}"
        if actual != expected:
            failures.append((values, "SQL Server", expected, "generated", actual))
    assert not failures, "\n".join(str(f) for f in failures)


@pytest.mark.slow
def test_257_c3_a_varchar_or_char_parameter_holds_what_sql_server_holds_under_code_page_1252(corpus_snapshot, duo):
    held_as_sql_server_holds(corpus_snapshot, duo)


@pytest.mark.slow
@pytest.mark.parametrize("collated", ["Vietnamese_CI_AS"], indirect=True)
def test_257_c3_a_varchar_or_char_parameter_holds_what_sql_server_holds_under_code_page_1258(corpus_snapshot, collated):
    held_as_sql_server_holds(recollated(corpus_snapshot, "Vietnamese_CI_AS"), collated)


# ---------------------------------------------------------------- 4: a varchar meeting another code page

OTHER_PAGE = {
    "COLLATE in the select list": ("SELECT c.CustomerId, c.CustomerCode COLLATE Vietnamese_BIN2 AS V" + FROM, []),
    "COLLATE in a condition": ("SELECT c.CustomerId" + FROM + " WHERE c.CustomerCode COLLATE Vietnamese_BIN2 = 'ab?'", []),
    "IN": ("SELECT c.CustomerId" + FROM + " WHERE c.CustomerCode COLLATE Vietnamese_BIN2 IN ('ab?', 'x')", []),
    "join": ("SELECT a.CustomerId AS A, b.CustomerId AS B FROM ref.Customer AS a JOIN ref.Customer AS b "
             "ON a.CustomerCode COLLATE Vietnamese_BIN2 = b.CustomerCode", []),
    "COALESCE": ("SELECT c.CustomerId, COALESCE(c.Email, c.CustomerCode COLLATE Vietnamese_BIN2) AS V" + FROM, []),
    "CASE": ("SELECT c.CustomerId, CASE WHEN c.CustomerId > 3 THEN c.CustomerCode COLLATE Vietnamese_BIN2 "
             "ELSE c.Email END AS V" + FROM, []),
}


@pytest.mark.slow
def test_257_c4_a_varchar_column_under_a_collation_of_another_page_is_converted_as_sql_server_converts_it(corpus_snapshot,
                                                                                                           duo):
    queries(corpus_snapshot, duo, customers(duo, ROWS), OTHER_PAGE)


@pytest.mark.slow
def test_257_c4_a_column_collation_of_another_page_converts_what_it_meets(corpus_snapshot, duo):
    # Email is a Vietnamese column: its data is what code page 1258 holds.
    rows = [(1, "abã", "a", "ab?", "emea"), (2, "d", "b", "đ", "emea"), (3, "abc", "c", "abc", "apac"),
            (4, "x", "d", "d", "amer"), (5, "y", "e", None, "amer")]
    frames = customers(duo, rows)
    duo.tsql("ALTER TABLE {s}.Customer ALTER COLUMN Email varchar(100) COLLATE Vietnamese_BIN2 NULL")
    # The rows were inserted while Email still had code page 1252: write them again, and check both sides hold the same.
    for i, _, _, email, _ in rows:
        duo.tsql(f"UPDATE {{s}}.Customer SET Email = {'NULL' if email is None else f"N'{email}'"} WHERE CustomerId = {i}")
    stored = {r["CustomerId"]: r["Email"] for r in duo.tsql("SELECT CustomerId, Email FROM {s}.Customer")}
    assert stored == {r["CustomerId"]: r["Email"] for r in frames["Customer"].select("CustomerId", "Email").collect()}
    snapshot = with_columns(corpus_snapshot, "RetailSample.ref.Customer", {"Email": {"collation": "Vietnamese_BIN2"}})
    where = "SELECT c.CustomerId" + FROM + " WHERE "
    queries(snapshot, duo, frames, {
        "literal": (where + "c.Email = 'abã'", []),
        "literal converted from the database's page first": (where + "c.Email = 'đ'", ["đ"]),
        "back to 1252": (where + "c.Email COLLATE SQL_Latin1_General_CP1_CI_AS = 'd'", []),
        "back to 1252 as a value": ("SELECT c.CustomerId, c.Email COLLATE SQL_Latin1_General_CP1_CI_AS AS V" + FROM, []),
        "another column under its collation": (where + "c.Email = c.CustomerCode COLLATE Vietnamese_BIN2", []),
    })


VALUES_PROCEDURE = ("CREATE PROCEDURE sales.uspColl @p varchar(10), @o varchar(10) OUTPUT, @q varchar(10) OUTPUT AS BEGIN\n"
                    "DECLARE @r int = 0;\n"
                    "IF @p COLLATE Vietnamese_BIN2 = 'ab?' SET @r = 1;\n"
                    "SET @o = @p COLLATE Vietnamese_BIN2;\n"
                    "DECLARE @x varchar(10) = @p COLLATE Vietnamese_BIN2;\n"
                    "SET @q = @x;\n"
                    "RETURN @r;\nEND")


@pytest.mark.slow
def test_257_c4_procedural_values_under_a_collation_of_another_page_are_converted_as_sql_server_does(corpus_snapshot, duo):
    parameters = [text_parameter("@p", "varchar", 10)] + [text_parameter(n, "varchar", 10, direction="output")
                                                          for n in ("@o", "@q")]
    file, function = procedure(corpus_snapshot, VALUES_PROCEDURE, parameters, name="uspColl")
    assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]
    created(duo, VALUES_PROCEDURE)
    outputs = {"o": "varchar(10)", "q": "varchar(10)"}

    for p in ("abã", "abŠ", "abþ", "abc", "€Œ", None):
        arguments = {"p": p, "o": None, "q": None}
        assert on_target(duo, function, arguments, outputs) == called(duo, "uspColl", arguments, outputs), p


def stored_as(snapshot, collation: str):
    """ErrorLog with ProcName a varchar of the collation, and ErrorMessage a varchar of the database's."""
    return with_columns(snapshot, "RetailSample.audit.ErrorLog", {
        "ProcName": {"declared_type": "varchar", "system_type": "varchar", "max_length": 128, "collation": collation},
        "ErrorMessage": {"declared_type": "varchar", "system_type": "varchar", "max_length": 128}})


@pytest.mark.slow
def test_257_c4_a_store_into_a_column_of_another_page_holds_what_sql_server_stores(corpus_snapshot, duo):
    duo.table("ErrorLog", [C("ErrorLogId", "int", nullable=False, identity=(1, 1)),
                           C("ProcName", "varchar(128)", nullable=False, collation="Vietnamese_CI_AS"),
                           C("ErrorNumber", "int", nullable=False), C("ErrorMessage", "varchar(128)", nullable=False)],
              primary_key=("ErrorLogId",))
    sql = ("CREATE PROCEDURE sales.uspStore @who varchar(128), @msg varchar(128) AS BEGIN\n"
           "INSERT audit.ErrorLog (ProcName, ErrorNumber, ErrorMessage) VALUES (@who, 1, @msg), ('abã', 2, 'abã');\n"
           "INSERT audit.ErrorLog (ProcName, ErrorNumber, ErrorMessage) SELECT e.ErrorMessage, e.ErrorNumber + 10, "
           "e.ErrorMessage FROM audit.ErrorLog AS e;\n"
           "UPDATE audit.ErrorLog SET ProcName = @msg WHERE ErrorNumber = 1;\n"
           "UPDATE audit.ErrorLog SET ProcName = ErrorMessage WHERE ErrorNumber = 2;\nEND")
    file, function = generated_procedure(stored_as(corpus_snapshot, "Vietnamese_CI_AS"), duo, sql,
                                         [text_parameter("@who", "varchar", 128), text_parameter("@msg", "varchar", 128)],
                                         name="uspStore")
    assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]
    duo.tsql(server(sql).replace("sales.", "{s}."))
    duo.tsql("EXEC {s}.uspStore @who = N'abõ', @msg = N'abŠ'")

    function(duo.session(), who="abõ", msg="abŠ")

    duo.assert_same("ErrorLog", ERROR_LOG)


@pytest.mark.parametrize("select, collation", [
    ("SELECT c.CustomerId" + FROM + " WHERE c.CustomerCode COLLATE Cyrillic_General_BIN2 = 'x'", "Cyrillic_General_BIN2"),
    ("SELECT c.CustomerCode COLLATE Polish_BIN2 AS V" + FROM, "Polish_BIN2"),
    ("SELECT c.CustomerId" + FROM + " WHERE c.CustomerCode COLLATE SQL_Latin1_General_CP850_BIN2 IN ('x', 'y')",
     "SQL_Latin1_General_CP850_BIN2"),
    ("SELECT a.CustomerId AS A FROM ref.Customer AS a JOIN ref.Customer AS b "
     "ON a.CustomerCode COLLATE Japanese_BIN2 = b.CustomerCode", "Japanese_BIN2"),
])
def test_257_c4_a_collation_of_a_page_the_library_cannot_convert_to_is_manual_work(corpus_snapshot, select, collation):
    file = view(corpus_snapshot, select)

    assert is_manual(file, collation) is None, is_manual(file, collation)


def test_257_c4_values_and_stores_that_meet_a_page_the_library_cannot_convert_to_are_manual_work(corpus_snapshot):
    parameters = [text_parameter("@p", "varchar", 10), text_parameter("@o", "varchar", 10, direction="output")]
    failures = []
    for statement in ("IF @p COLLATE Cyrillic_General_BIN2 = 'x' SET @o = 'y';", "SET @o = @p COLLATE Polish_BIN2;"):
        file = compiled_procedure(corpus_snapshot, "CREATE PROCEDURE sales.uspTest @p varchar(10), @o varchar(10) OUTPUT "
                                  f"AS BEGIN\n{statement}\nEND", parameters)
        failures.append(is_manual(file))
    snapshot = stored_as(corpus_snapshot, "Cyrillic_General_BIN2")
    for statement in ("INSERT audit.ErrorLog (ProcName, ErrorNumber, ErrorMessage) VALUES (@p, 1, 'm');",
                      "UPDATE audit.ErrorLog SET ProcName = @p WHERE ErrorNumber = 1;"):
        file = compiled_procedure(snapshot, "CREATE PROCEDURE sales.uspTest @p varchar(10) AS BEGIN\n"
                                  f"{statement}\nEND", parameters[:1])
        failures.append(is_manual(file))

    assert failures == [None] * 4, failures


def test_257_c4_a_collation_conflict_stays_manual_work(corpus_snapshot):
    """Guards what already works."""
    snapshot = with_columns(corpus_snapshot, "RetailSample.ref.Customer", {"Email": {"collation": "Vietnamese_BIN2"}})

    file = view(snapshot, "SELECT c.CustomerId" + FROM + " WHERE c.Email = c.CustomerCode")

    assert [m for m in file.file.manual_items if "conflict" in m.reason], [m.reason for m in file.file.manual_items]


@pytest.mark.parametrize("select", [
    "SELECT c.CustomerId" + FROM + " WHERE c.CustomerCode = c.Email",
    "SELECT c.CustomerCode COLLATE Latin1_General_BIN2 AS V" + FROM,
    "SELECT c.CustomerId" + FROM + " WHERE c.CustomerCode COLLATE Latin1_General_CI_AS = 'x'",
    "SELECT c.CustomerId" + FROM + " WHERE c.Name COLLATE Vietnamese_BIN2 = N'x'",        # nvarchar is not converted
    "SELECT c.Name COLLATE Cyrillic_General_BIN2 AS V" + FROM,
])
def test_257_c4_a_value_that_meets_no_other_code_page_is_not_converted(corpus_snapshot, select):
    """Guards what already works."""
    file = view(corpus_snapshot, select)

    assert file.layer1.passed, file.layer1.failures
    assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]
    assert "to_code_page" not in file.text, file.text


# ---------------------------------------------------------------- 5: a database code page the library cannot convert to

UNSUPPORTED = {"Cyrillic_General_CI_AS": "1251", "Cyrillic_General_BIN2": "1251", "Japanese_BIN2": "932",
               "SQL_Latin1_General_CP850_BIN2": "850"}


def code_lines_holding(file, text: str) -> list[str]:
    return [line for line in file.text.splitlines() if text in line and not line.lstrip().startswith("#")]


@pytest.mark.parametrize("collation", list(UNSUPPORTED))
def test_257_c5_a_non_ascii_non_n_literal_is_manual_work_naming_the_collation_and_page(corpus_snapshot, collation):
    snapshot = recollated(corpus_snapshot, collation)
    page = UNSUPPORTED[collation]
    out = [text_parameter("@o", "nvarchar", 20, direction="output")]
    head = "CREATE PROCEDURE sales.uspTest @o nvarchar(20) OUTPUT AS BEGIN\n"
    cases = {
        "select list": (view(snapshot, "SELECT c.CustomerId, 'Привет' AS S" + FROM), "Привет"),
        "COLLATE": (view(snapshot, "SELECT 'abé' COLLATE SQL_Latin1_General_CP1_CI_AS AS S" + FROM), "abé"),
        "COALESCE": (view(snapshot, "SELECT COALESCE(c.Email, 'Łódź') AS S" + FROM), "Łódź"),
        "assignment": (compiled_procedure(snapshot, head + "SET @o = 'abŁ';\nEND", out), "abŁ"),
        "declaration": (compiled_procedure(snapshot, head + "DECLARE @v nvarchar(9) = 'é€';\nSET @o = @v;\nEND", out), "é€"),
    }
    if collation.endswith("BIN2"):
        cases["comparison"] = (view(snapshot, "SELECT c.CustomerId" + FROM + " WHERE c.CustomerCode = 'Ωmega'"), "Ωmega")
    failures = []
    for name, (file, literal) in cases.items():
        problem = is_manual(file, collation, page)
        if problem:
            failures.append((name, problem))
        elif code_lines_holding(file, literal):
            failures.append((name, "passed through", code_lines_holding(file, literal)))
    assert not failures, "\n".join(str(f) for f in failures)


@pytest.mark.parametrize("collation", list(UNSUPPORTED))
@pytest.mark.parametrize("kind, length", [("varchar", 10), ("char", 3), ("varchar", -1)])
def test_257_c5_a_varchar_or_char_parameter_is_manual_work_naming_the_collation_and_page(corpus_snapshot, collation, kind,
                                                                                         length):
    declared = f"{kind}({'max' if length == -1 else length})"
    sql = f"CREATE PROCEDURE sales.uspTest @v {declared} AS BEGIN\nRETURN 0;\nEND"

    file = compiled_procedure(recollated(corpus_snapshot, collation), sql, [text_parameter("@v", kind, length)])

    assert is_manual(file, collation, UNSUPPORTED[collation]) is None, is_manual(file, collation, UNSUPPORTED[collation])
    assert file.file.fails_when_called


@pytest.mark.parametrize("collation", list(UNSUPPORTED))
def test_257_c5_ascii_literals_n_literals_and_nvarchar_parameters_still_generate(corpus_snapshot, collation):
    """Guards what already works."""
    snapshot = recollated(corpus_snapshot, collation)
    sql = ("CREATE PROCEDURE sales.uspTest @n nvarchar(5), @o nvarchar(20) OUTPUT AS BEGIN\n"
           "DECLARE @v varchar(9) = 'abc?';\nSET @o = N'Привет';\nSET @o = @n;\nEND")
    parameters = [text_parameter("@n", "nvarchar", 5), text_parameter("@o", "nvarchar", 20, direction="output")]
    files = [compiled_procedure(snapshot, sql, parameters),
             view(snapshot, "SELECT c.CustomerId, 'abc ~' AS S, N'é' AS T" + FROM)]
    if collation.endswith("BIN2"):
        files.append(view(snapshot, "SELECT c.CustomerId" + FROM + " WHERE c.CustomerCode IN ('abc', 'x')"))

    for file in files:
        assert file.layer1.passed, file.layer1.failures
        assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]


# ---------------------------------------------------------------- 7: a call into another database

def in_database(snapshot, database: str, collation: str | None):
    """The snapshot with that database's default collation changed (None: as extracted)."""
    return rebuilt(snapshot, lambda o, f: dataclasses.replace(f, value=collation)
                   if collation and o.identity == database and f.name == "collation" else f)


def callee_in(snapshot, database: str, sql: str, kind: str, name: str, parameters, **more):
    """The callee generated in its database, and the snapshot that holds it too."""
    arguments: dict[str, Any] = dict(kind=kind, name=name, schema="dbo", database=database, parameters=list(parameters),
                                     **more)
    file = generate_text(snapshot, sql, **arguments)
    return file, synthetic_module(snapshot, sql, **arguments)[0].snapshot


def there(other, database: str, sql: str) -> str:
    """The caller's or callee's T-SQL with the snapshot database's names replaced by the scratch database's."""
    return sql.replace(f"{database}.dbo.", f"[{other.database}].[{other.schema}].").replace("dbo.", "{s}.")


def installed(monkeypatch, file, name: str) -> None:
    module = types.ModuleType(file.file.relative_path.removesuffix(".py").replace("/", "."))
    exec(compile(file.text, f"{name}.py", "exec"), module.__dict__)
    install(monkeypatch, module)


# (the callee's database, its collation on both sides, a non-N literal of the callee's, the caller's arguments)
CALLS = {
    "another code page": ("AdventureWorks2022", "Vietnamese_BIN2", "ađ", ["að", "abã", "abþ", "đŁ", "abc", None]),
    "the same page under another collation name": ("WideWorldImporters", "Latin1_General_100_CI_AS", "aé",
                                                   ["að", "abã", "abc", None]),
    "the same collation": ("AdventureWorks2022", "SQL_Latin1_General_CP1_CI_AS", "aé", ["að", "abã", "abc", None]),
}


@pytest.mark.slow
@pytest.mark.parametrize("database, collated, literal, givens",
                         [(d, c, t, g) for d, c, t, g in CALLS.values()], ids=list(CALLS), indirect=["collated"])
def test_257_c7_arguments_and_outputs_of_a_call_into_another_database_take_the_callees_code_page(
        corpus_snapshot, duo, collated, monkeypatch, database, literal, givens):
    """Under the same page and the same collation this guards what already works."""
    collation = collated.database.removeprefix(f"MigrtCodePageTest_{RUN}_")
    # WideWorldImporters is Latin1_General_100_CI_AS as extracted.
    snapshot = in_database(corpus_snapshot, database, collation if database == "AdventureWorks2022" else None)
    callee_sql = ("CREATE PROCEDURE dbo.uspCallee @p varchar(10), @seen nvarchar(10) OUTPUT, @made varchar(10) OUTPUT, "
                  "@wide nvarchar(10) OUTPUT, @both varchar(10) OUTPUT, "
                  f"@d varchar(10) = '{literal}' AS BEGIN\n"
                  f"SET @seen = @p;\nSET @made = '{literal}';\nSET @wide = @d;\nEND")
    callee_parameters = [text_parameter("@p", "varchar", 10),
                         text_parameter("@seen", "nvarchar", 10, direction="output"),
                         text_parameter("@made", "varchar", 10, direction="output"),
                         text_parameter("@wide", "nvarchar", 10, direction="output"),
                         text_parameter("@both", "varchar", 10, direction="output"),
                         {**text_parameter("@d", "varchar", 10), "default": f"'{literal}'"}]
    callee, snapshot = callee_in(snapshot, database, callee_sql, "procedure", "uspCallee", callee_parameters)
    assert callee.file.manual_items == [], [m.reason for m in callee.file.manual_items]
    outputs = {"seen": "nvarchar(10)", "made": "varchar(10)", "wide": "nvarchar(10)", "both": "varchar(10)"}
    caller_sql = ("CREATE PROCEDURE sales.uspCaller @a varchar(10), @seen nvarchar(10) OUTPUT, @made varchar(10) OUTPUT, "
                  "@wide nvarchar(10) OUTPUT, @both varchar(10) OUTPUT AS BEGIN\n"
                  "SET @both = @a;\n"
                  f"EXEC {database}.dbo.uspCallee @a, @seen OUTPUT, @made OUTPUT, @wide OUTPUT, @both OUTPUT;\nEND")
    parameters = [text_parameter("@a", "varchar", 10)] + [text_parameter(f"@{n}", t.split("(")[0], 10, direction="output")
                                                          for n, t in outputs.items()]
    caller = generate_text(snapshot, caller_sql, kind="procedure", name="uspCaller", parameters=parameters,
                           generated_in_project={f"{database}.dbo.uspCallee": "procedure"})
    assert caller.file.manual_items == [], [m.reason for m in caller.file.manual_items]
    installed(monkeypatch, callee, "uspCallee")
    namespace: dict = {}
    exec(compile(caller.text, "uspCaller.py", "exec"), namespace)
    collated.tsql(there(collated, database, callee_sql))
    created(duo, there(collated, database, caller_sql).replace("{s}.uspCallee",
                                                               f"[{collated.schema}].uspCallee"))

    failures = []
    for given in givens:
        arguments = {"a": given, **dict.fromkeys(outputs)}
        expected = called(duo, "uspCaller", arguments, outputs)["outputs"]
        try:
            actual = on_target(duo, namespace["uspCaller"], arguments, outputs)["outputs"]
        except Exception as e:                                                  # reported with the other cases
            actual = f"{type(e).__name__}: {str(e)[:200]}"
        if actual != expected:
            failures.append((given, "SQL Server", expected, "generated", actual))
    assert not failures, "\n".join(str(f) for f in failures)


RETURNED = {"name": "", "declared_type": "varchar", "system_type": "varchar", "max_length": 10, "precision": 0, "scale": 0,
            "nullable": True}
FUNCTION = "CREATE FUNCTION dbo.fnMade (@p varchar(10)) RETURNS varchar(10) AS BEGIN\nRETURN 'ađ';\nEND"


def with_function(corpus_snapshot):
    snapshot = in_database(corpus_snapshot, "AdventureWorks2022", "Vietnamese_BIN2")
    return callee_in(snapshot, "AdventureWorks2022", FUNCTION, "scalar_function", "fnMade",
                     [text_parameter("@p", "varchar", 10)], returns=RETURNED)


@pytest.mark.parametrize("condition", ["AdventureWorks2022.dbo.fnMade('a') = 'x'", "'ad' <> AdventureWorks2022.dbo.fnMade('a')",
                                       "AdventureWorks2022.dbo.fnMade('a') IN ('ad', 'x')"])
def test_257_c7_comparing_a_function_of_another_collations_database_with_a_literal_is_manual_work(corpus_snapshot, condition):
    """Guards what already works."""
    _, snapshot = with_function(corpus_snapshot)

    file = generate_text(snapshot, "CREATE VIEW sales.vTest AS SELECT c.CustomerId" + FROM + f" WHERE {condition}",
                         generated_in_project={"AdventureWorks2022.dbo.fnMade": "scalar_function"})

    assert file.layer1.passed, file.layer1.failures
    assert file.file.manual_items, file.text


@pytest.mark.slow
@pytest.mark.parametrize("collated", ["Vietnamese_BIN2"], indirect=True)
def test_257_c7_a_function_return_from_another_database_is_converted_or_manual_work(corpus_snapshot, duo, collated,
                                                                                     monkeypatch):
    """Passes while the call is manual work; once it is generated it must give SQL Server's value."""
    callee, snapshot = with_function(corpus_snapshot)
    sql = ("CREATE PROCEDURE sales.uspTest @o varchar(10) OUTPUT AS BEGIN\n"
           "DECLARE @r varchar(10) = AdventureWorks2022.dbo.fnMade('a');\nSET @o = @r;\nEND")
    caller = generate_text(snapshot, sql, kind="procedure", name="uspTest",
                           parameters=[text_parameter("@o", "varchar", 10, direction="output")],
                           generated_in_project={"AdventureWorks2022.dbo.fnMade": "scalar_function"})
    collated.tsql(there(collated, "AdventureWorks2022", FUNCTION))
    created(duo, there(collated, "AdventureWorks2022", sql))
    expected = called(duo, "uspTest", {"o": None}, {"o": "varchar(10)"})
    assert expected["outputs"] == {"o": "ad"}

    if caller.file.manual_items:
        assert caller.file.fails_when_called
        return
    installed(monkeypatch, callee, "fnMade")
    namespace: dict = {}
    exec(compile(caller.text, "uspTest.py", "exec"), namespace)
    assert on_target(duo, namespace["uspTest"], {"o": None}, {"o": "varchar(10)"}) == expected


@pytest.mark.slow
def test_257_c4_group_by_a_column_under_a_collation_of_another_page_groups_the_converted_values(corpus_snapshot, duo):
    # Under code page 1258: ã, õ and ð become `?`, so several of these codes are one group.
    codes = ["abã", "abõ", "ab?", "abc", "abþ", "abc", "ð", "?", "d"]
    frames = customers(duo, [(i, code, "x", None, "emea") for i, code in enumerate(codes, 1)])
    key = "c.CustomerCode COLLATE Vietnamese_BIN2"
    queries(corpus_snapshot, duo, frames, {
        "the key alone": (f"SELECT {key} AS V" + FROM + f" GROUP BY {key}", []),
        "with COUNT": (f"SELECT {key} AS V, COUNT(*) AS N" + FROM + f" GROUP BY {key}", []),
        "COUNT of a column beside two keys": (f"SELECT {key} AS V, c.Region, COUNT(c.CustomerId) AS N" + FROM
                                              + f" GROUP BY {key}, c.Region", []),
    })
