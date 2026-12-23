"""Strings and uniqueidentifier values in procedural code (spec section 6, "Procedural code and twins"): a variable is a
Python value (`None` is NULL), so comparing two of them under a collation, holding a bounded string parameter and reading
a string parameter inside a query must each give what SQL Server gives. A case the support library cannot reproduce
exactly is manual work that names the collation.

SQL Server is the oracle: the twins are compared with it value by value, and each generated procedure or batch runs on
the sandbox's local Spark while the same T-SQL runs on SQL Server. Expected values never come from a table written here."""
from __future__ import annotations

import dataclasses
import itertools
import re

import pytest

import migrt_spark as lib
from migrt_spark.twins import Twins
from migrt.core.catalog import Snapshot
from generation_helpers import generate_text
from lowering_helpers import parameter
from support_columns_cases import guid_sample, guid_text
from test_generation_comparisons import ORDERED as ORDERED_ROWS, READ, customers
from test_procedural_generation import Tables, procedure, sql_literal
from test_procedural_writes import generated_procedure, server, world
from test_support_columns import boolean, literal, tri

TICKET = re.compile(r"#\d+")
ORDERED = "SQL_Latin1_General_CP1_CI_AS"           # the one collation whose ordering is exact, and the sandbox's default
EQUALITY_COLLATIONS = ["SQL_Latin1_General_CP1_CI_AS", "SQL_Latin1_General_CP1_CS_AS", "Latin1_General_CI_AS",
                       "Latin1_General_CS_AS", "Latin1_General_BIN2", "Latin1_General_BIN"]
# Spellings equal under some rules and not others; every character is in code page 1252.
BYTES_STRINGS = [None, "", " ", "straße", "STRASSE", "strasse ", "ss", "ß", "Æsir", "AESIR", "aesir", "café", "CAFÉ", "cafe",
                 "Šárka", "šárka", "Œuvre", "oeuvre", "abc", "ABC  ", "abd", "a-b", "ab", "_a", "Þór", "thor"]
# nvarchar equality also meets characters beyond code page 1252, which only a binary collation compares: under any other
# the twin raises (ticket 47, slice 3b), so the others get the covered strings, with the nvarchar-only covered ones.
BEYOND_1252 = ["Łódź", "łÓDŹ", "lodz", "Ωmega", "ωMEGA"]
UTF16_COVERED = BYTES_STRINGS + ["€uro", "ŸÿŸ", "™", "\u0081a", "a\u008d ", "Žlutý", "žLUTÝ"]
UTF16_EQUAL = UTF16_COVERED + BEYOND_1252
FOLD_COLLATIONS = ["SQL_Latin1_General_CP1_CI_AS", "SQL_Latin1_General_CP1_CS_AS", "Latin1_General_CI_AS",
                   "Latin1_General_CS_AS"]
BINARY_COLLATIONS = ["Latin1_General_BIN2", "Latin1_General_BIN"]
# nvarchar ordering covers ASCII letters, digits and space only.
UTF16_ORDERED = [None, "", " ", "abc", "ABC", "ABC  ", "ab c", "ab", "a1", "10", "9", "Zeta", "zeta", "abd ", " x", "Z9"]
OPS = ["=", "<>", "<", "<=", ">", ">="]


# ---------------------------------------------------------------- the oracle's side

def truths(duo, unit: str, rows: list[tuple], conditions: list[str], typed=None) -> list[list[bool | None]]:
    """For each row of values (columns v0, v1, ...), SQL Server's truth of each condition over them. `typed` writes a
    value as T-SQL; by default a varchar (unit 'bytes') or nvarchar (unit 'utf16_units') written as hex."""
    typed = typed or (lambda v: literal(duo, v, unit))
    width = len(rows[0])
    values = ", ".join("(" + ", ".join([str(i)] + [typed(v) for v in row]) + ")" for i, row in enumerate(rows))
    columns = ", ".join(f"{tri(c)} AS r{k}" for k, c in enumerate(conditions))
    names = ", ".join(["id"] + [f"v{k}" for k in range(width)])
    found = duo.tsql(f"SELECT id, {columns} FROM (VALUES {values}) AS t({names}) ORDER BY id")
    return [[boolean(r[f"r{k}"]) for k in range(len(conditions))] for r in found]


def differences(rows, expected, actual) -> None:
    wrong = [(row, e, a) for row, e, a in zip(rows, expected, actual) if e != a]
    assert not wrong, f"{len(wrong)} of {len(rows)} differ from SQL Server; first (values, SQL Server, twin): {wrong[:6]}"


def text_parameter(name: str, type_: str, length: int, *, direction: str = "input") -> dict:
    """A string parameter fact as the extractor reads it: `length` characters (-1 for max), its width in bytes."""
    fact = parameter(name, "varchar", length=length, direction=direction)
    width = -1 if length == -1 else (2 * length if type_ in ("nvarchar", "nchar") else length)
    fact.update({"declared_type": type_, "system_type": type_, "max_length": width})
    return fact


def guid_parameter(name: str) -> dict:
    fact = parameter(name)
    fact.update({"declared_type": "uniqueidentifier", "system_type": "uniqueidentifier", "max_length": 16, "precision": 0,
                 "scale": 0})
    return fact


def encoded(conditions: list[str]) -> str:
    """Statements that leave in @r each condition's truth as a digit in base 3: 1 true, 2 false, 0 unknown."""
    lines = []
    for c in conditions:
        lines += ["SET @r = @r * 3;", f"IF {c} SET @r = @r + 1;", f"IF NOT ({c}) SET @r = @r + 2;"]
    return "\n".join(lines)


def created(duo, sql: str) -> None:
    duo.tsql(sql.replace("ref.", "{s}.").replace("sales.", "{s}."))


def called(duo, name: str, arguments: dict, outputs: dict[str, str] | None = None) -> dict:
    """The procedure (already created) called on SQL Server: its return code and each output parameter's value."""
    outputs = outputs or {}
    declarations = "".join(f"DECLARE @o_{n} {kind} = NULL; " for n, kind in outputs.items())
    passed = [f"@{n} = @o_{n} OUTPUT" if n in outputs else f"@{n} = {sql_literal(v)}" for n, v in arguments.items()]
    selected = ["@rc AS rc"] + [f"@o_{n} AS o_{n}" for n in outputs]
    rows, errors = duo.run(f"DECLARE @rc int; {declarations}EXEC @rc = {{s}}.{name} {', '.join(passed)}; "
                           f"SELECT {', '.join(selected)}")
    assert not errors, errors
    return {"return_code": rows[0]["rc"], "outputs": {n: rows[0][f"o_{n}"] for n in outputs}}


def on_target(duo, function, arguments: dict, outputs=()) -> dict:
    result = function(duo.session(), **arguments)
    return {"return_code": result.return_code, "outputs": {n: result.outputs[n] for n in outputs}}


# ---------------------------------------------------------------- 1: the twins compare strings as SQL Server does

@pytest.mark.slow
@pytest.mark.parametrize("collation", EQUALITY_COLLATIONS)
def test_criterion_1_equality_twins_under_each_exact_collation_give_sql_servers_truth(duo, collation):
    ss = duo.session()
    for unit, strings in (("bytes", BYTES_STRINGS), ("utf16_units", UTF16_EQUAL if collation in BINARY_COLLATIONS else UTF16_COVERED)):
        rows = list(itertools.product(strings, repeat=2))
        conditions = [f"v0 COLLATE {collation} {op} v1" for op in ("=", "<>")]
        expected = truths(duo, unit, rows, conditions)
        actual = [[ss.twin.compare(op, a, b, collation=collation, unit=unit) for op in ("=", "<>")] for a, b in rows]
        differences(rows, expected, actual)


@pytest.mark.slow
def test_criterion_1_ordering_twins_under_the_ordered_collation_give_sql_servers_truth(duo):
    ss = duo.session()
    for unit, strings in (("bytes", BYTES_STRINGS), ("utf16_units", UTF16_ORDERED)):
        rows = list(itertools.product(strings, repeat=2))
        expected = truths(duo, unit, rows, [f"v0 COLLATE {ORDERED} {op} v1" for op in OPS])
        actual = [[ss.twin.compare(op, a, b, collation=ORDERED, unit=unit) for op in OPS] for a, b in rows]
        differences(rows, expected, actual)


@pytest.mark.slow
def test_criterion_1_between_and_not_between_twins_give_sql_servers_truth(duo):
    ss = duo.session()
    for unit, strings in (("bytes", [None, "", "ß", "ss", "st", "Æsir", "aesir", "B ", "a-b"]),
                          ("utf16_units", [None, "", "ab", "AB ", "a b", "b", "Zeta", "10", "9"])):
        rows = list(itertools.product(strings, repeat=3))
        test = f"v0 COLLATE {ORDERED} BETWEEN v1 AND v2"
        expected = truths(duo, unit, rows, [test, f"v0 COLLATE {ORDERED} NOT BETWEEN v1 AND v2"])
        actual = []
        for a, low, high in rows:
            got = ss.twin.between(a, low, high, collation=ORDERED, unit=unit)
            actual.append([got, ss.twin.not_(got)])
        differences(rows, expected, actual)


@pytest.mark.slow
@pytest.mark.parametrize("collation", ["SQL_Latin1_General_CP1_CI_AS", "Latin1_General_CS_AS", "Latin1_General_BIN2"])
def test_criterion_1_in_and_not_in_twins_give_sql_servers_truth(duo, collation):
    ss = duo.session()
    beyond = ["Łódź", "łódź "] if collation in BINARY_COLLATIONS else ["Ÿ", "ÿ "]
    for unit, strings in (("bytes", [None, "Straße", "STRASSE", "strasse ", "æ", "AE"]),
                          ("utf16_units", [None, *beyond, "ab", "AB", "Ab  "])):
        rows = list(itertools.product(strings, repeat=4))
        expected = truths(duo, unit, rows, [f"v0 COLLATE {collation} IN (v1, v2, v3)",
                                            f"v0 COLLATE {collation} NOT IN (v1, v2, v3)"])
        actual = []
        for value, *items in rows:
            got = ss.twin.in_list(value, *items, collation=collation, unit=unit)
            actual.append([got, ss.twin.not_(got)])
        differences(rows, expected, actual)


@pytest.mark.slow
@pytest.mark.parametrize("call", [
    lambda t: t.compare("<", "é", "e", collation=ORDERED, unit="utf16_units"),
    lambda t: t.compare(">=", "ab", "a-b", collation=ORDERED, unit="utf16_units"),
    lambda t: t.compare("<=", "Ωmega", "zeta", collation=ORDERED, unit="utf16_units"),
    lambda t: t.compare(">", "x.", "x", collation=ORDERED, unit="utf16_units"),
    lambda t: t.between("abc", "ab", "straße", collation=ORDERED, unit="utf16_units"),
    lambda t: t.between("a_b", "a", "b", collation=ORDERED, unit="utf16_units"),
], ids=["accented letter", "hyphen", "greek", "full stop", "between bound", "between value"])
def test_criterion_1_ordering_nvarchar_beyond_ascii_letters_digits_and_space_raises_never_answers(duo, call):
    with pytest.raises(lib.UnsupportedCollation):
        call(duo.session().twin)


UNCOVERED = [("日", "日"), ("Ωmega", "Ω"), ("abcŁ", "Ł"), ("ab\u2010cd", "\u2010"), ("café Ā", "Ā"), ("x\u0400 ", "\u0400"),
             ("ſ", "ſ")]
NO_ENTRY = "the equality table has no entry for the character"


def message(collation: str, char: str) -> str:
    return re.escape(f"Collation {collation}, unit utf16_units: {NO_ENTRY} {char}")


@pytest.mark.parametrize("collation", FOLD_COLLATIONS)
@pytest.mark.parametrize("op", ["=", "<>"])
def test_c3_47b_an_equality_twin_raises_on_a_character_beyond_code_page_1252_whatever_the_other_operand_is(collation, op):
    twin = Twins
    for text, char in UNCOVERED:
        for other in ("abc", "", None, text, "日", text + " "):
            # with two uncovered operands the message names either one's character
            named = message(collation, char)
            if other == "日":
                named = f"(?:{named}|{message(collation, other)})"
            with pytest.raises(lib.UnsupportedCollation, match=named):
                twin.compare(op, text, other, collation=collation, unit="utf16_units")
            with pytest.raises(lib.UnsupportedCollation, match=named):
                twin.compare(op, other, text, collation=collation, unit="utf16_units")
    # a supplementary character: the collation is named
    with pytest.raises(lib.UnsupportedCollation, match=re.escape(f"Collation {collation}, unit utf16_units: {NO_ENTRY}")):
        twin.compare(op, "a\U0001f600", None, collation=collation, unit="utf16_units")
    with pytest.raises(lib.UnsupportedCollation, match=re.escape(f"Collation {collation}, unit utf16_units: {NO_ENTRY}")):
        twin.compare(op, "x", "\U0001f600", collation=collation, unit="utf16_units")
    # characters at the edge of the covered set
    for edge in ("\u0080", "\u008e", "\u009e", "\u009f", "\u0100"):
        with pytest.raises(lib.UnsupportedCollation, match=re.escape(f"Collation {collation}, unit utf16_units: {NO_ENTRY}")):
            twin.compare(op, "a" + edge, "a", collation=collation, unit="utf16_units")


@pytest.mark.parametrize("collation", FOLD_COLLATIONS)
def test_c3_47b_in_list_twin_raises_when_the_value_or_any_item_has_a_character_beyond_code_page_1252(collation):
    twin = Twins
    kw = {"collation": collation, "unit": "utf16_units"}
    for text, char in UNCOVERED:
        for items in (("abc",), ("abc", None), (None,), ("x", "y", "z")):
            with pytest.raises(lib.UnsupportedCollation, match=message(collation, char)):
                twin.in_list(text, *items, **kw)
        for items in ((text,), ("abc", text), (None, text), ("x", "y", text)):
            with pytest.raises(lib.UnsupportedCollation, match=message(collation, char)):
                twin.in_list("abc", *items, **kw)
            with pytest.raises(lib.UnsupportedCollation, match=message(collation, char)):
                twin.in_list(None, *items, **kw)
        # the twin compares the value with every item, so an item after a match is checked too
        with pytest.raises(lib.UnsupportedCollation, match=message(collation, char)):
            twin.in_list("abc", "ABC", text, **kw)


@pytest.mark.parametrize("collation, unit", [(c, u) for c in BINARY_COLLATIONS for u in ("bytes", "utf16_units")]
                         + [(c, "bytes") for c in FOLD_COLLATIONS])
def test_c3_47b_no_character_raises_under_a_binary_collation_or_for_unit_bytes(collation, unit):
    twin = Twins
    for text, _ in UNCOVERED:
        assert twin.compare("=", text, text, collation=collation, unit=unit) is True
        assert twin.compare("<>", text, text, collation=collation, unit=unit) is False
        assert twin.compare("=", text, text + "x", collation=collation, unit=unit) is False
        assert twin.compare("=", text, text + "  ", collation=collation, unit=unit) is True
        assert twin.compare("=", text, None, collation=collation, unit=unit) is None
        assert twin.compare("<>", None, text, collation=collation, unit=unit) is None
        assert twin.in_list("abc", text, text + "x", collation=collation, unit=unit) is False
        assert twin.in_list(text, "q", text, collation=collation, unit=unit) is True


def test_c3_47b_ordering_twins_are_unchanged_by_the_equality_check():
    twin = Twins
    # unknown comes first for ordering: a NULL operand is not looked into
    assert twin.compare("<", None, "日", collation=ORDERED, unit="utf16_units") is None
    assert twin.compare(">=", "日", None, collation=ORDERED, unit="utf16_units") is None
    # and a character beyond the ordering table raises the ordering message, not the equality one
    with pytest.raises(lib.UnsupportedCollation, match="the ordering table has no weight for the character"):
        twin.compare("<", "ab", "a日", collation=ORDERED, unit="utf16_units")


# ---------------------------------------------------------------- 1: procedures compare strings as SQL Server does

STRING_CONDITIONS = [
    "@a = @b", "@a <> @b", "@a < @b", "@a <= @b", "@a > @b", "@a >= @b", "@a = @v", "@a > 'm'", "'abc' = @a",
    "@a BETWEEN @b AND 'zz'", "@a NOT BETWEEN 'b' AND @b", "@a IN (@b, 'STRASSE', @v)", "@a NOT IN (@b, 'x')",
    "@n = @m", "@n < @m", "@n >= N'b'", "@n BETWEEN @w AND @m", "@n IN (@m, N'ZETA')", "@n NOT IN (@m, @w)",
]
STRINGS = ("CREATE PROCEDURE sales.uspStrings @a varchar(10), @b varchar(10), @n nvarchar(10), @m nvarchar(10) AS BEGIN\n"
           "DECLARE @r int = 0, @v varchar(10) = 'Æsir', @w nvarchar(10) = N'b';\n"
           + encoded(STRING_CONDITIONS) + "\nRETURN @r;\nEND")
STRING_PARAMETERS = [text_parameter("@a", "varchar", 10), text_parameter("@b", "varchar", 10),
                     text_parameter("@n", "nvarchar", 10), text_parameter("@m", "nvarchar", 10)]
# (a, b, n, m): the nvarchar values keep to ASCII letters, digits and space, which nvarchar ordering covers.
STRING_ARGUMENTS = [("straße", "STRASSE", "abc", "ABC "), ("Æsir", "aesir", "Zeta", "zeta"), (None, "x", None, "a1"),
                    ("café ", "CAFÉ", "a b", "ab"), ("abc", "abd", "10", "9"), ("ss", "ß", "", " "), ("_a", "-a", "B", "a"),
                    ("zz ", None, "b", None), ("ABC", "abc", "ZETA", "Zeta"), ("STRASSE", "Æsir", "b ", "B")]


@pytest.mark.slow
def test_criterion_1_a_procedure_comparing_string_parameters_variables_and_literals_gives_sql_servers_outcome(
        corpus_snapshot, duo):
    generated, function = procedure(corpus_snapshot, STRINGS, STRING_PARAMETERS, name="uspStrings")
    assert generated.file.manual_items == [], [m.reason for m in generated.file.manual_items]
    created(duo, STRINGS)

    for values in STRING_ARGUMENTS:
        arguments = dict(zip("abnm", values))
        assert on_target(duo, function, arguments) == called(duo, "uspStrings", arguments), values


@pytest.mark.slow
def test_criterion_1_a_procedure_ordering_nvarchar_beyond_ascii_letters_digits_and_space_raises(corpus_snapshot, duo):
    _, function = procedure(corpus_snapshot, STRINGS, STRING_PARAMETERS, name="uspStrings")

    with pytest.raises(lib.UnsupportedCollation):
        function(duo.session(), a="x", b="y", n="é", m="e")


# ---------------------------------------------------------------- 2: a case that is not exact is manual work

NOT_EXACT = [
    ("= under a collation without exact equality", "IF @a COLLATE Latin1_General_100_CI_AS = 'x' RETURN 1;",
     "Latin1_General_100_CI_AS", "RetailSample"),
    ("< under an equality-only collation", "IF @a COLLATE Latin1_General_CS_AS < 'm' RETURN 1;", "Latin1_General_CS_AS",
     "RetailSample"),
    ("BETWEEN under a binary collation", "IF @n COLLATE Latin1_General_BIN2 BETWEEN N'a' AND N'm' RETURN 1;",
     "Latin1_General_BIN2", "RetailSample"),
    ("IN accent-insensitive", "IF @a COLLATE Latin1_General_CI_AI IN ('a', 'b') RETURN 1;", "Latin1_General_CI_AI",
     "RetailSample"),
    ("NOT IN case-sensitive nvarchar", "IF @n COLLATE Latin1_General_100_CS_AS NOT IN (N'a', @n) RETURN 1;",
     "Latin1_General_100_CS_AS", "RetailSample"),
    ("= under the database's collation", "IF @a = 'x' RETURN 1;", "Latin1_General_100_CI_AS", "WideWorldImporters"),
    ("a parameter ordered against a case-sensitive column",
     "SELECT p.ProductId FROM ref.Product AS p WHERE p.Sku > @a;", "Latin1_General_CS_AS", "RetailSample"),
]


@pytest.mark.parametrize("body, collation, database", [c[1:] for c in NOT_EXACT], ids=[c[0] for c in NOT_EXACT])
def test_criterion_2_a_comparison_that_is_not_exact_is_manual_work_naming_the_collation(corpus_snapshot, body, collation,
                                                                                         database):
    schema = {"RetailSample": "sales", "WideWorldImporters": "Warehouse"}[database]
    sql = f"CREATE PROCEDURE {schema}.uspTest @a varchar(10), @n nvarchar(10) AS BEGIN\n{body}\nRETURN 0;\nEND"
    file = generate_text(corpus_snapshot, sql, kind="procedure", name="uspTest", schema=schema, database=database,
                         parameters=[text_parameter("@a", "varchar", 10), text_parameter("@n", "nvarchar", 10)])

    assert file.layer1.passed, file.layer1.failures
    items = file.file.manual_items
    # the Vietnamese collations ticket covers these two of the cases' collations
    ticket = "#264" if collation in ("Latin1_General_CI_AS", "Latin1_General_100_CI_AS") else "#89"
    waiting = [m for m in items if m.waits_for == (ticket,)]
    assert waiting, [(m.reason, m.waits_for) for m in items]
    assert all(collation.lower() in m.reason.lower() for m in waiting), [m.reason for m in waiting]
    assert not any(TICKET.search(m.reason) for m in items), [m.reason for m in items]
    assert file.file.fails_when_called


# ---------------------------------------------------------------- 3: a bounded string parameter holds what SQL Server holds

CUT = ("CREATE PROCEDURE sales.uspCut @v varchar(3), @c char(5), @n nvarchar(3), @nc nchar(4), @d char(4) = 'xy', "
       "@e varchar(2) = 'abcdef', @rv varchar(3) OUTPUT, @rc char(5) OUTPUT, @rn nvarchar(3) OUTPUT, "
       "@rnc nchar(4) OUTPUT, @rd char(4) OUTPUT, @re varchar(2) OUTPUT AS BEGIN\n"
       "SET @rv = @v;\nSET @rc = @c;\nSET @rn = @n;\nSET @rnc = @nc;\nSET @rd = @d;\nSET @re = @e;\nEND")
CUT_TYPES = {"rv": ("varchar", 3), "rc": ("char", 5), "rn": ("nvarchar", 3), "rnc": ("nchar", 4), "rd": ("char", 4),
             "re": ("varchar", 2)}
CUT_PARAMETERS = ([text_parameter("@v", "varchar", 3), text_parameter("@c", "char", 5), text_parameter("@n", "nvarchar", 3),
                   text_parameter("@nc", "nchar", 4), text_parameter("@d", "char", 4), text_parameter("@e", "varchar", 2)]
                  + [text_parameter(f"@{n}", t, k, direction="output") for n, (t, k) in CUT_TYPES.items()])
CUT_ARGUMENTS = [
    {"v": "abcdef", "c": "ab", "n": "Zürich", "nc": "ab"},
    {"v": "café!", "c": "abcdefg", "n": "😀ab", "nc": "abcdef", "d": "longer", "e": "z"},
    {"v": None, "c": None, "n": None, "nc": None, "d": None, "e": None},
    {"v": "€", "c": "", "n": "Ωmega", "nc": "Łódź!", "d": lib.DEFAULT},
    {"v": "ab ", "c": "a  b  c", "n": "a  ", "nc": " ", "e": lib.DEFAULT},
]


@pytest.mark.slow
def test_criterion_3_a_bounded_string_parameter_is_cut_and_padded_as_sql_server_does_defaults_included(corpus_snapshot, duo):
    generated, function = procedure(corpus_snapshot, CUT, CUT_PARAMETERS, name="uspCut")
    assert generated.file.manual_items == [], [m.reason for m in generated.file.manual_items]
    created(duo, CUT)
    outputs = {n: f"{t}({k})" for n, (t, k) in CUT_TYPES.items()}

    for given in CUT_ARGUMENTS:
        arguments = {**given, **dict.fromkeys(outputs)}
        expected = called(duo, "uspCut", {n: v for n, v in arguments.items() if v is not lib.DEFAULT}, outputs)
        assert on_target(duo, function, arguments, outputs) == expected, given


@pytest.mark.slow
@pytest.mark.parametrize("given", [{"v": "Łx"}, {"c": "ő"}, {"v": "ok", "c": "a‐b"}], ids=repr)
def test_257_c3_a_character_outside_code_page_1252_is_converted_as_sql_server_does_never_refused(corpus_snapshot, duo, given):
    _, function = procedure(corpus_snapshot, CUT, CUT_PARAMETERS, name="uspCut")
    created(duo, CUT)
    outputs = {n: f"{t}({k})" for n, (t, k) in CUT_TYPES.items()}
    arguments = {"v": "a", "c": "b", "n": "c", "nc": "d", **given, **dict.fromkeys(outputs)}

    assert on_target(duo, function, arguments, outputs) == called(duo, "uspCut", arguments, outputs)


# ---------------------------------------------------------------- 4: uniqueidentifier values

def guid_typed(value) -> str:
    return "CAST(NULL AS uniqueidentifier)" if value is None else f"CAST('{value}' AS uniqueidentifier)"


@pytest.mark.slow
def test_criterion_4_the_guid_twin_gives_sql_servers_truth_for_each_comparison(duo):
    ss = duo.session()
    sample = [g for g in guid_sample() if g is not None][:22]
    values = [None] + sample + [sample[0].lower(), sample[3].lower(), sample[5].upper()]
    rows = list(itertools.product(values, repeat=2))

    expected = truths(duo, "bytes", rows, [f"v0 {op} v1" for op in OPS], typed=guid_typed)
    actual = [[ss.twin.guid_compare(op, a, b) for op in OPS] for a, b in rows]

    differences(rows, expected, actual)


def _guid(position: int, value: int = 0xFF) -> str:
    raw = [0] * 16
    raw[position] = value
    return guid_text(raw)


GUID_CONDITIONS = ["@g = @h", "@g <> @h", "@g < @h", "@g <= @h", "@g > @h", "@g >= @h", "@g BETWEEN @h AND @k",
                   "@g NOT BETWEEN @h AND @k", "@g IN (@h, @k)", "@g NOT IN (@h, @k)"]
GUIDS = ("CREATE PROCEDURE sales.uspGuids @g uniqueidentifier, @h uniqueidentifier, @k uniqueidentifier AS BEGIN\n"
         "DECLARE @r int = 0;\n" + encoded(GUID_CONDITIONS) + "\nRETURN @r;\nEND")
# Text order is not SQL Server's byte order for these, and one value appears in both cases.
GUID_ARGUMENTS = [(_guid(15), _guid(0), _guid(10)), (_guid(0).lower(), _guid(0), None), (_guid(7), _guid(8), _guid(5)),
                  (None, _guid(1), _guid(2)), (_guid(3, 0x01), _guid(3), _guid(15)), (_guid(9).lower(), _guid(10), _guid(9)),
                  (_guid(10), _guid(9).lower(), _guid(15).lower()), (_guid(4), None, _guid(4).lower())]


@pytest.mark.slow
def test_criterion_4_a_procedure_comparing_uniqueidentifier_parameters_gives_sql_servers_outcome(corpus_snapshot, duo):
    generated, function = procedure(corpus_snapshot, GUIDS, [guid_parameter(p) for p in ("@g", "@h", "@k")],
                                    name="uspGuids")
    assert generated.file.manual_items == [], [m.reason for m in generated.file.manual_items]
    created(duo, GUIDS)

    for values in GUID_ARGUMENTS:
        arguments = dict(zip("ghk", values))
        assert on_target(duo, function, arguments) == called(duo, "uspGuids", arguments), values


# ---------------------------------------------------------------- 6: a string parameter or variable read in a query

FIND_PARAMETERS = [text_parameter("@code", "varchar", 10), text_parameter("@name", "nvarchar", 100),
                   text_parameter("@region", "char", 5), text_parameter("@email", "varchar", -1),
                   text_parameter("@short", "varchar", 3)]
FIND_ARGUMENTS = [
    {"code": "STRASSE", "name": "aesir", "region": "EMEA", "email": "A@x", "short": "cafe-long"},
    {"code": "cafe ", "name": "thor", "region": "apac ", "email": None, "short": "t"},
    {"code": None, "name": None, "region": None, "email": "", "short": None},
    {"code": "Æsir", "name": "Zeta", "region": "am", "email": "ae@X", "short": "zzzz"},
]
# (query, rows of ref.Customer, compares the parameter with a column, keeps SQL Server's order)
FINDS = {
    "WHERE = on varchar": ("SELECT c.CustomerId FROM ref.Customer AS c WHERE c.CustomerCode = @code", "customers", True, False),
    "WHERE IN on nvarchar and <> on an unlimited varchar":
        ("SELECT c.CustomerId FROM ref.Customer AS c WHERE c.Name IN (@name, N'ABC') OR c.Email <> @email",
         "customers", True, False),
    "WHERE = on char": ("SELECT c.CustomerId FROM ref.Customer AS c WHERE c.Region = @region", "customers", True, False),
    "select list": ("SELECT c.CustomerId, @short AS S, @region AS R, @name AS N, @email AS E FROM ref.Customer AS c "
                    "WHERE c.CustomerId < 4", "customers", False, False),
    "WHERE BETWEEN on varchar": ("SELECT c.CustomerId FROM ref.Customer AS c WHERE c.CustomerCode BETWEEN @short AND @code",
                                 "ordered", True, False),
    "WHERE >= on nvarchar": ("SELECT c.CustomerId FROM ref.Customer AS c WHERE c.Name >= @name", "ordered", True, False),
    "ORDER BY": ("SELECT c.CustomerId FROM ref.Customer AS c "
                 "ORDER BY CASE WHEN c.CustomerCode = @code THEN 0 ELSE 1 END, c.CustomerId", "customers", True, True),
}


@pytest.mark.slow
@pytest.mark.parametrize("case", sorted(FINDS))
def test_criterion_6_a_string_parameter_read_in_a_query_gives_sql_servers_rows(corpus_snapshot, duo, case):
    query, rows, compared, ordered = FINDS[case]
    sql = ("CREATE PROCEDURE sales.uspFind @code varchar(10), @name nvarchar(100), @region char(5), @email varchar(max), "
           f"@short varchar(3) AS BEGIN\n{query};\nEND")
    generated, function = procedure(corpus_snapshot, sql, FIND_PARAMETERS, name="uspFind")
    assert generated.file.manual_items == [], [m.reason for m in generated.file.manual_items]
    if compared:
        assert "ss.columns." in generated.text, generated.text
    frames = customers(duo, ORDERED_ROWS) if rows == "ordered" else customers(duo)
    created(duo, sql)
    tables = {n: frames[n.split(".")[-1].strip("`")] for n in READ.findall(generated.text)}

    for arguments in FIND_ARGUMENTS:
        passed = ", ".join(f"@{n} = {sql_literal(v)}" for n, v in arguments.items())
        expected = [tuple(r.values()) for r in duo.tsql(f"EXEC {{s}}.uspFind {passed}")]
        ss = duo.session()
        ss.spark = Tables(ss.spark, tables)
        [frame] = function(ss, **arguments).result_sets
        actual = [tuple(r) for r in frame.collect()]
        if not ordered:
            expected, actual = sorted(expected, key=repr), sorted(actual, key=repr)
        assert actual == expected, arguments


@pytest.mark.slow
def test_criterion_6_a_batch_reads_its_string_variables_in_a_query_as_sql_server_does(corpus_snapshot, duo):
    batches = ["DECLARE @c varchar(10) = 'CAFE';\nSELECT c.CustomerId FROM ref.Customer AS c WHERE c.CustomerCode = @c;",
               "DECLARE @n nvarchar(max) = N'STRASSE';\nSELECT c.CustomerId, @n AS N FROM ref.Customer AS c "
               "WHERE c.Name <> @n;"]
    generated = generate_text(corpus_snapshot, "\nGO\n".join(batches), kind="query_batch", name="load")
    assert generated.layer1.passed, generated.layer1.failures
    assert generated.file.manual_items == [], [m.reason for m in generated.file.manual_items]
    assert "ss.columns." in generated.text, generated.text
    namespace: dict = {}
    exec(compile(generated.text, "load.py", "exec"), namespace)
    frames = customers(duo)
    tables = {n: frames[n.split(".")[-1].strip("`")] for n in READ.findall(generated.text)}

    for batch, function in zip(batches, namespace["BATCHES"]):
        expected = sorted((tuple(r.values()) for r in duo.tsql(batch.replace("ref.", "{s}."))), key=repr)
        ss = duo.session()
        ss.spark = Tables(ss.spark, tables)
        [frame] = function(ss).result_sets
        assert sorted((tuple(r) for r in frame.collect()), key=repr) == expected, batch


LOG = ("CREATE PROCEDURE sales.uspLog @who nvarchar(128), @msg nvarchar(10), @gone nvarchar(4000) AS BEGIN\n"
       "INSERT audit.ErrorLog (ProcName, ErrorNumber, ErrorMessage) VALUES (@who, 1, @msg), (N'uspB', 2, N'Two'), "
       "(N'USPA', 3, N'three');\n"
       "UPDATE audit.ErrorLog SET ErrorNumber = ErrorNumber + 10 WHERE ProcName = @who;\n"
       "DELETE audit.ErrorLog WHERE ErrorMessage = @gone;\nEND")


@pytest.mark.slow
@pytest.mark.parametrize("arguments", [{"who": "uspA", "msg": "a message longer than ten", "gone": "TWO "},
                                       {"who": "USPa", "msg": "short", "gone": "nothing"}], ids=repr)
def test_criterion_6_string_parameters_in_a_writes_values_and_conditions_give_sql_servers_rows(corpus_snapshot, duo,
                                                                                                arguments):
    world(duo)
    parameters = [text_parameter("@who", "nvarchar", 128), text_parameter("@msg", "nvarchar", 10),
                  text_parameter("@gone", "nvarchar", 4000)]
    generated, function = generated_procedure(corpus_snapshot, duo, LOG, parameters, name="uspLog")
    assert generated.file.manual_items == [], [m.reason for m in generated.file.manual_items]
    assert "ss.columns." in generated.text, generated.text
    duo.tsql(server(LOG).replace("sales.", "{s}."))
    passed = ", ".join(f"@{n} = {sql_literal(v)}" for n, v in arguments.items())
    duo.tsql(f"EXEC {{s}}.uspLog {passed}")

    function(duo.session(), **arguments)

    duo.assert_same("ErrorLog", ["ErrorLogId", "ProcName", "ErrorNumber", "ErrorMessage"])


# ---------------------------------------------------------------- 7: a store into char(n) or nchar(n) pads, even at equal length

PADDING_STORES = {
    "varchar(5) parameter into a char(5) variable": "DECLARE @c char(5);\nSET @c = @v;",
    "varchar(5) parameter into a char(5) variable as it is declared": "DECLARE @c char(5) = @v;",
    "nvarchar(4) parameter into an nchar(4) output parameter": "SET @rn = @n;",
    "varchar(5) parameter into a char(5) column": "INSERT ref.Customer (CustomerCode, Name, Region) VALUES ('zz', N'z', @v);",
}


@pytest.mark.parametrize("statement", list(PADDING_STORES.values()), ids=list(PADDING_STORES))
def test_criterion_7_a_store_of_a_variable_length_string_into_char_or_nchar_is_manual_work_never_unpadded(
        corpus_snapshot, statement):
    sql = ("CREATE PROCEDURE sales.uspPad @v varchar(5), @n nvarchar(4), @rn nchar(4) OUTPUT AS BEGIN\n"
           f"{statement}\nRETURN 0;\nEND")
    file = generate_text(corpus_snapshot, sql, kind="procedure", name="uspPad",
                         parameters=[text_parameter("@v", "varchar", 5), text_parameter("@n", "nvarchar", 4),
                                     text_parameter("@rn", "nchar", 4, direction="output")])

    assert file.layer1.passed, file.layer1.failures
    assert file.file.fails_when_called
    waiting = [m for m in file.file.manual_items if m.waits_for == ("#47",)]
    assert waiting, [(m.reason, m.waits_for) for m in file.file.manual_items]
    assert not any(TICKET.search(m.reason) for m in file.file.manual_items)


def test_criterion_7_a_store_between_fixed_length_strings_of_the_same_length_is_still_generated(corpus_snapshot):
    sql = ("CREATE PROCEDURE sales.uspPad @c char(5), @nc nchar(4), @rc char(5) OUTPUT, @rn nchar(4) OUTPUT AS BEGIN\n"
           "SET @rc = @c;\nSET @rn = @nc;\nRETURN 0;\nEND")
    file = generate_text(corpus_snapshot, sql, kind="procedure", name="uspPad",
                         parameters=[text_parameter("@c", "char", 5), text_parameter("@nc", "nchar", 4),
                                     text_parameter("@rc", "char", 5, direction="output"),
                                     text_parameter("@rn", "nchar", 4, direction="output")])

    assert file.layer1.passed, file.layer1.failures
    assert not any("length" in m.reason for m in file.file.manual_items), [m.reason for m in file.file.manual_items]


FILLING_LITERALS = {
    "one letter into a char(1) variable as it is declared": "DECLARE @f char(1) = 'Y';",
    "five letters into a char(5) variable": "DECLARE @c char(5);\nSET @c = 'NORTH';",
    "two letters into an nchar(2) variable": "DECLARE @n nchar(2);\nSET @n = N'ab';",
    "five letters into a char(5) column": "INSERT ref.Customer (CustomerCode, Name, Region) VALUES ('zz', N'z', 'NORTH');",
}


@pytest.mark.parametrize("statement", list(FILLING_LITERALS.values()), ids=list(FILLING_LITERALS))
def test_a_literal_that_fills_a_char_or_nchar_exactly_needs_no_padding_and_is_generated(corpus_snapshot, statement):
    sql = f"CREATE PROCEDURE sales.uspPad AS BEGIN\n{statement}\nRETURN 0;\nEND"
    file = generate_text(corpus_snapshot, sql, kind="procedure", name="uspPad", parameters=[])

    assert file.layer1.passed, file.layer1.failures
    assert not [m for m in file.file.manual_items if m.waits_for == ("#47",)], [m.reason for m in file.file.manual_items]


def mixed(statement: str) -> str:
    return ("CREATE PROCEDURE sales.uspMix @a char(3), @b nchar(5), @c char(5), @d char(5), @v varchar(5), @i int,\n"
            "    @r3 char(3) OUTPUT, @r5 char(5) OUTPUT, @rn nchar(5) OUTPUT, @rv varchar(9) OUTPUT AS BEGIN\n"
            f"{statement}\nRETURN 0;\nEND")


MIXED_PARAMETERS = ([text_parameter("@a", "char", 3), text_parameter("@b", "nchar", 5), text_parameter("@c", "char", 5),
                     text_parameter("@d", "char", 5), text_parameter("@v", "varchar", 5), parameter("@i")]
                    + [text_parameter(f"@{n}", t, k, direction="output")
                       for n, t, k in (("r3", "char", 3), ("r5", "char", 5), ("rn", "nchar", 5), ("rv", "varchar", 9))])
# Each result is a char or nchar in SQL Server, which pads an operand the generated code would pass on as it is.
UNPADDED = {
    "COALESCE of a char(3) and an nchar(5)": "SET @rn = COALESCE(@a, @b);",
    "COALESCE of a varchar(5) and an nchar(5)": "SET @rn = COALESCE(@v, @b);",
    "COALESCE of a char(3) and a char(5)": "SET @r5 = COALESCE(@a, @c);",
}
PADDED_ALREADY = {
    "COALESCE of two char(5)": "SET @r5 = COALESCE(@c, @d);",
    "COALESCE with NULL first": "SET @r5 = COALESCE(NULL, @c);",
    "COALESCE whose result is a varchar": "SET @rv = COALESCE(@a, @v);",
}


@pytest.mark.parametrize("statement", list(UNPADDED.values()), ids=list(UNPADDED))
def test_a_char_or_nchar_result_that_would_pad_an_operand_is_manual_work(corpus_snapshot, statement):
    file = generate_text(corpus_snapshot, mixed(statement), kind="procedure", name="uspMix", parameters=MIXED_PARAMETERS)

    assert file.layer1.passed, file.layer1.failures
    assert file.file.fails_when_called
    waiting = [m for m in file.file.manual_items if m.waits_for == ("#47",)]
    assert waiting, [(m.reason, m.waits_for) for m in file.file.manual_items]
    assert not any(TICKET.search(m.reason) for m in file.file.manual_items)


@pytest.mark.parametrize("statement", list(PADDED_ALREADY.values()), ids=list(PADDED_ALREADY))
def test_a_result_whose_operands_need_no_padding_is_generated(corpus_snapshot, statement):
    file = generate_text(corpus_snapshot, mixed(statement), kind="procedure", name="uspMix", parameters=MIXED_PARAMETERS)

    assert file.layer1.passed, file.layer1.failures
    assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]


UNPADDED_COLUMNS = {
    "ISNULL of a char(5) with a shorter literal": "ISNULL(c.Region, 'x')",
    "ISNULL of a char(5) with a varchar column": "ISNULL(c.Region, c.CustomerCode)",
    "CASE over a char(5) and a shorter literal cast to char(3)":
        "CASE WHEN c.CustomerId = 1 THEN c.Region ELSE CAST('q' AS char(3)) END",
    "COALESCE of a varchar column and an nchar": "COALESCE(c.CustomerCode, CAST('q' AS nchar(20)))",
}
PADDED_COLUMNS = {
    "CASE whose result is a varchar": "CASE WHEN c.CustomerId = 1 THEN c.Region ELSE c.CustomerCode END",
    "CASE over literals": "CASE WHEN c.CustomerId = 1 THEN 'Yes' ELSE 'No' END",
}


def selected(corpus_snapshot, expression: str):
    file = generate_text(corpus_snapshot, f"CREATE VIEW sales.vTest AS SELECT {expression} AS V FROM ref.Customer AS c")
    assert file.layer1.passed, file.layer1.failures
    return file


@pytest.mark.parametrize("expression", list(UNPADDED_COLUMNS.values()), ids=list(UNPADDED_COLUMNS))
def test_a_char_or_nchar_column_result_that_would_pad_an_operand_is_manual_work(corpus_snapshot, expression):
    file = selected(corpus_snapshot, expression)

    waiting = [m for m in file.file.manual_items if "#47" in m.waits_for]
    assert waiting, [(m.reason, m.waits_for) for m in file.file.manual_items]
    assert not any(TICKET.search(m.reason) for m in file.file.manual_items)


@pytest.mark.parametrize("expression", list(PADDED_COLUMNS.values()), ids=list(PADDED_COLUMNS))
def test_a_column_result_whose_operands_need_no_padding_is_generated(corpus_snapshot, expression):
    file = selected(corpus_snapshot, expression)

    assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]


UTF8 = "Latin1_General_100_CI_AS_SC_UTF8"


def under_utf8(snapshot, database: str = "RetailSample"):
    """The snapshot with the database's collation a UTF-8 one, under which varchar(n) holds n bytes of UTF-8."""
    objects = [dataclasses.replace(o, facts=tuple(dataclasses.replace(f, value=UTF8) if f.name == "collation" else f
                                                  for f in o.facts)) if o.identity == database else o
               for o in snapshot.objects]
    return Snapshot.of("test", objects)


def test_a_varchar_parameter_under_a_utf8_collation_is_manual_work_never_cut_by_characters(corpus_snapshot):
    sql = "CREATE PROCEDURE sales.uspWide @v varchar(3), @rv varchar(3) OUTPUT AS BEGIN\nSET @rv = @v;\nEND"
    file = generate_text(under_utf8(corpus_snapshot), sql, kind="procedure", name="uspWide",
                         parameters=[text_parameter("@v", "varchar", 3),
                                     text_parameter("@rv", "varchar", 3, direction="output")])

    assert file.layer1.passed, file.layer1.failures
    assert file.file.fails_when_called
    waiting = [m for m in file.file.manual_items if m.waits_for == ("#89",)]
    assert waiting, [(m.reason, m.waits_for) for m in file.file.manual_items]
    assert all(UTF8.lower() in m.reason.lower() for m in waiting), [m.reason for m in waiting]


def test_nvarchar_and_varchar_max_parameters_under_a_utf8_collation_are_generated_and_not_held_to_code_page_1252(
        corpus_snapshot):
    sql = ("CREATE PROCEDURE sales.uspWide @n nvarchar(3), @m varchar(max), @rn nvarchar(3) OUTPUT AS BEGIN\n"
           "SET @rn = @n;\nEND")
    file = generate_text(under_utf8(corpus_snapshot), sql, kind="procedure", name="uspWide",
                         parameters=[text_parameter("@n", "nvarchar", 3), text_parameter("@m", "varchar", -1),
                                     text_parameter("@rn", "nvarchar", 3, direction="output")])

    assert file.layer1.passed, file.layer1.failures
    assert file.file.manual_items == [], [m.reason for m in file.file.manual_items]
    assert "to_string(n," in file.text and "to_string(m," not in file.text
