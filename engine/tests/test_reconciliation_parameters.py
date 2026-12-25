"""Reconciliation of a procedure that has parameters: the inputs drawn for them, OUTPUT parameters compared, and small
procedures of the tests' own run on both sides, with broken copies of their generated code."""
import datetime
import os
import re

import pytest

import procedure_reconciliation_helpers as helpers
from conftest import RUN, sa_connection, sandbox_server
from migrt.core.ir import VType
from migrt.core.testing import comparison, generator
from migrt.core.testing.inputs import CatalogSlice, ColumnSpec, TableSpec, TestInput
from migrt.core.testing.observation import Observation
from test_reconciliation_procedures import PASSING, statuses, verify_broken

slow = pytest.mark.slow

INT = VType.of("integer", bits=32, signed=True)
SMALLINT = VType.of("integer", bits=16, signed=True)
DECIMAL = VType.of("decimal", precision=8, scale=2)
DATE = VType.of("date")
GUID = VType.of("guid")


def string(length):
    return VType.of("string", length=length, unit="utf16_units", fixed=False,
                    collation="SQL_Latin1_General_CP1_CI_AS", origin="column")


def parameter(name, type_, has_default=False, output=False, **more):
    from migrt.core.testing.inputs import ParameterSpec

    return ParameterSpec(name, type_, has_default=has_default, output=output, **more)


def accept_all(table, rows):
    return [set() for _ in rows]


# ---------------------------------------------------------------- criterion 2: the inputs, drawn blind

# Two int columns whose values cannot be mistaken for each other or for a drawn number: identities far up.
FIRST_TABLE = TableSpec("Db.s.A", columns=(
    ColumnSpec("Id", INT, nullable=False, identity=(5_000_000, 1)),
    ColumnSpec("Price", DECIMAL, nullable=False),
    ColumnSpec("Label", string(20), nullable=False),
    ColumnSpec("Since", DATE, nullable=True)), keys=(("Id",),))
SECOND_TABLE = TableSpec("Db.s.B", columns=(ColumnSpec("Code", INT, nullable=False, identity=(9_000_000, 1)),),
                         keys=(("Code",),))
SLICE = CatalogSlice((FIRST_TABLE, SECOND_TABLE))
IDS = {str(v) for v in range(5_000_000, 5_000_050)}
CODES = {str(v) for v in range(9_000_000, 9_000_050)}


def mixed_parameters():
    return (parameter("@id", INT), parameter("@label", string(20), has_default=True), parameter("@price", DECIMAL),
            parameter("@since", DATE, has_default=True), parameter("@total", INT, output=True),
            parameter("@count", INT, has_default=True, output=True), parameter("@key", GUID),
            parameter("@strict", INT, nullable=False),
            parameter("@fallback", INT, has_default=True, nullable=False))


REQUIRED = {"@id", "@price", "@total", "@key", "@strict"}            # no default: always passed
NULLABLE = {"@id", "@label", "@price", "@since", "@total", "@count", "@key"}
NEVER_NULL = {"@strict", "@fallback"}
EVERY = NULLABLE | NEVER_NULL


def drawn(seed, case, parameters=None, role="visible"):
    return generator.generate(SLICE, seed, role=role, accept=accept_all, case=case,
                              parameters=mixed_parameters() if parameters is None else parameters).input.arguments


def assert_canonical(arguments):
    patterns = {"@id": r"-?\d+", "@total": r"-?\d+", "@count": r"-?\d+", "@strict": r"-?\d+", "@fallback": r"-?\d+",
                "@price": r"-?\d{1,6}\.\d{2}", "@since": r"\d{4}-\d{2}-\d{2}",
                "@key": r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"}
    for name, value in arguments.items():
        assert name in EVERY, arguments
        if value is None:
            continue
        if name == "@label":
            assert len(value) <= 20, value
        else:
            assert re.fullmatch(patterns[name], value), (name, value)
            if name == "@since":
                datetime.date.fromisoformat(value)


def test_c2_the_first_input_passes_every_parameter_a_value():
    for seed in range(40):
        arguments = drawn(seed, 0)
        assert set(arguments) == EVERY and None not in arguments.values(), (seed, arguments)
        assert_canonical(arguments)


def test_c2_the_second_input_leaves_out_every_parameter_with_a_default():
    for seed in range(40):
        arguments = drawn(seed, 1, role="holdout")
        assert set(arguments) == REQUIRED and None not in arguments.values(), (seed, arguments)
        assert_canonical(arguments)


def test_c2_the_third_input_passes_null_to_every_nullable_parameter():
    for seed in range(40):
        arguments = drawn(seed, 2)
        assert {n: arguments[n] for n in NULLABLE} == dict.fromkeys(NULLABLE), (seed, arguments)
        assert arguments["@strict"] is not None
        assert arguments.get("@fallback", "left out") is not None


@pytest.mark.parametrize("case", [3, 4, 7, None])
def test_c2_later_inputs_mix_left_out_null_and_values_per_parameter(case):
    seen = {name: set() for name in EVERY}
    together = set()
    for seed in range(200):
        arguments = drawn(seed, case)
        assert_canonical(arguments)
        assert REQUIRED <= set(arguments), arguments
        assert not any(name in arguments and arguments[name] is None for name in NEVER_NULL), arguments
        kinds = {name: "left out" if name not in arguments else "null" if arguments[name] is None else "value"
                 for name in EVERY}
        for name, kind in kinds.items():
            seen[name].add(kind)
        together.add(frozenset(kinds.values()))
    for name in ("@label", "@since", "@count"):
        assert seen[name] == {"left out", "null", "value"}, (name, seen[name])
    for name in ("@id", "@price", "@total", "@key"):
        assert seen[name] == {"null", "value"}, (name, seen[name])
    assert seen["@strict"] == {"value"} and seen["@fallback"] == {"left out", "value"}
    assert frozenset({"left out", "null", "value"}) in together             # not one choice for all of them


def test_c2_the_same_seed_and_position_give_the_same_input_and_it_is_written_and_read_back():
    def made(seed, case):
        return generator.generate(SLICE, seed, role="visible", accept=accept_all, case=case,
                                  parameters=mixed_parameters()).input

    for case in (0, 1, 2, 3, None):
        one = made(17, case)
        assert one.to_json() == made(17, case).to_json() and one.arguments == made(17, case).arguments
        again = TestInput.from_json(one.to_json())
        assert again == one and again.arguments == one.arguments            # NULL and left out survive
    assert len({tuple(sorted(made(seed, 0).arguments.items())) for seed in range(10)}) == 10
    assert TestInput(1, "visible", {}).arguments == {}


def taken(spec, column_values, seeds=60):
    """In how many of `seeds` first inputs the parameter's value is one of the column values given."""
    found = 0
    for seed in range(seeds):
        made = generator.generate(SLICE, seed, role="visible", accept=accept_all, case=0, parameters=(spec,)).input
        rows = {table: [dict(zip(t.columns, row)) for row in t.rows] for table, t in made.tables.items()}
        values = {row[column] for table, column in column_values for row in rows[table]}
        found += made.arguments[spec.name] in values
    return found


@pytest.mark.parametrize("name, type_, column", [
    ("@Price", DECIMAL, ("Db.s.A", "Price")),
    ("@Label", string(20), ("Db.s.A", "Label")),
    ("@Since", DATE, ("Db.s.A", "Since")),             # a nullable column: the first input still passes a value
])
def test_c2_a_value_is_often_one_of_the_column_named_like_the_parameter(name, type_, column):
    assert taken(parameter(name, type_), [column]) >= 12


def test_c2_the_column_named_like_the_parameter_comes_before_others_of_its_type():
    assert taken(parameter("@Code", INT), [("Db.s.B", "Code")]) >= 12
    assert taken(parameter("@Code", INT), [("Db.s.A", "Id")]) == 0
    assert taken(parameter("@Id", INT), [("Db.s.A", "Id")]) >= 12
    assert taken(parameter("@Id", INT), [("Db.s.B", "Code")]) == 0


@pytest.mark.parametrize("name, type_, columns", [
    ("@wanted", INT, [("Db.s.A", "Id"), ("Db.s.B", "Code")]),
    ("@floor", DECIMAL, [("Db.s.A", "Price")]),
    ("@from", DATE, [("Db.s.A", "Since")]),
])
def test_c2_with_no_column_of_its_name_a_value_often_comes_from_one_of_its_type(name, type_, columns):
    assert taken(parameter(name, type_), columns) >= 12


def test_c2_a_value_taken_from_the_rows_is_still_one_of_the_parameters_type():
    """The column named like the parameter holds longer strings and larger numbers than the parameter can."""
    short, narrow = parameter("@Label", string(3)), parameter("@Code", SMALLINT)
    for seed in range(60):
        arguments = drawn(seed, 0, parameters=(short, narrow))
        label, code = arguments["@Label"], arguments["@Code"]
        assert label is not None and code is not None, arguments
        assert len(label) <= 3, arguments
        assert -32_768 <= int(code) <= 32_767, arguments


# ---------------------------------------------------------------- criterion 3: comparing output parameters

def vocabulary(type_):
    return {"vocabulary": type_.to_json()}


def same_type(expected, actual):
    """A stand-in for the type mapping the engine gives: vocabulary type name -> Spark type."""
    mapped = {"integer": "int", "decimal": "decimal(8,2)", "string": "string"}
    return mapped[expected["vocabulary"]["name"]] == actual.get("spark")


def outputs(**found):
    return Observation(output_parameters={f"@{n}": {"value": v, "type": t} for n, (v, t) in found.items()})


def compared(expected, actual):
    return comparison.compare(expected, actual, same_type=same_type)


SOURCE_INT, SOURCE_MONEY, SOURCE_TEXT = vocabulary(INT), vocabulary(DECIMAL), vocabulary(string(20))
TARGET_INT, TARGET_MONEY, TARGET_TEXT = {"spark": "int"}, {"spark": "decimal(8,2)"}, {"spark": "string"}


def test_c3_output_parameters_of_the_same_values_agree():
    expected = outputs(total=("7", SOURCE_INT), amount=("1.5", SOURCE_MONEY), name=(None, SOURCE_TEXT))
    actual = outputs(total=("7", TARGET_INT), amount=("1.50", TARGET_MONEY), name=(None, TARGET_TEXT))
    assert compared(expected, actual) == []


@pytest.mark.parametrize("source_type, target_type, original, generated", [
    (SOURCE_INT, TARGET_INT, "7", "8"),
    (SOURCE_INT, TARGET_INT, "7", None),
    (SOURCE_INT, TARGET_INT, None, "0"),
    (SOURCE_MONEY, TARGET_MONEY, "1.50", "1.51"),
    (SOURCE_MONEY, TARGET_MONEY, "1.50", "1.504"),       # a digit beyond the original's scale is not cut off
    (SOURCE_TEXT, TARGET_TEXT, "ab", "ab "),
    (SOURCE_TEXT, TARGET_TEXT, "ab", "Ab"),
    (SOURCE_TEXT, TARGET_TEXT, None, ""),
])
def test_c3_a_different_output_value_is_a_difference_naming_the_parameter(source_type, target_type, original,
                                                                          generated):
    expected = outputs(same=("1", SOURCE_INT), Total=(original, source_type))
    actual = outputs(same=("1", TARGET_INT), Total=(generated, target_type))
    found = compared(expected, actual)
    assert [(d.where, d.what) for d in found] == [("output parameter @Total", "output parameter")], found
    assert found[0].dimension in comparison.DIMENSIONS


@pytest.mark.parametrize("source_type, value, target_type", [
    (SOURCE_INT, "7", {"python": "str"}),
    (SOURCE_MONEY, "1.50", {"python": "float"}),
    (SOURCE_TEXT, "7", {"python": "int"}),
    (SOURCE_INT, "7", {"spark": "bigint"}),
])
def test_c3_an_output_value_of_another_type_is_a_difference_of_its_type(source_type, value, target_type):
    found = compared(outputs(total=(value, source_type)), outputs(total=(value, target_type)))
    assert [(d.where, d.what) for d in found] == [("output parameter @total", "output parameter type")], found
    assert found[0].dimension in comparison.DIMENSIONS


def test_c3_an_output_parameter_the_generated_code_does_not_give_back_is_a_difference():
    found = compared(outputs(total=("7", SOURCE_INT)), outputs())
    assert [d.where for d in found] == ["output parameter @total"], found
    assert found[0].what in ("output parameter", "output parameter type")


def test_c3_the_comparison_rules_have_a_new_version():
    assert comparison.VERSION == "tracer-3"
    assert generator.VERSION == "minimal-3"


# ---------------------------------------------------------------- the whole path

DATABASE = f"MigrtParamTest_{RUN}"

BATCHES = [
    "CREATE SCHEMA s",
    """CREATE TABLE s.Item (
        Id int NOT NULL CONSTRAINT PK_Item PRIMARY KEY,
        Name nvarchar(20) NOT NULL,
        Qty int NOT NULL,
        Price decimal(10, 2) NOT NULL,
        Added date NOT NULL)""",
    "CREATE TABLE s.Tag (Id int NOT NULL CONSTRAINT PK_Tag PRIMARY KEY, Weight int NOT NULL)",
    "CREATE TYPE s.IdList AS TABLE (Id int NOT NULL)",
    """CREATE PROCEDURE s.uspSearch @least int = 3, @price decimal(10, 2), @name nvarchar(20) = N'abc', @added date = NULL
    AS
    BEGIN
        SELECT Id FROM s.Item WHERE Qty > @least;
        SELECT Id FROM s.Item WHERE Price >= @price;
        SELECT Id FROM s.Item WHERE Name = @name;
        SELECT Id FROM s.Item WHERE Added > @added;
        SELECT Id FROM s.Item WHERE @price IS NULL;
    END""",
    # @class is a word of Python's: the generated function names the argument otherwise.
    """CREATE PROCEDURE s.uspBump @n int, @class int = 5, @since date = NULL AS
    BEGIN
        UPDATE s.Item SET Name = N'old' WHERE Qty > @n OR Added < @since;
        UPDATE s.Item SET Qty = ISNULL(@class, 42) WHERE Id > 0;
    END""",
    """CREATE PROCEDURE s.uspTally @least int, @price decimal(10, 2), @Total int = 100 OUTPUT,
        @label nvarchar(20) OUTPUT, @copy decimal(10, 2) = NULL OUTPUT
    AS
    BEGIN
        SELECT Id FROM s.Item WHERE Qty > @least;
        SET @Total = ISNULL(@Total, 0) % 1000 + 1;
        IF @least IS NULL SET @label = N'none' ELSE SET @label = N'some';
        SET @copy = @price;
    END""",
    # With @n NULL the second insert fails; the original goes on and sets @out, where the generated code stops.
    """CREATE PROCEDURE s.uspDemand @n int, @out int = 0 OUTPUT AS
    BEGIN
        IF @n IS NULL
        BEGIN
            INSERT INTO s.Tag (Id, Weight) VALUES (-700001, 1);
            INSERT INTO s.Tag (Id, Weight) VALUES (-700001, 2);
        END
        SET @out = 7;
    END""",
    # It holds an insert that would fail, which no input reaches: nothing is ever less than itself.
    """CREATE PROCEDURE s.uspSpare @n int, @out int = 0 OUTPUT AS
    BEGIN
        IF @n < @n
        BEGIN
            INSERT INTO s.Tag (Id, Weight) VALUES (-700001, 1);
            INSERT INTO s.Tag (Id, Weight) VALUES (-700001, 2);
        END
        SET @out = 7;
    END""",
    """CREATE PROCEDURE s.uspList @ids s.IdList READONLY AS
        SELECT Id FROM s.Item WHERE Id IN (SELECT i.Id FROM @ids AS i)""",
    "CREATE USER [migration_extractor] FOR LOGIN [migration_extractor]",
    "GRANT VIEW DEFINITION TO [migration_extractor]",
    "GRANT SELECT ON sys.sql_expression_dependencies TO [migration_extractor]",
]


def name(object_name):
    return f"{DATABASE}.s.{object_name}"


def generated_file(procedure):
    return f"generated/{DATABASE}/s/procedures/{procedure}.py"


def _drop(master):
    master.query(f"IF DB_ID(N'{DATABASE}') IS NOT NULL BEGIN ALTER DATABASE [{DATABASE}] SET SINGLE_USER WITH ROLLBACK "
                 f"IMMEDIATE; DROP DATABASE [{DATABASE}]; END")


@pytest.fixture(scope="module")
def engagement():
    from migrt import engine

    made = engine.Engagement(name=f"test_{RUN}_parameters", control_server_dsn=os.environ["MIGRT_CONTROL_DSN"])
    try:
        yield made
    finally:
        engine.delete_engagement_data(made)


@pytest.fixture(scope="module")
def reconciled(engagement, tmp_path_factory):
    """Each procedure reconciled once: the result, and the inputs the original was run with."""
    from migrt import engine
    from migrt.sources.sqlserver import reconciliation as source_runner

    found = {}

    def reconcile(procedure):
        if procedure not in found:
            inputs, observe = [], source_runner.Runner.observe

            def recording(runner, test_input):
                inputs.append(test_input)
                return observe(runner, test_input)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(source_runner.Runner, "observe", recording)
                result = engine.reconcile(engagement, sandbox_server(databases=(DATABASE,)), name(procedure),
                                          tmp_path_factory.mktemp(procedure) / "out", helpers.sandbox())
            found[procedure] = result, [i for i in inputs if i.role in ("visible", "holdout")]
        return found[procedure]

    with sa_connection() as master:
        _drop(master)
        master.query(f"CREATE DATABASE [{DATABASE}] COLLATE SQL_Latin1_General_CP1_CI_AS")
    try:
        with sa_connection(DATABASE) as conn:
            for batch in BATCHES:
                conn.query(batch)
        yield reconcile
    finally:
        with sa_connection() as master:
            _drop(master)


def texts(v):
    return [v.reason, *(n["text"] for n in v.notes), *(n["text"] for layer in v.layers for n in layer.notes)]


@slow
@pytest.mark.parametrize("procedure", ["uspSearch", "uspBump", "uspTally"])
def test_c1_a_procedure_with_parameters_passes_the_layers_that_are_built(reconciled, procedure):
    v = reconciled(procedure)[0].verdict
    assert statuses(v) == PASSING, v.to_json()
    assert v.outcome == "Not reconciled" and not v.manual_items


@slow
@pytest.mark.parametrize("procedure", ["uspSearch", "uspBump", "uspTally"])
def test_c1_the_verdict_runs_again_and_is_the_same(reconciled, engagement, tmp_path, procedure):
    from migrt import engine

    found = reconciled(procedure)[0]
    again = engine.rerun(engagement, found.verdict_path, tmp_path / "again", helpers.sandbox())
    assert again.verdict.to_json() == found.verdict.to_json()
    assert statuses(again.verdict) == PASSING


@slow
def test_c1_the_parameters_are_read_from_the_catalog_as_declared(reconciled, engagement):
    from migrt import engine
    from migrt.sources.sqlserver import reconciliation as source_runner

    found = reconciled("uspTally")[0]
    snapshot = engine.read_snapshot(engagement, found.snapshot_id)
    parameters = source_runner.parameters_of(snapshot, name("uspTally"))
    assert isinstance(parameters, tuple)
    assert [(p.name, p.type.name, p.has_default, p.output, p.nullable) for p in parameters] == [
        ("@least", "integer", False, False, True), ("@price", "decimal", False, False, True),
        ("@Total", "integer", True, True, True), ("@label", "string", False, True, True),
        ("@copy", "decimal", True, True, True)]
    assert parameters[1].type == VType.of("decimal", precision=10, scale=2)


@slow
@pytest.mark.parametrize("procedure, every, without_default", [
    ("uspSearch", {"@least", "@price", "@name", "@added"}, {"@price"}),
    ("uspTally", {"@least", "@price", "@Total", "@label", "@copy"}, {"@least", "@price", "@label"}),
])
def test_c2_the_engine_draws_by_position_among_the_visible_and_the_hold_out_seeds(reconciled, procedure, every,
                                                                                  without_default):
    found, inputs = reconciled(procedure)
    assert [i.role for i in inputs] == ["visible"] * 5 + ["holdout"] * 3, found.verdict.to_json()
    for first, second, third in (inputs[0:3], inputs[5:8]):
        assert set(first.arguments) == every and None not in first.arguments.values(), first.arguments
        assert set(second.arguments) == without_default and None not in second.arguments.values(), second.arguments
        assert third.arguments == dict.fromkeys(every), third.arguments


def broken(reconciled, engagement, tmp_path, procedure, old, new):
    """The evidence of a copy with `old` replaced by `new` in the generated procedure, which fails layer 4."""
    v = verify_broken(reconciled(procedure)[0], engagement, tmp_path, name(procedure), generated_file(procedure), old,
                      new)
    assert statuses(v)[:4] == [(1, "passed"), (2, "passed"), (3, "not built"), (4, "failed")], v.to_json()
    assert v.outcome == "Failed" and v.evidence is not None
    return v.evidence


@slow
def test_c3_a_changed_default_value_fails_layer_4_on_the_input_that_leaves_it_out(reconciled, engagement, tmp_path):
    evidence = broken(reconciled, engagement, tmp_path, "uspSearch", "least = 3\n", "least = 100000\n")
    assert {(d["where"], d["what"]) for d in evidence["differences"]} == {("result set 1", "missing row")}
    assert evidence["seed"] == reconciled("uspSearch")[0].seeds.visible[1]


@slow
def test_c3_a_null_handled_differently_fails_layer_4_on_the_input_that_passes_null(reconciled, engagement, tmp_path):
    evidence = broken(reconciled, engagement, tmp_path, "uspBump", "F.lit(42)", "F.lit(43)")
    assert {d["where"] for d in evidence["differences"]} == {name("Item")}, evidence["differences"]
    assert evidence["seed"] == reconciled("uspBump")[0].seeds.visible[2]


def output_differences(evidence):
    return {(d["where"], d["what"]) for d in evidence["differences"]}


@slow
@pytest.mark.parametrize("old, new, parameter_name", [
    ("signed=True), 1, bits", "signed=True), 2, bits", "@Total"),
    ("label = 'some'", "label = 'Some'", "@label"),
    ("lambda: 0", "lambda: 5", "@Total"),                  # only an @Total passed as NULL shows it
], ids=["number", "string", "null-handled-differently"])
def test_c3_a_different_output_value_fails_layer_4_naming_the_parameter(reconciled, engagement, tmp_path, old, new,
                                                                        parameter_name):
    evidence = broken(reconciled, engagement, tmp_path, "uspTally", old, new)
    assert output_differences(evidence) == {(f"output parameter {parameter_name}", "output parameter")}


@slow
@pytest.mark.parametrize("old, new, parameter_name", [
    ("'Total': Total", "'Total': str(Total)", "@Total"),
    ("'copy': copy", "'copy': None if copy is None else float(copy)", "@copy"),
], ids=["str-for-int", "float-for-decimal"])
def test_c3_an_output_of_another_python_type_fails_layer_4_naming_the_parameter(reconciled, engagement, tmp_path, old,
                                                                                new, parameter_name):
    evidence = broken(reconciled, engagement, tmp_path, "uspTally", old, new)
    assert output_differences(evidence) == {(f"output parameter {parameter_name}", "output parameter type")}


@slow
def test_c4_outputs_are_not_compared_where_the_original_raised_an_error_and_a_note_says_so(reconciled):
    found, inputs = reconciled("uspDemand")
    v = found.verdict
    assert inputs[2].arguments == {"@n": None, "@out": None}, v.to_json()     # the input the original fails on
    assert statuses(v) == PASSING, v.to_json()
    assert v.outcome == "Not reconciled"
    said = [n["text"] for n in v.notes if "output parameter" in n["text"].lower()]
    assert said and any("error" in text.lower() for text in said), v.notes


@slow
@pytest.mark.parametrize("procedure", ["uspTally", "uspSpare"])
def test_c4_with_no_error_no_note_says_outputs_were_left_uncompared(reconciled, procedure):
    v = reconciled(procedure)[0].verdict
    assert statuses(v) == PASSING, v.to_json()
    assert not any("output parameter" in text.lower() for text in texts(v)), texts(v)


@slow
def test_c5_a_procedure_with_a_table_valued_parameter_stays_not_testable(reconciled, engagement):
    from migrt import engine
    from migrt.sources.sqlserver import reconciliation as source_runner

    found = reconciled("uspList")[0]
    v = found.verdict
    assert v.outcome == "Not testable: contains manual work" and v.manual_items, v.to_json()
    assert not any(n.get("waits_for") == ["#52"] for n in v.notes), v.notes
    assert not any("#" in text for text in texts(v)), texts(v)
    assert not any(layer.status == "failed" for layer in v.layers) and found.verdict_path.exists()
    # reading the parameters of such a procedure copes with the table type
    source_runner.parameters_of(engine.read_snapshot(engagement, found.snapshot_id), name("uspList"))


@slow
@pytest.mark.parametrize("procedure", ["uspSearch", "uspTally"])
def test_c6_the_reason_says_what_is_not_checked_without_output_parameters_or_ticket_numbers(reconciled, procedure):
    v = reconciled(procedure)[0].verdict
    assert "Not checked: return value, row counts, row order, messages, errors after the first." in v.reason, v.reason
    gaps = [n["text"] for n in v.notes if n.get("waits_for") == ["#54"]]
    assert gaps and not any("output parameter" in text for text in gaps), v.notes
    assert not any("#" in text for text in texts(v)), texts(v)


# ---------------------------------------------------------------- from review

def test_a_parameter_of_a_type_not_drawn_yet_says_what_it_waits_for():
    made = generator.generate(SLICE, 1, role="visible", accept=accept_all, case=0,
                              parameters=(parameter("@doc", VType.of("xml")),))
    assert made.input.arguments == {"@doc": None}
    [note] = [n for n in made.notes if "@doc" in n["text"]]
    assert note["waits_for"] == ["#53"] and "#" not in note["text"]


@pytest.mark.parametrize("sql_type, text", [
    ("decimal(38,2)", "123456789012345678901234567890.12"),
    ("decimal(38,2)", "-999999999999999999999999999999999999.99"),
    ("decimal(38,0)", "99999999999999999999999999999999999999"),
    ("decimal(38,35)", "1.00000000000000000000000000000000001"),
    ("decimal(10,2)", "0.50"),
])
def test_a_decimal_wider_than_the_client_library_holds_is_read_exactly(sql_type, text):
    with sa_connection() as conn:
        sql = f"SELECT CAST('{text}' AS {sql_type}) AS v"
        assert str(conn.query(sql)[0]["v"]) == text
        assert str(conn.execute(sql).result_sets[0][1][0][0]) == text


@slow
def test_the_static_check_leaves_out_every_parameter_with_a_default(reconciled, engagement, tmp_path):
    """So a default of the generated code that does not run is caught there, before any data is drawn."""
    v = verify_broken(reconciled("uspSearch")[0], engagement, tmp_path, name("uspSearch"),
                      generated_file("uspSearch"), "least = 3\n", "least = undefined_name\n")
    assert statuses(v)[:2] == [(1, "passed"), (2, "failed")], v.to_json()
