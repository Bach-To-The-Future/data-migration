"""Procedural generation, the transaction statements (spec section 6, ADR 0002): `BEGIN`, `COMMIT`, `ROLLBACK`, `SAVE`,
a rollback to a savepoint, `SET TRANSACTION ISOLATION LEVEL` and `@@TRANCOUNT` run as session-state calls, and the
report says what they rest on.

SQL Server is the oracle: each generated procedure or batch runs on the sandbox's local Spark against scratch tables,
the same T-SQL runs on SQL Server against the same tables, and the tables, `@@TRANCOUNT`, `@@ROWCOUNT`, `@@ERROR` and
the error raised are compared. Generated code stops at the first error where SQL Server goes on, so a failing statement
is always the last one. Test names start with the number of the acceptance criterion they check."""
import json
import re

import pytest

import migrt_spark as lib
from generation_helpers import generate_text
from lowering_helpers import parameter
from support_harness import assert_same_error, error_of
from test_procedural_generation import on_sql_server, on_target
from test_procedural_writes import assert_inventory_same, bound, define, generated_procedure, proc, world

from migrt.core.differences import Catalogue
from migrt.sources.sqlserver import differences as source_differences
from migrt.targets.pyspark import differences as target_differences

TRANSACTION_KINDS = ("begin_transaction", "commit_transaction", "rollback_transaction", "save_point",
                     "rollback_to_save_point")
TICKET = re.compile(r"#\s*\d")


def generated_batch(corpus_snapshot, duo, sql: str):
    """The one batch generated from `sql`, and its function once its tables are the scratch ones."""
    generated = generate_text(corpus_snapshot, sql, kind="query_batch", name="load")
    assert generated.layer1.passed, generated.layer1.failures
    namespace: dict = {}
    exec(compile(bound(duo, generated.text), "load.py", "exec"), namespace)
    [batch] = namespace["BATCHES"]
    return generated, batch


def kinds_of_items(generated) -> list[str]:
    nodes = {n.id: n for n in generated.artefact.nodes()}
    return sorted(nodes[m.node].kind for m in generated.file.manual_items)


def nodes_of(generated, kind: str) -> list:
    return [n for n in generated.artefact.nodes() if n.kind == kind]


# ---------------------------------------------------------------- 1: the statements in a procedure

OUTPUTS = ["r1", "t1", "r2", "t2", "r3", "t3"]
PROCEDURES = {
    "nested levels, a commit of the inner one and a rollback by the outer name": (
        "UPDATE sales.Inventory SET OnHand = OnHand + 1 WHERE ProductId <= 3;\n"
        "BEGIN TRAN outerT;\nSET @r1 = @@ROWCOUNT;\n"
        "UPDATE sales.Inventory SET OnHand = OnHand + 1;\n"
        "BEGIN TRANSACTION;\nSET @t1 = @@TRANCOUNT;\n"
        "DELETE sales.Inventory WHERE ProductId = 4;\n"
        "COMMIT;\nSET @r2 = @@ROWCOUNT;\nSET @t2 = @@TRANCOUNT;\n"
        "DELETE sales.Inventory WHERE ProductId = 2;\n"
        "ROLLBACK TRANSACTION outerT;\nSET @r3 = @@ROWCOUNT;\nSET @t3 = @@TRANCOUNT;"),
    "a savepoint rolled back to, then a commit": (
        "BEGIN TRAN;\nUPDATE sales.Inventory SET ReorderLevel = ReorderLevel + 1 WHERE ProductId > 1;\n"
        "SAVE TRAN sp;\nSET @r1 = @@ROWCOUNT;\nSET @t1 = @@TRANCOUNT;\n"
        "DELETE sales.Inventory WHERE ProductId = 1;\n"
        "ROLLBACK TRAN sp;\nSET @r2 = @@ROWCOUNT;\nSET @t2 = @@TRANCOUNT;\n"
        "UPDATE sales.Inventory SET OnHand = OnHand + 2 WHERE ProductId IN (1, 3);\n"
        "COMMIT TRANSACTION;\nSET @r3 = @@ROWCOUNT;\nSET @t3 = @@TRANCOUNT;"),
}


@pytest.mark.slow
@pytest.mark.parametrize("case", sorted(PROCEDURES))
def test_1_transaction_statements_in_a_procedure_leave_the_rows_and_counts_sql_server_does(corpus_snapshot, duo, case):
    world(duo)
    sql = proc(PROCEDURES[case], ", ".join(f"@{o} int OUTPUT" for o in OUTPUTS))
    generated, function = generated_procedure(corpus_snapshot, duo, sql,
                                              [parameter(f"@{o}", direction="output") for o in OUTPUTS])
    arguments = dict.fromkeys(OUTPUTS)
    expected = on_sql_server(duo, sql, arguments, dict.fromkeys(OUTPUTS, "int"))
    [server] = duo.tsql("SELECT @@TRANCOUNT AS tc")
    ss = duo.session()

    actual = on_target(ss, function, arguments, dict.fromkeys(OUTPUTS, "int"))

    assert actual == expected
    assert ss.trancount == server["tc"] == 0
    assert_inventory_same(duo)
    assert generated.file.manual_items == [] and not generated.file.fails_when_called
    assert "ss.begin_transaction(" in generated.text


# ---------------------------------------------------------------- 1: the statements in a query batch, and their errors

BATCHES = {
    "a savepoint taken twice, rolled back to the later one, then a named commit": (
        "BEGIN TRANSACTION t1;\nUPDATE sales.Inventory SET OnHand = OnHand + 5 WHERE ProductId = 2;\n"
        "SAVE TRANSACTION s1;\nDELETE sales.Inventory WHERE OnHand < 5;\nSAVE TRAN s1;\n"
        "UPDATE sales.Inventory SET ReorderLevel = 0;\nROLLBACK TRANSACTION s1;\nCOMMIT TRANSACTION t1;", None),
    "a nested commit that leaves the outer transaction open": (
        "BEGIN TRAN t1;\nDELETE sales.Inventory WHERE OnHand < 5;\nBEGIN TRAN;\n"
        "INSERT sales.Inventory (ProductId, OnHand, ReorderLevel) VALUES (30, 3, 3);\nCOMMIT TRAN;", None),
    "a commit after a nested rollback closed every level": (
        "BEGIN TRAN;\nBEGIN TRAN;\nUPDATE sales.Inventory SET OnHand = 0 WHERE ProductId = 2;\nROLLBACK;\n"
        "COMMIT TRANSACTION;", 3902),
    "a rollback with no transaction open": (
        "INSERT sales.Inventory (ProductId, OnHand, ReorderLevel) VALUES (20, 4, 4), (21, 5, 5);\n"
        "ROLLBACK TRANSACTION;", 3903),
    "a savepoint with no transaction open": (
        "UPDATE sales.Inventory SET OnHand = OnHand * 2 WHERE ProductId > 2;\nSAVE TRANSACTION keep;", 628),
    "a rollback naming the inner of two nested transactions": (
        "BEGIN TRANSACTION outerT;\nUPDATE sales.Inventory SET OnHand = OnHand + 3;\nBEGIN TRANSACTION innerT;\n"
        "DELETE sales.Inventory WHERE ProductId = 3;\nROLLBACK TRANSACTION innerT;", 6401),
}


@pytest.mark.slow
@pytest.mark.parametrize("case", sorted(BATCHES))
def test_1_transaction_statements_in_a_batch_leave_the_rows_counts_and_error_sql_server_does(corpus_snapshot, duo, case):
    """After a RAISERROR, so that `@@ERROR` starts other than 0 on both sides."""
    world(duo)
    sql, number = BATCHES[case]
    generated, batch = generated_batch(corpus_snapshot, duo, sql)
    rows, errors = duo.run("RAISERROR('x', 16, 1); " + sql.replace("sales.", "{s}.")
                           + "\nSELECT @@ROWCOUNT AS rc, @@ERROR AS err, @@TRANCOUNT AS tc")
    assert errors[0].number == 50000
    errors = errors[1:]
    assert [e.number for e in errors] == ([number] if number else [])
    if not rows:                    # an error that ends the batch: SQL Server's session values, read in the next one
        rows = duo.tsql("SELECT @@ROWCOUNT AS rc, @@ERROR AS err, @@TRANCOUNT AS tc")
    [expected] = rows
    ss = duo.session()
    ss.rowcount, ss.at_error = 0, 50000

    if number:
        raised = error_of(lambda: batch(ss))
        assert (raised.number, raised.severity, raised.state, raised.message) == \
            (errors[0].number, errors[0].severity, errors[0].state, errors[0].text)
    else:
        batch(ss)

    assert (ss.rowcount, ss.at_error, ss.trancount) == (expected["rc"], expected["err"], expected["tc"])
    assert_inventory_same(duo)
    duo.tsql("IF @@TRANCOUNT > 0 ROLLBACK")
    if ss.trancount:
        ss.rollback_transaction()
    assert_inventory_same(duo)
    assert generated.file.manual_items == [] and not generated.file.fails_when_called


def test_1_each_transaction_statement_generates_its_session_state_call(corpus_snapshot):
    sql = proc("BEGIN TRANSACTION outerT;\nBEGIN TRAN;\nSAVE TRANSACTION sp2;\nROLLBACK TRANSACTION sp2;\nCOMMIT;\n"
               "ROLLBACK TRAN outerT;")

    generated = generate_text(corpus_snapshot, sql, kind="procedure", name="uspTest")

    assert generated.layer1.passed, generated.layer1.failures
    assert generated.file.manual_items == [] and not generated.file.fails_when_called
    for call in ("ss.begin_transaction(", "ss.commit_transaction()", "ss.rollback_transaction(",
                 "ss.save_transaction(", "ss.rollback_to_save_point("):
        assert call in generated.text, call
    assert "outerT" in generated.text and "sp2" in generated.text


# ---------------------------------------------------------------- 2: @@TRANCOUNT read where SQL Server reads it

TRANCOUNT_READS = (
    "UPDATE sales.Inventory SET ReorderLevel = @@TRANCOUNT + 10 WHERE ProductId = 4;\n"      # a write, outside a transaction
    "BEGIN TRAN;\nBEGIN TRAN;\n"
    "SET @a = @@TRANCOUNT * 10;\n"                                                            # an assignment
    "IF @@TRANCOUNT = 2 UPDATE sales.Inventory SET OnHand = OnHand + @@TRANCOUNT "           # a condition, and a write
    "WHERE ProductId <= @@TRANCOUNT;\n"
    "INSERT sales.Inventory (ProductId, OnHand, ReorderLevel) "                               # a query over a table
    "SELECT i.ProductId + 100, @@TRANCOUNT, i.OnHand FROM sales.Inventory AS i WHERE i.OnHand > @@TRANCOUNT;\n"
    "COMMIT;\nSET @b = @@TRANCOUNT;\nCOMMIT;\nRETURN @@TRANCOUNT + 7;")


@pytest.mark.slow
def test_2_trancount_read_in_a_condition_an_assignment_and_writes_over_a_table_is_sql_servers(corpus_snapshot, duo):
    world(duo)
    sql = proc(TRANCOUNT_READS, "@a int OUTPUT, @b int OUTPUT")
    generated, function = generated_procedure(corpus_snapshot, duo, sql,
                                              [parameter("@a", direction="output"), parameter("@b", direction="output")])
    expected = on_sql_server(duo, sql, {"a": None, "b": None}, {"a": "int", "b": "int"})
    ss = duo.session()

    result = function(ss, a=None, b=None)

    assert {"return_code": result.return_code, "outputs": {"a": result.outputs["a"], "b": result.outputs["b"]}} == expected
    assert_inventory_same(duo)
    assert generated.file.manual_items == []


def test_2_trancount_is_generated_in_a_trigger(corpus_snapshot):
    sql = ("CREATE TRIGGER sales.trTest ON sales.[Order] AFTER UPDATE AS BEGIN\nDECLARE @n int = @@TRANCOUNT;\n"
           "IF @@TRANCOUNT > 1 SET @n = 0;\nEND")

    generated = generate_text(corpus_snapshot, sql, kind="trigger", name="trTest", table="RetailSample.sales.Order",
                              timing="AFTER", events=("UPDATE",))

    assert generated.layer1.passed, generated.layer1.failures
    assert generated.file.manual_items == [] and not generated.file.fails_when_called


TRIGGER_READS = ("CREATE TRIGGER sales.trDepth ON sales.Inventory AFTER INSERT AS BEGIN\n"
                 "DECLARE @a int = @@TRANCOUNT * 10;\n"                                    # an assignment
                 "DECLARE @c int = 0;\n"
                 "IF @@TRANCOUNT = 1 SET @c = 1;\nIF @@TRANCOUNT = 2 SET @c = 2;\n"        # a condition
                 "IF @@TRANCOUNT >= 3 SET @c = 3;\n"
                 "INSERT audit.ErrorLog (ProcName, ErrorNumber, ErrorMessage) VALUES (N'assignment', @a, N'a');\n"
                 "INSERT audit.ErrorLog (ProcName, ErrorNumber, ErrorMessage) VALUES (N'condition', @c, N'c');\n"
                 "INSERT audit.ErrorLog (ProcName, ErrorNumber, ErrorMessage) "                # a write
                 "SELECT N'write', @@TRANCOUNT, N'w' FROM sales.Inventory AS i WHERE i.ProductId = 1;\nEND")


@pytest.mark.slow
@pytest.mark.parametrize("depth", [0, 2])
def test_2_trancount_read_in_a_fired_trigger_is_what_sql_server_reads(corpus_snapshot, duo, depth):
    """The generated trigger fired by the write wrapper, and the same trigger fired on SQL Server, with no explicit
    transaction and with two open: what each reads from @@TRANCOUNT is logged and the logs compared."""
    world(duo)
    generated = generate_text(corpus_snapshot, TRIGGER_READS, kind="trigger", name="trDepth",
                              table="RetailSample.sales.Inventory", timing="AFTER", events=("INSERT",))
    assert generated.layer1.passed, generated.layer1.failures
    assert generated.file.manual_items == [] and not generated.file.fails_when_called
    namespace: dict = {}
    exec(compile(bound(duo, generated.text), "trDepth.py", "exec"), namespace)
    duo.with_triggers("Inventory", lib.Trigger("trDepth", "after", frozenset({"insert"}), namespace["trDepth"]))
    duo.tsql(TRIGGER_READS.replace("audit.", "sales.").replace("sales.", "{s}."))
    duo.tsql("BEGIN TRAN; " * depth + "INSERT {s}.Inventory (ProductId, OnHand, ReorderLevel) VALUES (50, 1, 1)")
    ss = duo.session()
    for _ in range(depth):
        ss.begin_transaction()

    ss.insert_values(duo.target("Inventory"), [{"ProductId": 50, "OnHand": 1, "ReorderLevel": 1}])

    logged = duo.assert_same("ErrorLog", ["ProcName", "ErrorNumber"], order="ProcName")
    assert [name for name, _ in logged] == ["assignment", "condition", "write"]
    assert_inventory_same(duo)
    duo.tsql("IF @@TRANCOUNT > 0 ROLLBACK")
    if ss.trancount:
        ss.rollback_transaction()


def test_2_reading_xact_state_beside_generated_transaction_statements_still_waits_for_doomed_transactions(corpus_snapshot):
    sql = proc("BEGIN TRAN;\nIF XACT_STATE() = 1 COMMIT;\nELSE ROLLBACK;")

    generated = generate_text(corpus_snapshot, sql, kind="procedure", name="uspTest")

    assert kinds_of_items(generated) == ["transaction_state"]
    [item] = generated.file.manual_items
    assert item.waits_for == ("#113",)


# ---------------------------------------------------------------- 3: error 266 in the caller

@pytest.mark.slow
def test_3_a_generated_callee_that_rolls_back_its_callers_transaction_raises_266_in_the_caller(
        corpus_snapshot, duo, monkeypatch):
    world(duo)
    callee_sql = "CREATE PROCEDURE sales.uspCallee AS BEGIN\nDELETE sales.Inventory WHERE ProductId = 1;\nROLLBACK;\nEND"
    caller_sql = ("CREATE PROCEDURE sales.uspCaller AS BEGIN\nBEGIN TRAN;\n"
                  "UPDATE sales.Inventory SET OnHand = OnHand + 1 WHERE ProductId = 2;\nEXEC sales.uspCallee;\nEND")
    callee, caller, function = define(duo, monkeypatch, corpus_snapshot, callee_sql, [], caller_sql, [])
    duo.tsql(callee_sql.replace("sales.", "{s}."))
    duo.tsql(caller_sql.replace("sales.", "{s}."))
    ss = duo.session()

    raised = assert_same_error(duo, "EXEC {s}.uspCaller", lambda: function(ss))

    assert raised.number == 266
    [server] = duo.tsql("SELECT @@TRANCOUNT AS tc")
    assert ss.trancount == server["tc"] == 0
    assert_inventory_same(duo)
    assert callee.file.manual_items == [] and caller.file.manual_items == []


# ---------------------------------------------------------------- 4: the isolation level

LEVELS = {1: "READ UNCOMMITTED", 2: "READ COMMITTED", 3: "REPEATABLE READ", 4: "SERIALIZABLE", 5: "SNAPSHOT"}


@pytest.mark.parametrize("level", sorted(LEVELS.values()))
def test_4_set_isolation_level_generates_the_session_call_and_a_difference_for_every_level_the_target_does_not_honour(
        corpus_snapshot, level):
    sql = proc(f"SET TRANSACTION ISOLATION LEVEL {level};\nRETURN 0;")

    generated = generate_text(corpus_snapshot, sql, kind="procedure", name="uspTest")

    assert generated.layer1.passed, generated.layer1.failures
    assert generated.file.manual_items == [] and not generated.file.fails_when_called
    assert f"ss.set_isolation_level('{level}')" in generated.text
    [node] = nodes_of(generated, "set_isolation_level")
    if level == "READ UNCOMMITTED":
        assert node.id not in generated.file.differences
    else:
        assert generated.file.differences[node.id] == "7.7"


@pytest.mark.slow
def test_4_the_isolation_level_a_procedure_sets_is_restored_after_it_as_on_sql_server(corpus_snapshot, duo):
    sql = proc("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE;\nRETURN 0;")
    _, function = generated_procedure(corpus_snapshot, duo, sql)
    duo.tsql(sql.replace("sales.", "{s}."))
    [server] = duo.tsql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ; EXEC {s}.uspTest; "
                        "SELECT transaction_isolation_level AS level FROM sys.dm_exec_sessions WHERE session_id = @@SPID")
    duo.tsql("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
    ss = duo.session()
    ss.set_isolation_level("REPEATABLE READ")

    function(ss)

    assert ss.isolation_level == LEVELS[server["level"]] == "REPEATABLE READ"


# ---------------------------------------------------------------- 5: what the report says

PROCEDURES_FOR_THE_REPORT = {
    "uspTxA": """CREATE OR ALTER PROCEDURE s.uspTxA AS
        BEGIN
            SET TRANSACTION ISOLATION LEVEL SNAPSHOT;
            BEGIN TRANSACTION;
            SAVE TRANSACTION sp1;
            BEGIN TRAN inner1;
            ROLLBACK TRANSACTION sp1;
            COMMIT;
            COMMIT TRANSACTION;
        END""",
    "uspTxB": """CREATE OR ALTER PROCEDURE s.uspTxB AS
        BEGIN
            SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;
            DECLARE @n int = 1;
            ROLLBACK TRANSACTION;
            COMMIT;
            SAVE TRANSACTION later;
        END""",
    "uspTxC": """CREATE OR ALTER PROCEDURE s.uspTxC AS
        BEGIN
            BEGIN TRAN;
            SET IDENTITY_INSERT s.Parent ON;
            COMMIT;
        END""",
    "trTxValidate": """CREATE OR ALTER TRIGGER s.trTxValidate ON s.[Order Lines] AFTER INSERT AS
        BEGIN
            IF @@ROWCOUNT > 100
            BEGIN
                ROLLBACK TRANSACTION;
                RETURN;
            END
            BEGIN TRAN;
            COMMIT;
        END""",
}


def test_5_a_preview_run_flags_the_single_writer_assumption_and_gives_each_transaction_statement_its_difference(
        engagement, scratch_database, tmp_path):
    from conftest import sa_connection, sandbox_server
    from migrt import engine

    with sa_connection(scratch_database) as conn:
        for text in PROCEDURES_FOR_THE_REPORT.values():
            conn.query(text)
    try:
        result = engine.preview_run(engagement, sandbox_server(databases=(scratch_database,)),
                                    artefacts=[f"{scratch_database}.s.{n}" for n in PROCEDURES_FOR_THE_REPORT],
                                    out_dir=tmp_path / "out")
    finally:
        with sa_connection(scratch_database) as conn:
            for name in PROCEDURES_FOR_THE_REPORT:
                conn.query(f"DROP {'TRIGGER' if name.startswith('tr') else 'PROCEDURE'} s.{name}")

    data = json.loads(result.report_data_path.read_text(encoding="utf-8"))
    items = {item["name"].split(".")[-1]: item for item in data["artefacts"]}

    def flags(name):
        found = [f for f in items[name]["flags"] if f["kind"] == "single_writer_assumption"]
        for f in found:
            assert set(f) == {"kind", "source_position", "text"}, f
            assert isinstance(f["source_position"], str) and f["source_position"]
            assert f["text"].strip() and not TICKET.search(f["text"]) and "converted" not in f["text"].lower(), f
        return found

    def constructs(name, operation):
        return [c for c in items[name]["constructs"] if c["operation"] == operation]

    # a trigger's transaction statements are manual work, nothing is emulated, so it has no flag (Assumed)
    assert constructs("trTxValidate", "rollback_transaction") and constructs("trTxValidate", "begin_transaction")
    assert flags("trTxValidate") == []

    # one flag for each BEGIN, at the BEGIN
    begins = constructs("uspTxA", "begin_transaction")
    assert len(begins) == 2
    assert sorted(f["source_position"] for f in flags("uspTxA")) == sorted(c["source_position"] for c in begins)
    assert [c["difference"] for c in constructs("uspTxA", "commit_transaction")] == ["7.4", "7.4"]
    assert [c["difference"] for c in constructs("uspTxA", "save_point")] == ["7.2"]
    assert [c["difference"] for c in constructs("uspTxA", "rollback_to_save_point")] == ["7.2"]
    [level] = constructs("uspTxA", "set_isolation_level")
    source, target = source_differences.half().entry("7.7").wording, target_differences.half().entry("7.7").wording
    assert source and target
    assert level["difference"] == "7.7"
    assert level["caveat"] == f"Silent difference 7.7: {source}; {target}"

    # no BEGIN: one flag, at the first COMMIT, ROLLBACK or SAVE
    [flag] = flags("uspTxB")
    [rollback] = constructs("uspTxB", "rollback_transaction")
    assert flag["source_position"] == rollback["source_position"]
    assert rollback["difference"] == "7.2"
    assert [c["difference"] for c in constructs("uspTxB", "commit_transaction")] == ["7.4"]
    assert [c["difference"] for c in constructs("uspTxB", "save_point")] == ["7.2"]
    [uncommitted] = constructs("uspTxB", "set_isolation_level")
    assert "difference" not in uncommitted

    # a BEGIN in an artefact with manual work is flagged too
    [flag] = flags("uspTxC")
    [begin] = constructs("uspTxC", "begin_transaction")
    assert flag["source_position"] == begin["source_position"]



def test_4_the_catalogue_words_difference_7_7_from_both_halves():
    source, target = source_differences.half().entry("7.7").wording, target_differences.half().entry("7.7").wording
    assert source and target and "SQL Server" not in target
    text = Catalogue(source_differences.half(), target_differences.half()).difference("7.7")
    assert text == f"Silent difference 7.7: {source}; {target}"


# ---------------------------------------------------------------- 6: in a trigger

def test_6_each_transaction_statement_in_a_trigger_is_manual_work_that_waits_for_fired_triggers(corpus_snapshot):
    sql = ("CREATE TRIGGER sales.trTest ON sales.[Order] AFTER UPDATE AS BEGIN\nBEGIN TRAN;\nSAVE TRAN s1;\n"
           "ROLLBACK TRAN s1;\nCOMMIT;\nROLLBACK;\nEND")

    generated = generate_text(corpus_snapshot, sql, kind="trigger", name="trTest", table="RetailSample.sales.Order",
                              timing="AFTER", events=("UPDATE",))

    assert generated.layer1.passed, generated.layer1.failures
    assert kinds_of_items(generated) == sorted(TRANSACTION_KINDS)
    assert {m.waits_for for m in generated.file.manual_items} == {("#122",)}
    assert all(not TICKET.search(m.reason) for m in generated.file.manual_items)
    assert generated.file.fails_when_called
