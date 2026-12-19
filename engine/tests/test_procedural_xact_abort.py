"""Procedural generation, `SET XACT_ABORT` (issue #139, spec section 6, ADR 0004): it is generated in procedures, triggers and query
batches, a routine's change is back when it ends, and with it ON an error that no TRY catches ends the batch and rolls back the
whole transaction, at every depth.

SQL Server is the oracle: each generated procedure or batch runs on the sandbox's local Spark against scratch tables, the same T-SQL
runs on SQL Server against the same tables, and the tables, `@@TRANCOUNT`, `@@ROWCOUNT`, `@@ERROR`, `@@OPTIONS & 16384` and the error
raised are compared. Generated code stops at the first error where SQL Server with XACT_ABORT OFF goes on (ADR 0004), so a failing
statement is always the last one that runs. Test names start with the number of the acceptance criterion they check."""
import pytest

import migrt_spark as lib
from generation_helpers import generate_text
from lowering_helpers import parameter
from support_harness import C, assert_same_error, error_of
from test_procedural_errors import generate_doomed_case, lines_with_difference, manual_try_items
from test_procedural_generation import PRELUDES, on_sql_server, on_target, procedure
from test_procedural_transactions import TICKET, generated_batch
from test_procedural_writes import assert_inventory_same, bound, define, generated_procedure, proc, world

from migrt.targets.pyspark import generator, untranslatable

XACT_ABORT = 16384                       # the bit of @@OPTIONS


def generated_script(corpus_snapshot, duo, sql: str):
    """Every batch of the script generated from `sql`, as functions of session state."""
    generated = generate_text(corpus_snapshot, sql, kind="query_batch", name="load")
    assert generated.layer1.passed, generated.layer1.failures
    assert generated.file.manual_items == [] and not generated.file.fails_when_called
    namespace: dict = {}
    exec(compile(bound(duo, generated.text), "load.py", "exec"), namespace)
    return generated, namespace["BATCHES"]


def stripped(generated) -> list[str]:
    return [line.strip() for line in generated.text.splitlines()]


def server_options(duo, statement: str) -> int:
    """The XACT_ABORT bit after `statement`, in the one SQL Server session that carries the setting from batch to batch."""
    return duo.tsql(statement + "; SELECT @@OPTIONS & 16384 AS o")[0]["o"]


# ---------------------------------------------------------------- 1: generated, and what it leaves

def test_1_set_abort_on_error_is_handled_and_no_longer_waits_for_a_ticket():
    assert "set_abort_on_error" not in untranslatable.TICKET_BY_KIND
    assert untranslatable.waits_for_kind("set_abort_on_error", generator.handled_kinds()) == ()
    assert "set_abort_on_error" in generator.handled_kinds()


BODY = "DECLARE @m int = 1;\nSET XACT_ABORT ON;\nSET @m = 2;\nSET XACT_ABORT OFF;\nSET XACT_ABORT ON;"
ROUTINES = {
    "a procedure": ("procedure", f"CREATE PROCEDURE sales.uspTest AS BEGIN\n{BODY}\nRETURN 0;\nEND", {}),
    "a query batch": ("query_batch", BODY, {}),
    "a trigger": ("trigger", f"CREATE TRIGGER sales.trTest ON sales.[Order] AFTER UPDATE AS BEGIN\n{BODY}\nEND",
                  {"table": "RetailSample.sales.Order", "timing": "AFTER", "events": ("UPDATE",)}),
}


@pytest.mark.parametrize("case", sorted(ROUTINES))
def test_1_set_xact_abort_is_generated_as_a_session_call_followed_by_statement_done_and_cannot_fail(corpus_snapshot, case):
    kind, sql, more = ROUTINES[case]

    generated = generate_text(corpus_snapshot, sql, kind=kind, name="trTest" if kind == "trigger" else "uspTest", **more)

    assert generated.layer1.passed, generated.layer1.failures
    assert generated.file.manual_items == [] and not generated.file.fails_when_called
    lines = stripped(generated)
    calls = [i for i, line in enumerate(lines) if line.startswith("ss.set_xact_abort(")]
    assert [lines[i] for i in calls] == ["ss.set_xact_abort(True)", "ss.set_xact_abort(False)", "ss.set_xact_abort(True)"]
    assert all(lines[i + 1] == "ss.statement_done(0)" for i in calls)
    text = sql.split("\n")
    for number, line in enumerate(text, start=1):
        if "XACT_ABORT" in line:                            # a statement that cannot fail: no line said, no silent difference
            assert f"ss.statement_line = {number}" not in generated.text
            assert number not in lines_with_difference(generated, "7.2")


@pytest.mark.slow
@pytest.mark.parametrize("reads", ["@@ROWCOUNT", "@@ERROR"])
@pytest.mark.parametrize("prelude", sorted(PRELUDES))
@pytest.mark.parametrize("value", ["ON", "OFF"])
def test_1_set_xact_abort_in_a_procedure_leaves_in_rowcount_and_error_what_sql_server_does(
        corpus_snapshot, duo, value, prelude, reads):
    sql = f"CREATE PROCEDURE sales.uspTest @pre int = 0 AS BEGIN\nSET XACT_ABORT {value};\nRETURN {reads};\nEND"
    file, function = procedure(corpus_snapshot, sql, [parameter("@pre")])
    statement_text, (rows, error) = PRELUDES[prelude]
    expected = on_sql_server(duo, sql, {}, prelude=statement_text, expected_errors=(50000,) if error else ())
    ss = duo.session()
    ss.rowcount, ss.at_error = rows, error

    assert on_target(ss, function, {}) == expected
    assert file.file.manual_items == []
    assert expected["return_code"] == 0                  # the statement leaves 0 in both: not the prelude's value


@pytest.mark.slow
@pytest.mark.parametrize("prelude", sorted(PRELUDES))
@pytest.mark.parametrize("value", ["ON", "OFF"])
def test_1_set_xact_abort_in_a_batch_leaves_in_rowcount_and_error_what_sql_server_does(corpus_snapshot, duo, value, prelude):
    statement_text, (rows, error) = PRELUDES[prelude]
    generated, batch = generated_batch(corpus_snapshot, duo, f"SET XACT_ABORT {value};")
    assert generated.file.manual_items == []
    [seen], errors = duo.run(statement_text + f" SET XACT_ABORT {value}; SELECT @@ROWCOUNT AS rc, @@ERROR AS err")
    assert [e.number for e in errors] == ([50000] if error else [])
    ss = duo.session()
    ss.rowcount, ss.at_error = rows, error

    batch(ss)

    assert (ss.rowcount, ss.at_error) == (seen["rc"], seen["err"]) == (0, 0)


# ---------------------------------------------------------------- 2: back when the routine ends

def table_t(duo):
    duo.table("T", [C("Id", "int", nullable=False), C("V", "int")], primary_key=("Id",))
    duo.tsql("INSERT {s}.T VALUES (1, 10)")
    ss = duo.session()
    ss.insert_values(duo.target("T"), [{"Id": 1, "V": 10}])
    return ss


def duplicate(ss, duo) -> None:
    ss.insert_values(duo.target("T"), [{"Id": 1, "V": 99}])             # 2627: ends the statement


@pytest.mark.slow
@pytest.mark.parametrize("caller", [True, False])
@pytest.mark.parametrize("how", ["return", "error caught by the caller", "error not caught"])
def test_2_a_scope_leaves_the_callers_xact_abort_back_by_return_and_by_error(duo, caller, how):
    ss = table_t(duo)
    callee = not caller                                                  # the callee sets the other value
    word, caller_word = ("ON" if callee else "OFF"), ("ON" if caller else "OFF")
    duo.tsql(f"CREATE PROCEDURE {{s}}.pSet AS BEGIN SET XACT_ABORT {word}; END")
    duo.tsql(f"CREATE PROCEDURE {{s}}.pFail AS BEGIN SET XACT_ABORT {word}; INSERT {{s}}.T VALUES (1, 99); END")
    duo.tsql(f"SET XACT_ABORT {caller_word}")
    if how == "return":
        expected = server_options(duo, "EXEC {s}.pSet")
    elif how == "error caught by the caller":
        expected = server_options(duo, "DECLARE @d int; BEGIN TRY EXEC {s}.pFail; END TRY BEGIN CATCH SET @d = 1; END CATCH")
    else:
        _, errors = duo.run("EXEC {s}.pFail")
        assert errors[0].number == 2627
        expected = duo.tsql("SELECT @@OPTIONS & 16384 AS o")[0]["o"]
    assert expected == (XACT_ABORT if caller else 0)                     # SQL Server restores the caller's value
    ss.set_xact_abort(caller)

    def call():
        with ss.scope("sales.pFail" if how != "return" else "sales.pSet", procedure_call=True):
            ss.set_xact_abort(callee)
            assert ss.xact_abort is callee
            if how != "return":
                duplicate(ss, duo)

    if how == "return":
        call()
    elif how == "error caught by the caller":
        with ss.try_catch() as caught:
            call()
        assert caught.error is not None and caught.error.number == 2627
    else:
        assert error_of(call).number == 2627

    assert ss.xact_abort is caller and bool(expected) is caller


def callee_called_in_a_caller(corpus_snapshot, duo, monkeypatch, caller_set: str, callee_set: str):
    """A caller that opens a transaction, writes, calls a callee that only sets XACT_ABORT, and fails in its last statement
    (a duplicate key). Gives SQL Server's error and the numbers after it, the target's, and the tables compared."""
    world(duo)
    callee_sql = proc(f"{callee_set}\nDECLARE @q int = 1;", name="uspCallee")
    caller_sql = proc(f"{caller_set}\nUPDATE sales.Inventory SET OnHand = OnHand + 5 WHERE ProductId = 4;\nBEGIN TRAN;\n"
                      "UPDATE sales.Inventory SET OnHand = OnHand + 2 WHERE ProductId = 3;\nEXEC sales.uspCallee;\n"
                      "INSERT sales.Inventory (ProductId, OnHand, ReorderLevel) VALUES (3, 5, 5);", name="uspCaller")
    callee, caller, function = define(duo, monkeypatch, corpus_snapshot, callee_sql, [], caller_sql, [])
    assert callee.file.manual_items == [] and caller.file.manual_items == []
    duo.tsql(callee_sql.replace("sales.", "{s}."))
    duo.tsql(caller_sql.replace("sales.", "{s}."))
    ss = duo.session()

    raised = assert_same_error(duo, "EXEC {s}.uspCaller", lambda: function(ss))

    assert raised.number == 2627
    [server] = duo.tsql("SELECT @@TRANCOUNT AS tc")
    assert ss.trancount == server["tc"]
    assert_inventory_same(duo)
    return server["tc"]


@pytest.mark.slow
@pytest.mark.parametrize("caller_set, callee_set, rolled_back", [
    ("SET XACT_ABORT ON;", "SET XACT_ABORT ON;", True),
    ("SET XACT_ABORT ON;", "SET XACT_ABORT OFF;", True),       # the callee's OFF is gone when it ends
    ("SET XACT_ABORT OFF;", "SET XACT_ABORT ON;", False),      # and so is its ON
    ("SET XACT_ABORT OFF;", "SET XACT_ABORT OFF;", False),
])
def test_2_a_callee_that_sets_xact_abort_does_not_change_what_the_callers_later_error_does(
        corpus_snapshot, duo, monkeypatch, caller_set, callee_set, rolled_back):
    transactions = callee_called_in_a_caller(corpus_snapshot, duo, monkeypatch, caller_set, callee_set)

    assert transactions == (0 if rolled_back else 1)


@pytest.mark.slow
def test_2_a_batchs_set_xact_abort_lasts_for_the_session_so_a_later_batch_sees_it(corpus_snapshot, duo):
    script = "SET XACT_ABORT ON;\nGO\nDECLARE @n int = 1;\nGO\nSET XACT_ABORT OFF;\nGO\nDECLARE @n int = 2;"
    generated, batches = generated_script(corpus_snapshot, duo, script)
    expected = [server_options(duo, text) for text in
                ["SET XACT_ABORT ON", "DECLARE @n int = 1", "SET XACT_ABORT OFF", "DECLARE @n int = 2"]]
    ss = duo.session()
    seen = []

    for batch in batches:
        batch(ss)
        seen.append(ss.xact_abort)

    assert len(batches) == 4
    assert seen == [bool(o) for o in expected] == [True, True, False, False]


@pytest.mark.slow
def test_2_batch_leaves_xact_abort_and_options_alone(duo):
    ss = table_t(duo)
    with ss.batch():
        ss.set_xact_abort(True)
        ss.set_option("NOCOUNT", True)
    assert (ss.xact_abort, ss.options["NOCOUNT"]) == (True, True)

    with pytest.raises(lib.TsqlError):
        with ss.batch():
            ss.set_xact_abort(False)
            ss.set_option("NOCOUNT", False)
            duplicate(ss, duo)
    assert (ss.xact_abort, ss.options["NOCOUNT"]) == (False, False)


# ---------------------------------------------------------------- 3: an error no TRY catches ends the batch and rolls back

def error_in_library(ss, duo, form: str, in_try: bool) -> None:
    """The error of a duplicate key leaving a scope or a batch, with a TRY around the scope or inside the batch."""
    def inner():
        with (ss.scope("sales.pDup", procedure_call=True) if form == "scope" else ss.batch()):
            if form == "batch" and in_try:
                with ss.try_catch() as caught:
                    duplicate(ss, duo)
                assert caught.error is not None
            else:
                duplicate(ss, duo)

    if form == "scope" and in_try:
        with ss.try_catch() as caught:
            inner()
        assert caught.error is not None
    else:
        inner()


def error_on_sql_server(duo, form: str, in_try: bool) -> tuple[list[int], dict | None]:
    """The numbers of the errors, and for a caught error what the batch itself reads at its end: a batch that ends with a
    doomed transaction (an error caught under XACT_ABORT ON) has it rolled back by SQL Server, so the next batch reads 0."""
    duo.tsql("CREATE PROCEDURE {s}.pDup AS BEGIN INSERT {s}.T VALUES (1, 99); END")
    failing = "EXEC {s}.pDup" if form == "scope" else "INSERT {s}.T VALUES (1, 99)"
    failing = f"BEGIN TRY {failing}; END TRY BEGIN CATCH SET @d = 1; END CATCH" if in_try else failing
    rows, errors = duo.run(f"DECLARE @d int; BEGIN TRAN; INSERT {{s}}.T VALUES (2, 20); {failing}"
                           + ("; SELECT @@TRANCOUNT AS tc, (SELECT COUNT(*) FROM {s}.T) AS n" if in_try else ""))
    return [e.number for e in errors], (rows[0] if in_try else None)


@pytest.mark.slow
@pytest.mark.parametrize("in_try", [False, True], ids=["no TRY", "a TRY catches it"])
@pytest.mark.parametrize("on", [True, False], ids=["XACT_ABORT ON", "XACT_ABORT OFF"])
@pytest.mark.parametrize("form", ["scope", "batch"])
def test_3_an_error_leaving_a_scope_or_a_batch_rolls_the_whole_transaction_back_only_with_xact_abort_on_and_no_try(
        duo, form, on, in_try):
    ss = table_t(duo)
    duo.tsql(f"SET XACT_ABORT {'ON' if on else 'OFF'}")
    errors, inside = error_on_sql_server(duo, form, in_try)
    if inside is not None:
        server, expected_rows = inside, [(1, 10), (2, 20)]
        assert server["n"] == 2                                 # nothing is undone inside a TRY, doomed or not
    else:
        [server] = duo.tsql("SELECT @@TRANCOUNT AS tc")
        expected_rows = duo.sql_rows("T", ["Id", "V"], "Id")
    rolled_back = on and not in_try
    assert server["tc"] == (0 if rolled_back else 1)
    assert expected_rows == ([(1, 10)] if rolled_back else [(1, 10), (2, 20)])
    ss.set_xact_abort(on)
    ss.begin_transaction()
    ss.insert_values(duo.target("T"), [{"Id": 2, "V": 20}])

    if in_try:
        assert errors == ([3998] if on else [])                 # SQL Server ends the doomed transaction at the end of the batch
        error_in_library(ss, duo, form, in_try)
    else:
        assert errors[0] == 2627
        assert error_of(lambda: error_in_library(ss, duo, form, in_try)).number == 2627

    assert ss.trancount == server["tc"]
    assert duo.delta_rows("T", ["Id", "V"], "Id") == expected_rows
    assert ss.xact_abort is on


@pytest.mark.slow
@pytest.mark.parametrize("form", ["scope", "batch"])
def test_3_an_exception_that_is_not_an_error_of_the_source_does_not_roll_the_transaction_back(duo, form):
    ss = table_t(duo)
    ss.set_xact_abort(True)
    ss.begin_transaction()
    ss.insert_values(duo.target("T"), [{"Id": 2, "V": 20}])

    with pytest.raises(RuntimeError):
        with (ss.scope("sales.pBug", procedure_call=True) if form == "scope" else ss.batch()):
            raise RuntimeError("a bug of the generated code")            # not an error of the source

    assert ss.trancount == 1
    assert duo.delta_rows("T", ["Id", "V"], "Id") == [(1, 10), (2, 20)]


# 3, generated: the failing statements that end the statement, each the last that runs
FAILING = {
    "a duplicate key": ("INSERT sales.Inventory (ProductId, OnHand, ReorderLevel) VALUES (2, 5, 5);", 2627),
    "a check constraint": ("UPDATE sales.Inventory SET OnHand = OnHand - 4 WHERE ProductId = 2;", 547),
    "a division by zero": ("SET @x = 100 / @z;", 8134),
}
TOP = "DECLARE @x int = 0;\nDECLARE @z int = 0;\n"
KEPT = "UPDATE sales.Inventory SET ReorderLevel = ReorderLevel + 7 WHERE ProductId = 1;\n"        # before the transaction
OPENED = ("BEGIN TRAN;\nUPDATE sales.Inventory SET OnHand = OnHand + 5 WHERE ProductId = 4;\n"
          "UPDATE sales.Inventory SET ReorderLevel = ReorderLevel + 3 WHERE ProductId = 3;\n")   # inside it, undone by the error
# placement: (what the routine or routines are, XACT_ABORT as the statements say it, the failing statement)
GENERATED = [
    ("own", "ON", "a duplicate key"), ("own", "ON", "a check constraint"), ("own", "ON", "a division by zero"),
    ("own", "OFF", "a check constraint"),
    ("caller set", "ON", "a duplicate key"), ("caller set", "OFF", "a division by zero"),
    ("callee set", "ON", "a check constraint"), ("callee set", "ON", "a division by zero"), ("callee set", "OFF", "a duplicate key"),
    ("batch", "ON", "a duplicate key"), ("batch", "ON", "a check constraint"), ("batch", "ON", "a division by zero"),
    ("batch", "OFF", "a division by zero"),
    ("later batch", "ON", "a check constraint"),
]


@pytest.mark.slow
@pytest.mark.parametrize("placement, word, failing", GENERATED, ids=[" ".join(c) for c in GENERATED])
def test_3_an_error_no_try_catches_rolls_back_with_xact_abort_on_and_leaves_the_transaction_open_with_it_off(
        corpus_snapshot, duo, monkeypatch, placement, word, failing):
    statement, number = FAILING[failing]
    world(duo)
    ss = duo.session()
    if placement in ("batch", "later batch"):
        first = f"SET XACT_ABORT {word};\nGO\n" if placement == "later batch" else ""
        sql = first + TOP + ("" if first else f"SET XACT_ABORT {word};\n") + KEPT + OPENED + statement
        _, batches = generated_script(corpus_snapshot, duo, sql)
        texts = [b.replace("sales.", "{s}.") for b in sql.split("\nGO\n")]
        for batch, text in zip(batches[:-1], texts[:-1]):
            duo.tsql(text)
            batch(ss)
        raised = assert_same_error(duo, texts[-1], lambda: batches[-1](ss))
    elif placement == "own":
        sql = proc(TOP + f"SET XACT_ABORT {word};\n" + KEPT + OPENED + statement)
        _, function = generated_procedure(corpus_snapshot, duo, sql, [])
        duo.tsql(sql.replace("sales.", "{s}."))
        raised = assert_same_error(duo, "EXEC {s}.uspTest", lambda: function(ss))
    else:
        on_in_caller = placement == "caller set"
        callee_sql = proc(TOP + ("" if on_in_caller else f"SET XACT_ABORT {word};\n")
                          + "UPDATE sales.Inventory SET OnHand = OnHand + 1 WHERE ProductId = 3;\n" + statement, name="uspCallee")
        caller_sql = proc((f"SET XACT_ABORT {word};\n" if on_in_caller else "") + KEPT + OPENED + "EXEC sales.uspCallee;",
                          name="uspCaller")
        callee, caller, function = define(duo, monkeypatch, corpus_snapshot, callee_sql, [], caller_sql, [])
        assert callee.file.manual_items == [] and caller.file.manual_items == []
        duo.tsql(callee_sql.replace("sales.", "{s}."))
        duo.tsql(caller_sql.replace("sales.", "{s}."))
        raised = assert_same_error(duo, "EXEC {s}.uspCaller", lambda: function(ss))

    assert raised.number == number
    [server] = duo.tsql("SELECT @@TRANCOUNT AS tc")
    assert server["tc"] == (0 if word == "ON" else 1)                    # what SQL Server leaves: the premise of the comparison
    assert ss.trancount == server["tc"]
    assert_inventory_same(duo)


# ---------------------------------------------------------------- 3: the wrapper of a script

SCRIPTS = {
    "a SET in the second batch of three": ("DECLARE @a int = 1;\nGO\nSET XACT_ABORT ON;\nGO\nDECLARE @b int = 2;", 3),
    "a SET nested in an IF of the first batch": ("DECLARE @a int = 1;\nIF @a = 1\nBEGIN\nSET XACT_ABORT OFF;\nEND\nGO\n"
                                                 "DECLARE @b int = 2;", 2),
    "no SET at all": ("DECLARE @a int = 1;\nGO\nDECLARE @b int = 2;", 0),
}


@pytest.mark.parametrize("case", sorted(SCRIPTS))
def test_3_every_batch_of_a_script_is_wrapped_in_batch_only_when_some_batch_sets_xact_abort(corpus_snapshot, case):
    sql, wrapped = SCRIPTS[case]

    generated = generate_text(corpus_snapshot, sql, kind="query_batch", name="load")

    assert generated.layer1.passed, generated.layer1.failures
    assert generated.file.manual_items == []
    assert generated.text.count("with ss.batch():") == wrapped
    assert ("ss.batch(" in generated.text) == bool(wrapped)


def test_3_a_procedure_that_sets_xact_abort_is_not_wrapped_in_batch(corpus_snapshot):
    sql = "CREATE PROCEDURE sales.uspTest AS BEGIN\nSET XACT_ABORT ON;\nRETURN 0;\nEND"

    generated = generate_text(corpus_snapshot, sql, kind="procedure", name="uspTest")

    assert generated.file.manual_items == []
    assert "ss.batch(" not in generated.text and "with ss.scope(" in generated.text


# ---------------------------------------------------------------- 4: no silent difference 7.2 after an unconditional ON

# (statement, whether it keeps silent difference 7.2); a line of None is structure, not checked. Every statement is on one line.
ASSIGN_2, ASSIGN_3, ASSIGN_4 = "SET @m = @n + 2;", "SET @m = @n + 3;", "SET @m = @n + 4;"
WRITE = "UPDATE sales.Inventory SET OnHand = OnHand + @n WHERE ProductId = 1;"
DIRECT = {
    "an ON, then the statements after it": [
        ("DECLARE @m int = @n + 1;", True), ("SET XACT_ABORT ON;", None), (ASSIGN_2, False), (WRITE, False)],
    "an ON, a direct OFF and an ON again": [
        ("DECLARE @m int = @n + 1;", True), ("SET XACT_ABORT ON;", None), (ASSIGN_2, False), ("SET XACT_ABORT OFF;", None),
        (ASSIGN_3, True), (WRITE, True), ("SET XACT_ABORT ON;", None), (ASSIGN_4, False)],
    "an OFF only": [
        ("DECLARE @m int = @n + 1;", True), ("SET XACT_ABORT OFF;", None), (ASSIGN_2, True), (WRITE, True)],
    "an ON nested in an IF": [
        ("DECLARE @m int = @n + 1;", True), ("IF @n > 0", None), ("BEGIN", None), ("SET XACT_ABORT ON;", None),
        ("END", None), (ASSIGN_2, True), (WRITE, True)],
    "an ON nested in a WHILE": [
        ("DECLARE @m int = @n + 1;", True), ("WHILE @m < 3", None), ("BEGIN", None), ("SET XACT_ABORT ON;", None),
        (ASSIGN_2, True), ("BREAK;", None), ("END", None), (ASSIGN_3, True)],
    "an ON in a handler": [
        ("DECLARE @m int = @n + 1;", True), ("BEGIN TRY", None), ("SET @m = 1;", None), ("END TRY", None),
        ("BEGIN CATCH", None), ("SET XACT_ABORT ON;", None), ("END CATCH", None), (ASSIGN_2, True), (WRITE, True)],
}


def seven_two(corpus_snapshot, kind: str, steps: list[tuple[str, bool | None]]):
    body = "\n".join(line for line, _ in steps)
    if kind == "procedure":
        sql, parameters = proc(f"{body}\nRETURN @m;", "@n int"), [parameter("@n")]
    else:
        sql, parameters = f"DECLARE @n int = 5;\n{body}", []
    generated = generate_text(corpus_snapshot, sql, kind=kind, name="uspTest" if kind == "procedure" else "load",
                              parameters=parameters)
    assert generated.layer1.passed, generated.layer1.failures
    assert generated.file.manual_items == [], [m.reason for m in generated.file.manual_items]
    lines = sql.split("\n")
    start = lines.index(steps[0][0]) + 1
    marked = lines_with_difference(generated, "7.2")
    return {start + i: (marked_flag, line) for i, (line, marked_flag) in enumerate(steps)}, marked


@pytest.mark.parametrize("kind", ["procedure", "query_batch"])
@pytest.mark.parametrize("case", sorted(DIRECT))
def test_4_a_statement_after_an_unconditional_set_xact_abort_on_of_its_routine_has_no_silent_difference_7_2(
        corpus_snapshot, kind, case):
    expected, marked = seven_two(corpus_snapshot, kind, DIRECT[case])

    for number, (keeps, line) in expected.items():
        if keeps is not None:
            assert (number in marked) is keeps, f"{line!r} on line {number}"


NESTED = {
    "an ON, then statements in an IF and a WHILE after it": [
        ("DECLARE @m int = @n + 1;", True), ("SET XACT_ABORT ON;", None), ("IF @n > 0", None), ("BEGIN", None),
        (ASSIGN_2, False), ("END", None), ("WHILE @m < 3", None), ("BEGIN", None), (ASSIGN_3, False),
        ("SET @m = @m + 1;", False), ("END", None)],
    "an ON, then a nested OFF, which is not a direct one": [
        ("DECLARE @m int = @n + 1;", True), ("SET XACT_ABORT ON;", None), ("IF @n > 0", None), ("BEGIN", None),
        ("SET XACT_ABORT OFF;", None), ("END", None), (ASSIGN_2, True)],
}


@pytest.mark.parametrize("case", sorted(NESTED))
def test_4_the_statements_nested_after_the_set_and_a_nested_off_follow_the_same_rule(corpus_snapshot, case):
    expected, marked = seven_two(corpus_snapshot, "procedure", NESTED[case])

    for number, (keeps, line) in expected.items():
        if keeps is not None:
            assert (number in marked) is keeps, f"{line!r} on line {number}"


# ---------------------------------------------------------------- 5: the TRY that XACT_ABORT would doom

TRY_WRITES = "BEGIN TRY\nUPDATE sales.Inventory SET OnHand = OnHand + @a;\nEND TRY\nBEGIN CATCH\nSET @r = 1;\nEND CATCH"
DOOMED_BY_ON = {
    # name: (T-SQL, whether the body calls a generated procedure)
    "an ON, then a TRY that writes": ("SET XACT_ABORT ON;\n" + TRY_WRITES, False),
    "an ON, then a TRY that calls": ("SET XACT_ABORT ON;\nBEGIN TRY\nEXEC sales.uspCallee;\nEND TRY\nBEGIN CATCH\nSET @r = 1;\n"
                                     "END CATCH", True),
    "an ON nested in an IF, then a TRY that writes": ("IF @a > 0\nBEGIN\nSET XACT_ABORT ON;\nEND\n" + TRY_WRITES, False),
    "an ON and an OFF, then a TRY that writes": ("SET XACT_ABORT ON;\nSET XACT_ABORT OFF;\n" + TRY_WRITES, False),
    # the error of the body dooms the transaction, so the handler's own write or commit would meet a doomed one
    "an ON, then a TRY that writes only in its handler": (
        "SET XACT_ABORT ON;\nBEGIN TRY\nSET @r = 100 / @a;\nEND TRY\nBEGIN CATCH\nUPDATE sales.Inventory SET OnHand = 0;\n"
        "END CATCH", False),
    "an ON, a transaction, then a TRY that commits only in its handler": (
        "SET XACT_ABORT ON;\nBEGIN TRAN;\nBEGIN TRY\nSET @r = 100 / @a;\nEND TRY\nBEGIN CATCH\nCOMMIT;\nEND CATCH", False),
    "an ON in a loop, then a TRY that deletes": (
        "WHILE @a < 0\nBEGIN\nSET XACT_ABORT ON;\nBREAK;\nEND\n"
        "BEGIN TRY\nDELETE sales.Inventory WHERE ProductId = @a;\nEND TRY\nBEGIN CATCH\nSET @r = 1;\nEND CATCH", False),
}
NOT_DOOMED_BY_ON = {
    "an OFF only, then a TRY that writes": ("SET XACT_ABORT OFF;\n" + TRY_WRITES, False),
    "a TRY that writes, then an ON": (TRY_WRITES + "\nSET XACT_ABORT ON;", False),
    "an ON, then a TRY whose body only assigns": (
        "SET XACT_ABORT ON;\nBEGIN TRY\nSET @r = 100 / @a;\nEND TRY\nBEGIN CATCH\nSET @r = 2;\nEND CATCH", False),
}


@pytest.mark.parametrize("case", sorted(DOOMED_BY_ON))
def test_5_a_try_that_writes_or_calls_after_an_earlier_set_xact_abort_on_waits_for_doomed_transactions(corpus_snapshot, case):
    body, calls = DOOMED_BY_ON[case]

    generated = generate_doomed_case(corpus_snapshot, "procedure", body, calls)

    assert generated.layer1.passed, generated.layer1.failures
    [item] = manual_try_items(generated)
    assert item.waits_for == ("#113",)
    assert item.reason.strip() and not TICKET.search(item.reason)
    assert generated.file.fails_when_called


@pytest.mark.parametrize("case", sorted(NOT_DOOMED_BY_ON))
def test_5_a_try_after_an_off_only_or_before_the_on_or_that_writes_nothing_is_not_refused_for_it(corpus_snapshot, case):
    body, calls = NOT_DOOMED_BY_ON[case]

    generated = generate_doomed_case(corpus_snapshot, "procedure", body, calls)

    assert generated.layer1.passed, generated.layer1.failures
    assert generated.file.manual_items == [] and not generated.file.fails_when_called
    assert "ss.try_catch()" in generated.text


def test_5_a_try_that_writes_in_a_batch_that_holds_no_transaction_is_not_refused_after_an_on(corpus_snapshot):
    sql = ("DECLARE @r int = 0;\nSET XACT_ABORT ON;\nBEGIN TRY\nUPDATE sales.Inventory SET OnHand = OnHand + 1;\nEND TRY\n"
           "BEGIN CATCH\nSET @r = 1;\nEND CATCH")

    generated = generate_text(corpus_snapshot, sql, kind="query_batch", name="load")

    assert generated.layer1.passed, generated.layer1.failures
    assert generated.file.manual_items == [] and not generated.file.fails_when_called
    assert "ss.try_catch()" in generated.text
