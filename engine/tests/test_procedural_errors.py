"""Procedural generation, `TRY`/`CATCH`, `THROW;` and the `ERROR_*()` functions (issue #139, spec section 6, ADR 0004, ADR 0026):
each is generated in procedures, triggers and query batches, and what runs equals what SQL Server does, value by value.

SQL Server is the oracle: each generated procedure or batch runs on the sandbox's local Spark against scratch tables, the same
T-SQL runs on SQL Server against the same tables, and the tables, the return code, the outputs, `@@ROWCOUNT`, `@@ERROR` and the
error raised are compared. What a handler reads from `ERROR_*()` is written to `audit.ErrorLog` and the two logs are compared.
The failing statements are real statement errors (a duplicate key, a check constraint, a division by zero, an overflow, a
missing table): `RAISERROR` and `THROW n, m, s` are not generated. Test names start with the number of the acceptance criterion
they check."""
import pytest

import migrt_spark as lib
from generation_helpers import generate_text
from lowering_helpers import parameter, synthetic_module
from support_harness import assert_same_error, error_of
from test_procedural_generation import on_sql_server, on_target, sql_literal
from test_procedural_transactions import TICKET, generated_batch, kinds_of_items
from test_procedural_writes import assert_inventory_same, bound, define, generated_procedure, proc, server, world

from migrt.targets.pyspark import generator, untranslatable

LOG_COLUMNS = ["ErrorLogId", "ProcName", "ErrorNumber", "ErrorMessage"]
A_OUT = [parameter("@a"), parameter("@out", direction="output")]
INSERT_A = "INSERT sales.Inventory (ProductId, OnHand, ReorderLevel) VALUES (@a, 5, 5);"
UPDATE_A = "UPDATE sales.Inventory SET OnHand = OnHand - @a WHERE ProductId = 2;"
INSERT_NULL = "INSERT sales.Inventory (ProductId, OnHand, ReorderLevel) VALUES (@a, NULL, 1);"
FROM_MISSING = ("INSERT sales.Inventory (ProductId, OnHand, ReorderLevel)\n"
                "SELECT e.ErrorNumber + 100, 1, 1 FROM audit.ErrorLog AS e;")      # run after audit.ErrorLog is dropped: 208

# What a handler writes down of the error it handles, and what the code after the CATCH reads of it (every value NULL there).
READ_BASIC = ("DECLARE @n int = ERROR_NUMBER();\nDECLARE @sv int = ERROR_SEVERITY();\nDECLARE @st int = ERROR_STATE();\n"
              "DECLARE @msg nvarchar(4000) = ERROR_MESSAGE();\n"
              "INSERT audit.ErrorLog (ProcName, ErrorNumber, ErrorMessage) VALUES (N'number', @n, @msg), "
              "(N'severity', @sv, N'-'), (N'state', @st, N'-');")
READ_ERROR = ("DECLARE @n int = ERROR_NUMBER();\nDECLARE @sv int = ERROR_SEVERITY();\nDECLARE @st int = ERROR_STATE();\n"
              "DECLARE @ln int = ERROR_LINE();\nDECLARE @msg nvarchar(4000) = ERROR_MESSAGE();\n"
              "DECLARE @pr nvarchar(128) = ERROR_PROCEDURE();\n"
              "INSERT audit.ErrorLog (ProcName, ErrorNumber, ErrorMessage) VALUES (N'number', @n, @msg), "
              "(N'severity', @sv, N'-'), (N'state', @st, N'-'), (N'line', @ln, N'-');\n"
              "IF @pr IS NULL\nBEGIN\nINSERT audit.ErrorLog (ProcName, ErrorNumber, ErrorMessage) VALUES (N'procedure', 1, N'<null>');\n"
              "END\nELSE\nBEGIN\nINSERT audit.ErrorLog (ProcName, ErrorNumber, ErrorMessage) VALUES (N'procedure', 0, @pr);\nEND")
# After the CATCH every one of the six reads NULL: a flag of 1 for each says so (no ISNULL of a string, no negative number)
READ_OUTSIDE = ("DECLARE @o1 int = ERROR_NUMBER();\nDECLARE @o2 int = ERROR_SEVERITY();\nDECLARE @o3 int = ERROR_STATE();\n"
                "DECLARE @o4 int = ERROR_LINE();\nDECLARE @o5 nvarchar(4000) = ERROR_MESSAGE();\n"
                "DECLARE @o6 nvarchar(128) = ERROR_PROCEDURE();\n"
                "DECLARE @g1 int = 0;\nDECLARE @g2 int = 0;\nDECLARE @g3 int = 0;\nDECLARE @g4 int = 0;\nDECLARE @g5 int = 0;\n"
                "DECLARE @g6 int = 0;\n"
                "IF @o1 IS NULL SET @g1 = 1;\nIF @o2 IS NULL SET @g2 = 1;\nIF @o3 IS NULL SET @g3 = 1;\n"
                "IF @o4 IS NULL SET @g4 = 1;\nIF @o5 IS NULL SET @g5 = 1;\nIF @o6 IS NULL SET @g6 = 1;\n"
                "INSERT audit.ErrorLog (ProcName, ErrorNumber, ErrorMessage) VALUES (N'outside number', @g1, N'-'), "
                "(N'outside severity', @g2, N'-'), (N'outside state', @g3, N'-'), (N'outside line', @g4, N'-'), "
                "(N'outside message', @g5, N'-'), (N'outside procedure', @g6, N'-');")


# ---------------------------------------------------------------- running a routine on both sides

def drop_on_both_sides(duo, table: str) -> None:
    duo.tsql(f"DROP TABLE {{s}}.{table}")
    duo.spark.sql(f"DROP TABLE {duo.target(table)}")


def assert_log_same(duo) -> list[tuple]:
    """`audit.ErrorLog` as SQL Server and the target hold it. The procedure name is schema-qualified on both sides (measured:
    SQL Server returned `zz.pErr` for `zz.pErr`), so the scratch schema stands for `sales` in what SQL Server wrote."""
    expected = [(i, p, n, m.replace(f"{duo.schema}.", "sales.") if "procedure" in p else m)
                for i, p, n, m in duo.sql_rows("ErrorLog", LOG_COLUMNS, "ErrorLogId")]
    assert duo.delta_rows("ErrorLog", LOG_COLUMNS, "ErrorLogId") == expected
    return expected


def logged(rows: list[tuple]) -> dict[str, tuple]:
    return {p: (n, m) for _, p, n, m in rows}


def run_both(corpus_snapshot, duo, sql: str, parameters=(), arguments: dict | None = None, outputs=(), *,
             gone: str | None = None):
    """A procedure that ends without an error, run on SQL Server and on the target: the return code, the outputs, the tables
    and the log equal. Gives the generated file, what SQL Server answered and the log."""
    arguments = arguments or {}
    world(duo)
    ss = duo.session()
    if gone:
        drop_on_both_sides(duo, gone)
    expected = on_sql_server(duo, server(sql), arguments, outputs)
    generated, function = generated_procedure(corpus_snapshot, duo, sql, parameters)
    assert generated.file.manual_items == [] and not generated.file.fails_when_called

    assert on_target(ss, function, arguments, outputs) == expected

    assert_inventory_same(duo)
    return generated, expected, ([] if gone == "ErrorLog" else assert_log_same(duo))


def fail_both(corpus_snapshot, duo, sql: str, parameters=(), arguments: dict | None = None, *, gone: str | None = None):
    """A procedure that ends with an error: the error raised, the tables and the log equal. Gives the error and the session."""
    arguments = arguments or {}
    world(duo)
    ss = duo.session()
    if gone:
        drop_on_both_sides(duo, gone)
    duo.tsql(server(sql).replace("sales.", "{s}."))
    generated, function = generated_procedure(corpus_snapshot, duo, sql, parameters)
    assert generated.file.manual_items == [] and not generated.file.fails_when_called
    passed = ", ".join(f"@{n} = {sql_literal(v)}" for n, v in arguments.items())

    raised = assert_same_error(duo, f"EXEC {{s}}.uspTest {passed}", lambda: function(ss, **arguments))

    assert_inventory_same(duo)
    if gone != "ErrorLog":
        assert_log_same(duo)
    return raised, ss


def run_batch(corpus_snapshot, duo, sql: str, number: int | None = None, *, gone: str | None = None):
    """The first batch of a script, run after a RAISERROR so that `@@ERROR` starts other than 0 on both sides: the tables, the
    log, `@@ROWCOUNT`, `@@ERROR` and the error raised equal. Gives the generated file, SQL Server's log and the session."""
    world(duo)
    ss = duo.session()
    if gone:
        drop_on_both_sides(duo, gone)
    generated, batch = generated_batch(corpus_snapshot, duo, sql)
    assert generated.file.manual_items == [] and not generated.file.fails_when_called
    script = "RAISERROR('x', 16, 1); " + server(sql).replace("sales.", "{s}.")
    if number:                      # an error: SQL Server's session values, read by the next batch
        _, errors = duo.run(script)
        rows = duo.tsql("SELECT @@ROWCOUNT AS rc, @@ERROR AS err")
    else:
        rows, errors = duo.run(script + "\nSELECT @@ROWCOUNT AS rc, @@ERROR AS err")
    assert errors[0].number == 50000
    errors = errors[1:]
    assert [e.number for e in errors] == ([number] if number else [])
    [expected] = rows
    ss.rowcount, ss.at_error = 0, 50000

    if number:
        raised = error_of(lambda: batch(ss))
        assert (raised.number, raised.severity, raised.state, raised.message) == \
            (errors[0].number, errors[0].severity, errors[0].state, errors[0].text)
    else:
        batch(ss)

    assert ss.at_error == expected["err"]
    if not number:                  # after an error the next batch's @@ROWCOUNT is not what the criteria are about
        assert ss.rowcount == expected["rc"]
    assert_inventory_same(duo)
    return generated, ([] if gone == "ErrorLog" else assert_log_same(duo)), ss


def manual_try_items(generated) -> list:
    nodes = {n.id: n for n in generated.artefact.nodes()}
    return [m for m in generated.file.manual_items if nodes[m.node].kind == "try_catch"]


# ---------------------------------------------------------------- 1: what the CATCH catches, in a procedure

CAUGHT = {
    "a duplicate key": (INSERT_A, 2, 2627),
    "a check constraint": (UPDATE_A, 4, 547),
    "a division by zero": ("SET @x = 100 / @a;", 0, 8134),
    "an overflow": ("SET @x = @a + 1;", 2147483647, 8115),
    "a NULL in a column that does not allow it": (INSERT_NULL, 70, 515),
    "no error at all": ("SET @x = @a * 2;", 6, None),
}


@pytest.mark.slow
@pytest.mark.parametrize("reads", ["@@ERROR", "@@ROWCOUNT"])
@pytest.mark.parametrize("case", sorted(CAUGHT))
def test_1_a_caught_error_runs_the_handler_and_leaves_in_error_and_rowcount_what_sql_server_does(
        corpus_snapshot, duo, case, reads):
    """A write before the failing statement leaves 3 in @@ROWCOUNT, so the handler's 0 is not a value left over."""
    statement, a, number = CAUGHT[case]
    sql = proc("DECLARE @x int = 0;\nSET @out = 100;\nBEGIN TRY\n"
               "UPDATE sales.Inventory SET ReorderLevel = ReorderLevel + 1 WHERE ProductId <= 3;\n"
               f"{statement}\nSET @out = 200;\nEND TRY\nBEGIN CATCH\nSET @out = {reads};\nEND CATCH\nRETURN {reads};",
               "@a int, @out int OUTPUT")

    generated, expected, _ = run_both(corpus_snapshot, duo, sql, A_OUT, {"a": a, "out": None}, ("out",))

    assert expected["outputs"]["out"] == (200 if number is None else (number if reads == "@@ERROR" else 0))
    assert expected["return_code"] == 0                    # after END TRY and after END CATCH both are 0
    assert "ss.try_catch()" in generated.text


@pytest.mark.slow
def test_1_an_error_the_catch_would_not_catch_is_raised_and_the_handler_does_not_run(corpus_snapshot, duo):
    """A missing table (208) at the call depth of the TRY: SQL Server stops, the CATCH does not see it."""
    sql = proc(f"BEGIN TRY\n{FROM_MISSING}\nEND TRY\nBEGIN CATCH\nUPDATE sales.Inventory SET ReorderLevel = 99;\nEND CATCH\n"
               "RETURN 5;")

    raised, _ = fail_both(corpus_snapshot, duo, sql, gone="ErrorLog")

    assert raised.number == 208


@pytest.mark.slow
def test_1_the_same_missing_table_in_a_called_procedure_is_caught_by_the_callers_try(corpus_snapshot, duo, monkeypatch):
    callee_sql = f"CREATE PROCEDURE sales.uspCallee AS BEGIN\n{FROM_MISSING}\nEND"
    caller_sql = proc("SET @out = 0;\nBEGIN TRY\nEXEC sales.uspCallee;\nSET @out = 1;\nEND TRY\nBEGIN CATCH\n"
                      "SET @out = @@ERROR;\nEND CATCH\nRETURN 4;",
                      "@out int OUTPUT", name="uspCaller")
    outputs = [parameter("@out", direction="output")]
    world(duo)
    ss = duo.session()
    drop_on_both_sides(duo, "ErrorLog")
    duo.tsql(server(callee_sql).replace("sales.", "{s}."))
    expected = on_sql_server(duo, server(caller_sql), {"out": None}, ("out",), name="uspCaller")
    callee, caller, function = define(duo, monkeypatch, corpus_snapshot, callee_sql, [], caller_sql, outputs)

    actual = on_target(ss, function, {"out": None}, ("out",))

    assert actual == expected == {"return_code": 4, "outputs": {"out": 208}}
    assert_inventory_same(duo)
    assert callee.file.manual_items == [] and caller.file.manual_items == []


SHAPES = {
    "an error in the inner handler goes to the outer TRY": (
        "SET @out = 0;\nBEGIN TRY\nBEGIN TRY\nSET @out = 100 / @a;\nEND TRY\nBEGIN CATCH\nSET @out = @out + 10;\n"
        "SET @out = 200 / @a;\nSET @out = 7;\nEND CATCH\nSET @out = 500;\nEND TRY\nBEGIN CATCH\nSET @out = @out + 1000;\n"
        "END CATCH\nRETURN @@ROWCOUNT;", (0, 5)),
    "an inner TRY catches and the outer one never sees it": (
        "SET @out = 0;\nBEGIN TRY\nBEGIN TRY\nINSERT sales.Inventory (ProductId, OnHand, ReorderLevel) VALUES (@a, 1, 1);\n"
        "SET @out = 3;\nEND TRY\nBEGIN CATCH\nSET @out = -@@ERROR;\nEND CATCH\nSET @out = @out + 1;\nEND TRY\n"
        "BEGIN CATCH\nSET @out = 99;\nEND CATCH\nRETURN @@ERROR;", (2, 60)),
    "a TRY in a loop catches some turns and not others": (
        "DECLARE @i int = @a;\nDECLARE @ok int = 0;\nDECLARE @bad int = 0;\nWHILE @i < 7\nBEGIN\nBEGIN TRY\n"
        "INSERT sales.Inventory (ProductId, OnHand, ReorderLevel) VALUES (@i, @i, 1);\nSET @ok = @ok + 1;\nEND TRY\n"
        "BEGIN CATCH\nSET @bad = @bad + 1;\nEND CATCH\nSET @i = @i + 1;\nEND\nSET @out = @ok * 10 + @bad;\n"
        "RETURN @@ROWCOUNT;", (2, 5)),
    "a RETURN in the body ends the procedure": (
        "SET @out = 0;\nBEGIN TRY\nSET @out = 5;\nIF @a = 0 SET @out = 1 / @a;\nRETURN @a + 10;\nEND TRY\n"
        "BEGIN CATCH\nSET @out = 77;\nEND CATCH\nSET @out = 2;\nRETURN 3;", (0, 4)),
    "a RETURN in the handler ends the procedure": (
        "SET @out = 0;\nBEGIN TRY\nSET @out = 1 / @a;\nEND TRY\nBEGIN CATCH\nSET @out = 41;\nRETURN 9;\nEND CATCH\n"
        "SET @out = 42;\nRETURN 3;", (0, 1)),
}


@pytest.mark.slow
@pytest.mark.parametrize("case, a", [(c, a) for c in sorted(SHAPES) for a in SHAPES[c][1]])
def test_1_nested_tries_a_try_in_a_loop_and_a_return_in_a_body_or_a_handler_behave_as_on_sql_server(
        corpus_snapshot, duo, case, a):
    sql = proc(SHAPES[case][0], "@a int, @out int OUTPUT")

    run_both(corpus_snapshot, duo, sql, A_OUT, {"a": a, "out": None}, ("out",))


@pytest.mark.slow
def test_1_an_error_in_a_handler_is_not_caught_by_its_own_try(corpus_snapshot, duo):
    sql = proc("DECLARE @x int = 0;\nBEGIN TRY\nSET @x = 1 / @a;\nEND TRY\nBEGIN CATCH\n"
               "UPDATE sales.Inventory SET OnHand = OnHand + 1;\nSET @x = 2 / @a;\nEND CATCH", "@a int")

    raised, _ = fail_both(corpus_snapshot, duo, sql, [parameter("@a")], {"a": 0})

    assert raised.number == 8134


# ---------------------------------------------------------------- 1: the same in the first batch of a script

BATCHES = {
    "a duplicate key caught, the handler writes": (
        "DECLARE @e int;\nBEGIN TRY\nINSERT sales.Inventory (ProductId, OnHand, ReorderLevel) VALUES (2, 1, 1);\nEND TRY\n"
        "BEGIN CATCH\nSET @e = @@ROWCOUNT;\nINSERT sales.Inventory (ProductId, OnHand, ReorderLevel) VALUES (40, @e, 1);\n"
        "END CATCH", None, None),
    "a check constraint caught, the batch goes on": (
        "BEGIN TRY\nUPDATE sales.Inventory SET OnHand = OnHand - 5 WHERE ProductId <= 2;\nEND TRY\nBEGIN CATCH\n"
        "UPDATE sales.Inventory SET ReorderLevel = ReorderLevel + 10;\nEND CATCH\n"
        "DELETE sales.Inventory WHERE ProductId = 4;", None, None),
    "a TRY in a loop": (
        "DECLARE @i int = 2;\nWHILE @i < 7\nBEGIN\nBEGIN TRY\n"
        "INSERT sales.Inventory (ProductId, OnHand, ReorderLevel) VALUES (@i, @i, 1);\nEND TRY\nBEGIN CATCH\n"
        "UPDATE sales.Inventory SET ReorderLevel = ReorderLevel + 10 WHERE ProductId = @i;\nEND CATCH\n"
        "SET @i = @i + 1;\nEND", None, None),
    "a nested TRY whose inner handler fails": (
        "DECLARE @z int = 0;\nDECLARE @x int = 0;\nBEGIN TRY\nBEGIN TRY\nSET @x = 1 / @z;\nEND TRY\nBEGIN CATCH\n"
        "UPDATE sales.Inventory SET OnHand = OnHand + 1;\nSET @x = 2 / @z;\nEND CATCH\n"
        "UPDATE sales.Inventory SET OnHand = 0;\nEND TRY\nBEGIN CATCH\nDELETE sales.Inventory WHERE ProductId = 1;\n"
        "END CATCH", None, None),
    "an error in the handler ends the batch": (
        "DECLARE @z int = 0;\nDECLARE @x int = 0;\nBEGIN TRY\nSET @x = 1 / @z;\nEND TRY\nBEGIN CATCH\n"
        "UPDATE sales.Inventory SET OnHand = OnHand + 1;\nSET @x = 2 / @z;\nEND CATCH", 8134, None),
    "a missing table beside the TRY is not caught": (
        f"BEGIN TRY\n{FROM_MISSING}\nEND TRY\nBEGIN CATCH\nUPDATE sales.Inventory SET ReorderLevel = 99;\nEND CATCH",
        208, "ErrorLog"),
}


@pytest.mark.slow
@pytest.mark.parametrize("case", sorted(BATCHES))
def test_1_try_catch_in_the_first_batch_leaves_the_tables_counts_and_error_sql_server_does(corpus_snapshot, duo, case):
    sql, number, gone = BATCHES[case]

    generated, _, _ = run_batch(corpus_snapshot, duo, sql, number, gone=gone)

    assert "ss.try_catch()" in generated.text


# ---------------------------------------------------------------- 2: ERROR_*() read in a handler

def line_of(sql: str, marker: str) -> int:
    return sql.split("\n").index(marker) + 1


READING = {
    # name: (the failing statement, its first line, the argument, the error's number)
    "a division by zero on one line": ("SET @x = 100 / @a;", "SET @x = 100 / @a;", 0, 8134),
    "a multi-line insert reports its first line": (
        "INSERT sales.Inventory (ProductId,\n  OnHand,\n  ReorderLevel)\nVALUES (@a, 1, 1);",
        "INSERT sales.Inventory (ProductId,", 1, 2627),
    "an update in the branch of an IF": (
        "IF @a > 0\nBEGIN\nUPDATE sales.Inventory SET OnHand = OnHand - @a WHERE ProductId = 1;\nEND",
        "UPDATE sales.Inventory SET OnHand = OnHand - @a WHERE ProductId = 1;", 50, 547),
    "a condition that fails": ("IF 10 / @a > 1\nSET @x = 1;", "IF 10 / @a > 1", 0, 8134),
    "a loop condition that fails on its third evaluation": (
        "SET @x = 2;\nWHILE 10 / @x > 0\nBEGIN\nSET @x = @x - 1;\nEND", "WHILE 10 / @x > 0", 0, 8134),
    "the third of several statements": (
        "SET @x = 1;\nSET @x = @x + 1;\nSET @x = @x + @a;", "SET @x = @x + @a;", 2147483647, 8115),
}


@pytest.mark.slow
@pytest.mark.parametrize("case", sorted(READING))
def test_2_error_functions_read_in_a_handler_equal_sql_servers_and_are_null_outside_it(corpus_snapshot, duo, case):
    statement, marker, a, number = READING[case]
    sql = proc(f"DECLARE @x int = 0;\nBEGIN TRY\n{statement}\nEND TRY\nBEGIN CATCH\n{READ_ERROR}\nEND CATCH\n{READ_OUTSIDE}",
               "@a int")

    _, _, log = run_both(corpus_snapshot, duo, sql, [parameter("@a")], {"a": a})

    rows = logged(log)
    assert rows["line"][0] == line_of(sql, marker)                 # measured: the start line of the failing statement
    assert rows["procedure"] == (0, "sales.uspTest")
    assert rows["number"][0] == number
    assert [rows[f"outside {f}"] for f in ("number", "severity", "state", "line", "message", "procedure")] == [(1, "-")] * 6


@pytest.mark.slow
def test_2_the_error_functions_of_a_batch_read_in_a_handler_equal_sql_servers_and_the_procedure_is_null(corpus_snapshot, duo):
    sql = (f"DECLARE @x int = 1;\nDECLARE @a int = 0;\nBEGIN TRY\nSET @x = @x + 1;\nSET @x = 100 / @a;\nEND TRY\n"
           f"BEGIN CATCH\n{READ_ERROR}\nEND CATCH\n{READ_OUTSIDE}")

    _, log, _ = run_batch(corpus_snapshot, duo, sql)

    rows = logged(log)
    assert rows["line"][0] == 5 and rows["number"][0] == 8134 and rows["procedure"] == (1, "<null>")
    assert rows["outside number"] == (1, "-") and rows["outside line"] == (1, "-")


LATER = ("DECLARE @a int = 1;\nSET @a = @a + 1;\nGO\nDECLARE @b int = 0;\nDECLARE @x int = 0;\nBEGIN TRY\nSET @x = 1 / @b;\n"
         "END TRY\nBEGIN CATCH\n{handler}\nEND CATCH")


def later_batch(corpus_snapshot, duo, handler: str):
    """The second batch of a script, as a function, and its text for SQL Server."""
    sql = LATER.replace("{handler}", handler)
    generated = generate_text(corpus_snapshot, sql, kind="query_batch", name="load")
    assert generated.layer1.passed, generated.layer1.failures
    assert generated.file.manual_items == [] and not generated.file.fails_when_called
    namespace: dict = {}
    exec(compile(bound(duo, generated.text), "load.py", "exec"), namespace)
    assert len(namespace["BATCHES"]) == 2
    return namespace["BATCHES"][1], server(sql.split("\nGO\n")[1]).replace("sales.", "{s}.")


@pytest.mark.slow
def test_2_error_line_read_in_a_later_batch_fails_loudly_because_generation_does_not_know_its_lines(corpus_snapshot, duo):
    world(duo)
    second, _ = later_batch(corpus_snapshot, duo,
                            "DECLARE @ln int = ERROR_LINE();\nINSERT audit.ErrorLog (ProcName, ErrorNumber, ErrorMessage) "
                            "VALUES (N'line', @ln, N'-');")

    with pytest.raises(lib.ErrorFieldUnknown):
        second(duo.session())


@pytest.mark.slow
def test_2_the_other_error_functions_read_in_a_later_batch_equal_sql_servers(corpus_snapshot, duo):
    world(duo)
    second, text = later_batch(corpus_snapshot, duo, READ_BASIC)
    duo.tsql(text)

    second(duo.session())

    log = assert_log_same(duo)
    assert logged(log)["number"][0] == 8134 and logged(log)["severity"][0] == 16


@pytest.mark.slow
def test_2_a_callee_that_fails_and_is_caught_in_its_caller_reports_the_callees_line_and_procedure(
        corpus_snapshot, duo, monkeypatch):
    callee_sql = ("CREATE PROCEDURE sales.uspCallee @q int AS BEGIN\nDECLARE @x int = 0;\nSET @x = 1;\n"
                  "SET @x = @x + 1;\nSET @x = 100 / @q;\nEND")
    caller_sql = ("CREATE PROCEDURE sales.uspCaller @q int AS BEGIN\nBEGIN TRY\nEXEC sales.uspCallee @q = @q;\nEND TRY\n"
                  f"BEGIN CATCH\n{READ_ERROR}\nEND CATCH\nEND")
    world(duo)
    duo.tsql(server(callee_sql).replace("sales.", "{s}."))
    on_sql_server(duo, server(caller_sql), {"q": 0}, name="uspCaller")
    callee, caller, function = define(duo, monkeypatch, corpus_snapshot, callee_sql, [parameter("@q")], caller_sql,
                                      [parameter("@q")])

    on_target(duo.session(), function, {"q": 0})

    rows = logged(assert_log_same(duo))
    assert rows["line"][0] == 5 and rows["procedure"] == (0, "sales.uspCallee") and rows["number"][0] == 8134
    assert callee.file.manual_items == [] and caller.file.manual_items == []


@pytest.mark.slow
def test_2_a_scope_clears_the_statement_line_for_the_call_and_restores_the_callers_on_leaving(duo):
    ss = duo.session()
    ss.statement_line = 7

    with ss.scope("sales.uspCallee", procedure_call=True):
        assert ss.statement_line is None
        ss.statement_line = 3
        with ss.scope("sales.uspInner"):
            assert ss.statement_line is None
        assert ss.statement_line == 3
    assert ss.statement_line == 7
    with pytest.raises(lib.TsqlError):
        with ss.scope("sales.uspCallee", procedure_call=True):
            ss.statement_line = 9
            ss.raise_error("boom", 16, 1)
    assert ss.statement_line == 7


@pytest.mark.slow
def test_2_a_callee_that_set_no_line_never_reports_its_callers_line(duo):
    ss = duo.session()
    ss.statement_line = 7

    with ss.try_catch() as t:
        with ss.scope("sales.uspCallee", procedure_call=True):
            ss.raise_error("boom", 16, 1)

    with ss.handling(t.error):
        with pytest.raises(lib.ErrorFieldUnknown):
            ss.error_line()
        assert ss.error_procedure() == "sales.uspCallee"
    assert ss.statement_line == 7


def test_2_a_procedure_and_each_call_of_it_are_scoped_by_its_schema_qualified_name(corpus_snapshot):
    callee_sql = "CREATE PROCEDURE sales.uspCallee AS BEGIN\nRETURN 1;\nEND"
    caller_sql = "CREATE PROCEDURE sales.uspCaller AS BEGIN\nEXEC sales.uspCallee;\nEND"
    snapshot = synthetic_module(corpus_snapshot, callee_sql, kind="procedure", name="uspCallee")[0].snapshot

    callee = generate_text(corpus_snapshot, callee_sql, kind="procedure", name="uspCallee")
    caller = generate_text(snapshot, caller_sql, kind="procedure", name="uspCaller",
                           generated_in_project={"RetailSample.sales.uspCallee": "procedure"})

    assert "with ss.scope('sales.uspCallee', procedure_call=True):" in callee.text
    assert "with ss.scope('sales.uspCallee', procedure_call=True):" in caller.text
    assert "with ss.scope('sales.uspCaller', procedure_call=True):" in caller.text
    assert "ss.scope('uspCallee'" not in callee.text + caller.text


# ---------------------------------------------------------------- 3: THROW; in a handler

RETHROWN = {
    "a duplicate key": (INSERT_A, 2, 2627),
    "a division by zero": ("SET @x = 100 / @a;", 0, 8134),
    "an overflow": ("SET @x = @a + 1;", 2147483647, 8115),
}
HANDLERS = {
    "directly": "THROW;",
    "inside an IF": "IF @a >= 0\nBEGIN\nTHROW;\nEND",
    "inside a nested TRY body whose handler throws again": "BEGIN TRY\nTHROW;\nEND TRY\nBEGIN CATCH\nTHROW;\nEND CATCH",
}


@pytest.mark.slow
@pytest.mark.parametrize("where", sorted(HANDLERS))
@pytest.mark.parametrize("case", sorted(RETHROWN))
def test_3_a_rethrow_raises_the_handled_error_again_and_ends_the_procedure(corpus_snapshot, duo, case, where):
    statement, a, number = RETHROWN[case]
    sql = proc(f"DECLARE @x int = 0;\nBEGIN TRY\n{statement}\nEND TRY\nBEGIN CATCH\n{HANDLERS[where]}\n"
               "UPDATE sales.Inventory SET OnHand = 0;\nEND CATCH\nUPDATE sales.Inventory SET ReorderLevel = 99;", "@a int")

    raised, _ = fail_both(corpus_snapshot, duo, sql, [parameter("@a")], {"a": a})

    assert raised.number == number


@pytest.mark.slow
def test_3_a_rethrow_inside_a_nested_try_body_is_caught_by_that_try_with_the_same_error(corpus_snapshot, duo):
    sql = proc("DECLARE @x int = 0;\nSET @out = 0;\nBEGIN TRY\nSET @x = 1 / @a;\nEND TRY\nBEGIN CATCH\nBEGIN TRY\nTHROW;\n"
               "END TRY\nBEGIN CATCH\nSET @out = ERROR_NUMBER();\nEND CATCH\nEND CATCH\nRETURN @@ERROR;",
               "@a int, @out int OUTPUT")

    _, expected, _ = run_both(corpus_snapshot, duo, sql, A_OUT, {"a": 0, "out": None}, ("out",))

    assert expected["outputs"]["out"] == 8134


@pytest.mark.slow
@pytest.mark.parametrize("case", sorted(RETHROWN))
def test_3_after_a_rethrow_that_ends_the_batch_the_next_batch_reads_0_in_error(corpus_snapshot, duo, case):
    statement, a, number = RETHROWN[case]
    sql = (f"DECLARE @a int = {a};\nDECLARE @x int = 0;\nBEGIN TRY\n{statement}\nEND TRY\nBEGIN CATCH\nTHROW;\nEND CATCH\n"
           "UPDATE sales.Inventory SET ReorderLevel = 99;")

    _, _, ss = run_batch(corpus_snapshot, duo, sql, number)

    assert ss.at_error == 0                       # measured: a system error rethrown leaves 0, not its number


@pytest.mark.slow
def test_3_after_an_error_inside_a_handler_the_next_batch_reads_0_in_error(corpus_snapshot, duo):
    inside = ("DECLARE @z int = 0;\nDECLARE @x int = 0;\nBEGIN TRY\nSET @x = 1 / @z;\nEND TRY\nBEGIN CATCH\n"
              "SET @x = 2 / @z;\nEND CATCH")

    _, _, ss = run_batch(corpus_snapshot, duo, inside, 8134)

    assert ss.at_error == 0


@pytest.mark.slow
def test_3_after_an_error_outside_a_handler_the_next_batch_reads_the_errors_number(corpus_snapshot, duo):
    sql = "DECLARE @z int = 0;\nDECLARE @x int = 0;\nSET @x = 1 / @z;"

    _, _, ss = run_batch(corpus_snapshot, duo, sql, 8134)

    assert ss.at_error == 8134


def divide(ss):
    ss.spark.sql("SELECT 1 / 0").collect()


THROWN = {
    # name: (what raises the handled error, in T-SQL and in the library; what the handler does, both; @@ERROR next)
    "a system error rethrown": ("SELECT 1 / 0;", divide, "THROW;", lambda ss: ss.rethrow(), 0),
    "a system error raised inside the handler": ("SELECT 1 / 0;", divide, "SELECT 1 / 0;", divide, 0),
    "THROW with a number, a message and a state": ("SELECT 1 / 0;", divide, "THROW 50001, 'x', 1;",
                                                   lambda ss: ss.throw(50001, "x", 1), 50001),
    "an error raised by THROW with a number, rethrown": ("THROW 50001, 'x', 1;", lambda ss: ss.throw(50001, "x", 1),
                                                         "THROW;", lambda ss: ss.rethrow(), 0),
    "an error raised by RAISERROR, rethrown": ("RAISERROR('y', 16, 1);", lambda ss: ss.raise_error("y", 16, 1),
                                               "THROW;", lambda ss: ss.rethrow(), 0),
}


@pytest.mark.slow
@pytest.mark.parametrize("case", sorted(THROWN))
def test_3_handling_sets_error_to_0_when_an_error_leaves_it_unless_the_error_is_a_thrown_error(duo, case):
    """Only an error raised by THROW with a number leaves its own number; a rethrow, however the handled error arose, leaves 0."""
    body, raised, in_handler, leave, number = THROWN[case]
    duo.run(f"BEGIN TRY {body} END TRY BEGIN CATCH {in_handler} END CATCH")
    [server] = duo.tsql("SELECT @@ERROR AS err")
    ss = duo.session()
    with ss.try_catch() as t:
        raised(ss)
    assert t.error is not None

    with pytest.raises(Exception):
        with ss.handling(t.error):
            ss.at_error = 12345                      # something else than the answer
            leave(ss)

    assert server["err"] == number
    assert ss.at_error == number


@pytest.mark.slow
def test_3_a_rethrow_in_a_callee_is_caught_by_the_callers_try_with_the_errors_number_severity_state_and_text(
        corpus_snapshot, duo, monkeypatch):
    callee_sql = ("CREATE PROCEDURE sales.uspCallee AS BEGIN\nBEGIN TRY\n"
                  "INSERT sales.Inventory (ProductId, OnHand, ReorderLevel) VALUES (3, 1, 1);\nEND TRY\nBEGIN CATCH\n"
                  "THROW;\nEND CATCH\nEND")
    caller_sql = proc(f"BEGIN TRY\nEXEC sales.uspCallee;\nEND TRY\nBEGIN CATCH\nSET @out = ERROR_NUMBER();\n{READ_BASIC}\nEND CATCH",
                      "@out int OUTPUT", name="uspCaller")
    world(duo)
    duo.tsql(server(callee_sql).replace("sales.", "{s}."))
    expected = on_sql_server(duo, server(caller_sql), {"out": None}, ("out",), name="uspCaller")
    callee, caller, function = define(duo, monkeypatch, corpus_snapshot, callee_sql, [], caller_sql,
                                      [parameter("@out", direction="output")])

    actual = on_target(duo.session(), function, {"out": None}, ("out",))

    assert actual == expected
    assert expected["outputs"]["out"] == 2627
    rows = logged(assert_log_same(duo))
    assert (rows["number"][0], rows["severity"][0]) == (2627, 14)
    assert callee.file.manual_items == [] and caller.file.manual_items == []


THROW_OUTSIDE_A_CATCH = {
    "in the body of a procedure": ("procedure", proc("THROW;\nRETURN 0;")),
    "in a TRY body": ("procedure", proc("BEGIN TRY\nTHROW;\nEND TRY\nBEGIN CATCH\nRETURN 1;\nEND CATCH\nRETURN 0;")),
    "after the CATCH block": ("procedure", proc("BEGIN TRY\nRETURN 2;\nEND TRY\nBEGIN CATCH\nRETURN 1;\nEND CATCH\n"
                                                "THROW;\nRETURN 0;")),
    "in a batch": ("query_batch", "DECLARE @a int = 1;\nTHROW;"),
}


@pytest.mark.parametrize("case", sorted(THROW_OUTSIDE_A_CATCH))
def test_3_a_throw_that_is_not_inside_a_catch_block_is_manual_work_with_a_reason_and_waits_for_nothing(corpus_snapshot, case):
    kind, sql = THROW_OUTSIDE_A_CATCH[case]

    generated = generate_text(corpus_snapshot, sql, kind=kind, name="uspTest" if kind == "procedure" else "load")

    assert generated.layer1.passed, generated.layer1.failures
    assert kinds_of_items(generated) == ["rethrow"]
    [item] = generated.file.manual_items
    assert item.waits_for == () and item.reason.strip() and not TICKET.search(item.reason)
    assert generated.file.fails_when_called


# ---------------------------------------------------------------- 4: what waits or fails whole

def test_4_try_catch_rethrow_and_error_field_are_no_longer_waiting_for_a_ticket():
    for kind in ("try_catch", "rethrow", "error_field"):
        assert kind not in untranslatable.TICKET_BY_KIND, kind
        assert untranslatable.waits_for_kind(kind, generator.handled_kinds()) == ()
    assert {"try_catch", "rethrow", "error_field"} <= generator.handled_kinds()


def test_4_the_statements_beside_it_that_are_not_generated_keep_their_tickets():
    for kind in ("raise_error", "emit_message"):
        assert untranslatable.TICKET_BY_KIND[kind] == "#119"
        assert untranslatable.waits_for_kind(kind, generator.handled_kinds()) == ("#119",)


@pytest.mark.parametrize("where", ["body", "handler"])
def test_4_a_try_around_a_statement_not_generated_yet_makes_the_whole_routine_manual_work(corpus_snapshot, where):
    raising = "RAISERROR('boom', 16, 1);"
    body, handler = (raising, "SET @r = 2;") if where == "body" else ("SET @r = 1 / @a;", raising)
    sql = proc(f"DECLARE @r int = 0;\nBEGIN TRY\n{body}\nEND TRY\nBEGIN CATCH\n{handler}\nEND CATCH\nRETURN @r;", "@a int")

    generated = generate_text(corpus_snapshot, sql, kind="procedure", name="uspTest", parameters=[parameter("@a")])

    assert generated.layer1.passed, generated.layer1.failures
    assert "raise_error" in kinds_of_items(generated)
    assert generated.file.fails_when_called
    assert "ss.try_catch(" not in generated.text and "ss.handling(" not in generated.text


DOOMED = {
    # name: (kind, T-SQL, whether the body calls a generated procedure)
    "an update in the body after BEGIN TRAN": (
        "procedure", "BEGIN TRAN;\nBEGIN TRY\nUPDATE sales.Inventory SET OnHand = OnHand + @a;\nEND TRY\nBEGIN CATCH\n"
                     "SET @r = 1;\nEND CATCH\nCOMMIT;", False),
    "an insert in the body after BEGIN TRAN": (
        "procedure", "BEGIN TRAN;\nBEGIN TRY\n"
                     "INSERT sales.Inventory (ProductId, OnHand, ReorderLevel) VALUES (@a, 1, 1);\nEND TRY\n"
                     "BEGIN CATCH\nSET @r = 1;\nEND CATCH\nCOMMIT;", False),
    "a delete in the body after BEGIN TRAN": (
        "procedure", "BEGIN TRAN;\nBEGIN TRY\nDELETE sales.Inventory WHERE ProductId = @a;\nEND TRY\nBEGIN CATCH\n"
                     "SET @r = 1;\nEND CATCH\nCOMMIT;", False),
    "a BEGIN TRAN and a write inside the body": (
        "procedure", "BEGIN TRY\nBEGIN TRAN;\nUPDATE sales.Inventory SET OnHand = 1;\nCOMMIT;\nEND TRY\nBEGIN CATCH\n"
                     "SET @r = 1;\nEND CATCH", False),
    "a call in the body after BEGIN TRAN": (
        "procedure", "BEGIN TRAN;\nBEGIN TRY\nEXEC sales.uspCallee;\nEND TRY\nBEGIN CATCH\nSET @r = 1;\nEND CATCH\nCOMMIT;",
        True),
    "a write in the body of a trigger, which runs inside a transaction": (
        "trigger", "BEGIN TRY\nINSERT audit.ErrorLog (ProcName, ErrorNumber, ErrorMessage) VALUES (N'a', 1, N'b');\n"
                   "END TRY\nBEGIN CATCH\nSET @r = 1;\nEND CATCH", False),
}
NOT_DOOMED = {
    "a write in the body with no transaction": (
        "procedure", "BEGIN TRY\nUPDATE sales.Inventory SET OnHand = OnHand + @a;\nEND TRY\nBEGIN CATCH\nSET @r = 1;\n"
                     "END CATCH", False),
    "a call in the body with no transaction": (
        "procedure", "BEGIN TRY\nEXEC sales.uspCallee;\nEND TRY\nBEGIN CATCH\nSET @r = 1;\nEND CATCH", True),
    "a transaction and only assignments in the body": (
        "procedure", "BEGIN TRAN;\nBEGIN TRY\nSET @r = 100 / @a;\nEND TRY\nBEGIN CATCH\nSET @r = 2;\nEND CATCH\nCOMMIT;",
        False),
    "a transaction and the write only in the handler": (
        "procedure", "BEGIN TRAN;\nBEGIN TRY\nSET @r = 100 / @a;\nEND TRY\nBEGIN CATCH\n"
                     "UPDATE sales.Inventory SET OnHand = 0;\nEND CATCH\nCOMMIT;", False),
    "a BEGIN TRAN in the body and nothing written or called": (
        "procedure", "BEGIN TRY\nBEGIN TRAN;\nSET @r = 1;\nCOMMIT;\nEND TRY\nBEGIN CATCH\nSET @r = 2;\nEND CATCH", False),
    "a trigger whose body writes nothing and calls nothing": (
        "trigger", "BEGIN TRY\nSET @r = 100 / @r;\nEND TRY\nBEGIN CATCH\nSET @r = 2;\nEND CATCH", False),
}


def generate_doomed_case(corpus_snapshot, kind: str, body: str, calls: bool):
    callee_sql = "CREATE PROCEDURE sales.uspCallee AS BEGIN\nRETURN 1;\nEND"
    snapshot = synthetic_module(corpus_snapshot, callee_sql, kind="procedure", name="uspCallee")[0].snapshot
    in_project = {"RetailSample.sales.uspCallee": "procedure"} if calls else None
    if kind == "trigger":
        sql = f"CREATE TRIGGER sales.trTest ON sales.[Order] AFTER UPDATE AS BEGIN\nDECLARE @r int = 0;\n{body}\nEND"
        return generate_text(corpus_snapshot, sql, kind="trigger", name="trTest", table="RetailSample.sales.Order",
                             timing="AFTER", events=("UPDATE",))
    sql = proc(f"DECLARE @r int = 0;\n{body}", "@a int")
    return generate_text(snapshot if calls else corpus_snapshot, sql, kind="procedure", name="uspTest",
                         parameters=[parameter("@a")], generated_in_project=in_project)


@pytest.mark.parametrize("case", sorted(DOOMED))
def test_4_a_try_whose_body_writes_or_calls_while_a_transaction_may_be_open_waits_for_doomed_transactions(
        corpus_snapshot, case):
    kind, body, calls = DOOMED[case]

    generated = generate_doomed_case(corpus_snapshot, kind, body, calls)

    assert generated.layer1.passed, generated.layer1.failures
    [item] = manual_try_items(generated)
    assert item.waits_for == ("#113",)
    assert item.reason.strip() and not TICKET.search(item.reason)
    assert generated.file.fails_when_called


def test_4_a_try_refused_for_doomed_transactions_still_reports_the_statements_inside_it_that_are_manual_themselves(
        corpus_snapshot):
    body = ("BEGIN TRAN;\nBEGIN TRY\nUPDATE sales.Inventory SET OnHand = OnHand + @a;\nRAISERROR('x', 16, 1);\nEND TRY\n"
            "BEGIN CATCH\nSET @r = 1;\nEND CATCH\nCOMMIT;")

    generated = generate_doomed_case(corpus_snapshot, "procedure", body, False)

    kinds = {n.id: n.kind for n in generated.artefact.nodes()}
    reported = sorted(kinds[m.node] for m in generated.file.manual_items)
    assert reported == ["raise_error", "try_catch"], reported
    assert {m.waits_for for m in generated.file.manual_items} == {("#113",), ("#119",)}


def test_4_a_handler_that_writes_in_a_transaction_is_generated_and_the_report_says_what_a_batch_ending_error_would_do(
        corpus_snapshot):
    body = ("BEGIN TRAN;\nBEGIN TRY\nSET @r = 100 / @a;\nEND TRY\nBEGIN CATCH\nUPDATE sales.Inventory SET OnHand = 0;\n"
            "END CATCH\nCOMMIT;")

    generated = generate_doomed_case(corpus_snapshot, "procedure", body, False)

    assert generated.file.manual_items == []
    assert any("doomed the transaction" in a and "batch" in a for a in generated.file.assumptions)


@pytest.mark.parametrize("case", sorted(NOT_DOOMED))
def test_4_any_other_try_is_generated_and_not_refused_for_doomed_transactions(corpus_snapshot, case):
    kind, body, calls = NOT_DOOMED[case]

    generated = generate_doomed_case(corpus_snapshot, kind, body, calls)

    assert generated.layer1.passed, generated.layer1.failures
    assert generated.file.manual_items == [] and not generated.file.fails_when_called
    assert "ss.try_catch()" in generated.text


# ---------------------------------------------------------------- 5: the report

def lines_with_difference(generated, entry: str) -> set[int]:
    return {n.span.start_line for n in generated.artefact.nodes() if generated.file.differences.get(n.id) == entry}


REPORT_BODY = ("DECLARE @m int = @n + 1;\nBEGIN TRY\nSET @m = @n + 2;\nEND TRY\nBEGIN CATCH\nSET @m = @n + 3;\nEND CATCH\n"
               "SET @m = @n + 4;")


@pytest.mark.parametrize("kind", ["procedure", "query_batch"])
def test_5_a_statement_in_a_try_body_has_no_silent_difference_7_2_and_those_in_a_handler_and_outside_keep_it(
        corpus_snapshot, kind):
    if kind == "procedure":
        sql, parameters = proc(f"{REPORT_BODY}\nRETURN @m;", "@n int"), [parameter("@n")]
    else:
        sql, parameters = f"DECLARE @n int = 5;\n{REPORT_BODY}", []
    generated = generate_text(corpus_snapshot, sql, kind=kind, name="uspTest" if kind == "procedure" else "load",
                              parameters=parameters)
    lines = sql.split("\n")

    marked = lines_with_difference(generated, "7.2")

    assert generated.layer1.passed, generated.layer1.failures
    assert generated.file.manual_items == []
    assert lines.index("SET @m = @n + 2;") + 1 not in marked                    # in the TRY body: its error goes to the CATCH
    assert {lines.index("DECLARE @m int = @n + 1;") + 1, lines.index("SET @m = @n + 3;") + 1,
            lines.index("SET @m = @n + 4;") + 1} <= marked
    assert not {lines.index("BEGIN TRY") + 1, lines.index("BEGIN CATCH") + 1} & marked


def reading_error(body: str) -> str:
    return proc(f"DECLARE @m int = 0;\nDECLARE @e int = 0;\n{body}\nRETURN @e;", "@n int")


NOT_GUARDED = {
    "@@ERROR read in the handler": "BEGIN TRY\nSET @m = @n + 1;\nEND TRY\nBEGIN CATCH\nSET @e = @@ERROR;\nEND CATCH",
    "@@ERROR read after the TRY": "BEGIN TRY\nSET @m = @n + 1;\nEND TRY\nBEGIN CATCH\nSET @m = 0;\nEND CATCH\n"
                                  "IF @@ERROR <> 0 SET @e = 1;",
    "@@ERROR and ERROR_NUMBER() read in the handler and @@ERROR after it": (
        "BEGIN TRY\nSET @m = @n + 1;\nSET @m = @m * 2;\nEND TRY\nBEGIN CATCH\nSET @e = ERROR_NUMBER();\n"
        "SET @m = @@ERROR;\nEND CATCH\nIF @@ERROR <> 0 SET @e = 1;"),
    "two TRY blocks": "BEGIN TRY\nSET @m = @n + 1;\nEND TRY\nBEGIN CATCH\nSET @e = 5;\nEND CATCH\n"
                      "BEGIN TRY\nSET @m = @n + 2;\nEND TRY\nBEGIN CATCH\nSET @e = @@ERROR;\nEND CATCH",
}
GUARDED = {
    "a statement before the TRY that could fail": "SET @m = @n + 1;\nBEGIN TRY\nSET @m = @n + 2;\nEND TRY\n"
                                                  "BEGIN CATCH\nSET @e = @@ERROR;\nEND CATCH",
    "a statement in the handler that could fail": "BEGIN TRY\nSET @m = @n + 2;\nEND TRY\nBEGIN CATCH\nSET @m = @n + 3;\n"
                                                  "END CATCH\nSET @e = @@ERROR;",
    "a statement after the TRY that could fail": "BEGIN TRY\nSET @m = @n + 2;\nEND TRY\nBEGIN CATCH\nSET @e = @@ERROR;\n"
                                                 "END CATCH\nSET @m = @n + 4;",
    "a rethrow in the handler, which can fail": "BEGIN TRY\nSET @m = @n + 2;\nEND TRY\nBEGIN CATCH\nTHROW;\nEND CATCH\n"
                                                "IF @@ERROR <> 0 SET @e = 1;",
}


@pytest.mark.parametrize("case", sorted(NOT_GUARDED))
def test_5_reading_error_needs_no_guards_when_every_statement_that_could_fail_is_in_a_try_body(corpus_snapshot, case):
    generated = generate_text(corpus_snapshot, reading_error(NOT_GUARDED[case]), kind="procedure", name="uspTest",
                              parameters=[parameter("@n")])

    assert generated.layer1.passed, generated.layer1.failures
    assert generated.file.manual_items == [] and not generated.file.fails_when_called
    assert "ss.try_catch()" in generated.text


@pytest.mark.parametrize("case", sorted(GUARDED))
def test_5_reading_error_still_needs_guarded_statements_for_a_statement_outside_a_try_body_that_could_fail(
        corpus_snapshot, case):
    generated = generate_text(corpus_snapshot, reading_error(GUARDED[case]), kind="procedure", name="uspTest",
                              parameters=[parameter("@n")])

    assert generated.layer1.passed, generated.layer1.failures
    assert generated.file.fails_when_called
    assert any("@@ERROR" in m.reason or "guarded" in m.reason for m in generated.file.manual_items)
    assert all(m.waits_for == ("#120",) for m in generated.file.manual_items)


# ---------------------------------------------------------------- 6: the implicit return code

# A procedure that ends without `RETURN <expression>` (it falls off its end, or does a bare RETURN) returns 0, or -(S - 10) for
# the highest severity S above 10 among the errors of its own statements (measured on SQL Server).
TRY_DIV = "BEGIN TRY\nSET @x = 100 / @b;\nEND TRY\nBEGIN CATCH\nSET @x = 1;\nEND CATCH"
TRY_DUP = f"BEGIN TRY\n{INSERT_A}\nEND TRY\nBEGIN CATCH\nSET @x = 2;\nEND CATCH"
TWO_PARAMETERS = [parameter("@a"), parameter("@b")]
IMPLICIT = {
    # name: (the body after DECLARE @x, the arguments, the return code)
    "a caught division by zero": (TRY_DIV, {"a": 60, "b": 0}, -6),
    "the same with no error": (TRY_DIV, {"a": 60, "b": 5}, 0),
    "a caught duplicate key": (TRY_DUP, {"a": 2, "b": 1}, -4),
    "the same with no error again": (TRY_DUP, {"a": 61, "b": 1}, 0),
    "a duplicate key and then a division by zero, both caught": (f"{TRY_DUP}\n{TRY_DIV}", {"a": 2, "b": 0}, -6),
    "a division by zero and then a duplicate key, both caught": (f"{TRY_DIV}\n{TRY_DUP}", {"a": 2, "b": 0}, -6),
    "a statement after the catch that succeeds": (f"{TRY_DIV}\nSET @x = @x + 1;", {"a": 60, "b": 0}, -6),
    "a bare RETURN after a catch": (f"{TRY_DIV}\nSET @x = 2;\nRETURN;", {"a": 60, "b": 0}, -6),
    "a bare RETURN with no error": (f"{TRY_DIV}\nSET @x = 2;\nRETURN;", {"a": 60, "b": 3}, 0),
    "an explicit RETURN 0 after a catch": (f"{TRY_DIV}\nRETURN 0;", {"a": 60, "b": 0}, 0),
    "an explicit RETURN of an expression after a catch": (f"{TRY_DIV}\nRETURN @x + 40;", {"a": 60, "b": 0}, 41),
}


@pytest.mark.slow
@pytest.mark.parametrize("case", sorted(IMPLICIT))
def test_6_a_procedure_that_ends_without_a_return_value_returns_minus_the_highest_severity_above_10_less_10(
        corpus_snapshot, duo, case):
    body, arguments, code = IMPLICIT[case]
    sql = proc(f"DECLARE @x int = 0;\n{body}", "@a int, @b int")

    _, expected, _ = run_both(corpus_snapshot, duo, sql, TWO_PARAMETERS, arguments)

    assert expected["return_code"] == code


@pytest.mark.slow
def test_6_an_error_raised_in_a_called_procedure_and_caught_by_the_caller_does_not_count_for_the_caller(
        corpus_snapshot, duo, monkeypatch):
    callee_sql = "CREATE PROCEDURE sales.uspCallee AS BEGIN\nDECLARE @y int = 0;\nSET @y = 100 / @y;\nEND"
    caller_sql = proc("DECLARE @x int = 0;\nBEGIN TRY\nEXEC sales.uspCallee;\nEND TRY\nBEGIN CATCH\nSET @x = 1;\nEND CATCH",
                      name="uspCaller")
    world(duo)
    duo.tsql(server(callee_sql).replace("sales.", "{s}."))
    expected = on_sql_server(duo, server(caller_sql), {}, name="uspCaller")
    callee, caller, function = define(duo, monkeypatch, corpus_snapshot, callee_sql, [], caller_sql, [])

    actual = on_target(duo.session(), function, {})

    assert actual == expected == {"return_code": 0, "outputs": {}}
    assert callee.file.manual_items == [] and caller.file.manual_items == []


def caught(raising):
    def steps(ss):
        with ss.try_catch():
            raising(ss)
    return steps


def two(first, second):
    def steps(ss):
        caught(first)(ss)
        caught(second)(ss)
    return steps


def sixteen(ss):
    ss.raise_error("a", 16, 1)


def fourteen(ss):
    ss.raise_error("a", 14, 1)


def after_a_catch_a_success(ss):
    caught(sixteen)(ss)
    ss.statement_done(1)


def a_caught_error_in_a_callee(ss):
    with ss.try_catch():
        with ss.scope("sales.pBookCallee", procedure_call=True):
            sixteen(ss)


def tsql_try(statement: str) -> str:
    return f"BEGIN TRY\n{statement}\nEND TRY\nBEGIN CATCH\nDECLARE @x int = 1;\nEND CATCH"


BOOKKEEPING = {
    # name: (the T-SQL body, the same in calls on the session, the return code)
    "severity 16 caught": (tsql_try("RAISERROR('a', 16, 1);"), caught(sixteen), -6),
    "severity 14 caught": (tsql_try("RAISERROR('a', 14, 1);"), caught(fourteen), -4),
    "a message of severity 10": ("RAISERROR('a', 10, 1);", lambda ss: ss.raise_error("a", 10, 1), 0),
    "severity 14 and then 16": (tsql_try("RAISERROR('a', 14, 1);") + "\n" + tsql_try("RAISERROR('a', 16, 1);").replace(
        "@x", "@y"), two(fourteen, sixteen), -6),
    "severity 16 and then 14": (tsql_try("RAISERROR('a', 16, 1);") + "\n" + tsql_try("RAISERROR('a', 14, 1);").replace(
        "@x", "@y"), two(sixteen, fourteen), -6),
    "a thrown error": (tsql_try("THROW 50001, 'x', 1;"), caught(lambda ss: ss.throw(50001, "x", 1)), -6),
    "a division by zero": (tsql_try("DECLARE @z int = 0;\nSET @z = 1 / @z;"), caught(lambda ss: ss.spark.sql("SELECT 1 / 0").collect()), -6),
    "a statement after the catch that succeeds": (tsql_try("RAISERROR('a', 16, 1);") + "\nDECLARE @z int = 2;",
                                                  after_a_catch_a_success, -6),
    "an error caught that was raised in a called procedure": (tsql_try("EXEC {s}.pBookCallee;"),
                                                              a_caught_error_in_a_callee, 0),
}


@pytest.mark.slow
@pytest.mark.parametrize("case", sorted(BOOKKEEPING))
def test_6_a_scope_keeps_the_highest_severity_above_10_of_the_errors_made_in_it_and_result_gives_the_implicit_code(
        duo, case):
    body, steps, code = BOOKKEEPING[case]
    duo.tsql("CREATE PROCEDURE {s}.pBookCallee AS RAISERROR('c', 16, 1)")
    duo.tsql(f"CREATE PROCEDURE {{s}}.pBook AS BEGIN\n{body}\nEND")
    [server] = duo.tsql("DECLARE @rc int; EXEC @rc = {s}.pBook; SELECT @rc AS rc")
    ss = duo.session()

    with ss.scope("sales.pBook", procedure_call=True):
        steps(ss)
        result = ss.result(0, {}, [], implicit=True)

    assert server["rc"] == code == result.return_code


@pytest.mark.slow
@pytest.mark.parametrize("value", [0, 7])
def test_6_an_explicit_return_value_is_given_as_it_is_after_a_caught_error(duo, value):
    duo.tsql(f"CREATE PROCEDURE {{s}}.pBook AS BEGIN\n{tsql_try('RAISERROR(' + chr(39) + 'a' + chr(39) + ', 16, 1);')}\n"
             f"RETURN {value};\nEND")
    [server] = duo.tsql("DECLARE @rc int; EXEC @rc = {s}.pBook; SELECT @rc AS rc")
    ss = duo.session()

    with ss.scope("sales.pBook", procedure_call=True):
        caught(sixteen)(ss)
        result = ss.result(value, {}, [])

    assert server["rc"] == value == result.return_code
