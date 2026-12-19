"""A procedure's result set holds the rows its SELECT read, in the SELECT's order, whatever a later statement does to
the tables they came from (spec section 7: a value read after a write to one of its sources is a snapshot). One that
nothing can change afterwards stays a lazy DataFrame, so a procedure that only reads writes nothing.

SQL Server is the oracle: the same query runs on it at the same point between the same writes."""
import pytest

import migrt_spark as lib
from generation_helpers import generate_text
from test_procedural_transactions import generated_batch
from test_procedural_writes import assert_inventory_same, define, generated_procedure, proc, world

FIRST = ("SELECT ProductId, OnHand AS [On Hand (units)], ReorderLevel FROM sales.Inventory WHERE ProductId > 1 "
         "ORDER BY OnHand DESC, ProductId")
SECOND = "SELECT ProductId, OnHand, OnHand FROM sales.Inventory ORDER BY ProductId DESC"
NOTHING = "SELECT ProductId FROM sales.Inventory WHERE ProductId > 1000"
WRITE = "UPDATE sales.Inventory SET OnHand = 1000 - OnHand, ReorderLevel = ReorderLevel + 1"


def values(rows) -> list[tuple]:
    return [tuple(r.values()) if isinstance(r, dict) else tuple(r) for r in rows]


@pytest.mark.slow
def test_a_result_set_keeps_the_rows_it_read_when_a_later_statement_changes_them(corpus_snapshot, duo):
    world(duo)
    sql = proc(f"{FIRST};\n{NOTHING};\n{WRITE};\n{SECOND};\nDELETE sales.Inventory;")
    generated, function = generated_procedure(corpus_snapshot, duo, sql)
    assert generated.file.manual_items == []
    first = values(duo.tsql(FIRST.replace("sales.", "{s}.")))
    ss = duo.session()

    result = function(ss)

    duo.tsql(WRITE.replace("sales.", "{s}."))
    second = duo.tsql("SELECT ProductId, OnHand AS a, OnHand AS b FROM {s}.Inventory ORDER BY ProductId DESC")
    duo.tsql("DELETE {s}.Inventory")
    assert [values(s.collect()) for s in result.result_sets] == [first, [], values(second)]
    assert result.result_sets[0].columns == ["ProductId", "On Hand (units)", "ReorderLevel"]
    assert result.result_sets[2].columns == ["ProductId", "OnHand", "OnHand"]
    assert ss.rowcount == len(second)                       # what the DELETE left
    assert_inventory_same(duo)


@pytest.mark.slow
def test_a_result_set_read_inside_a_transaction_keeps_the_rows_after_it_is_rolled_back(corpus_snapshot, duo):
    """Update, show what it did, roll back: the result set holds the updated rows, the table does not."""
    world(duo)
    body = f"BEGIN TRAN;\n{WRITE};\n{FIRST};\nROLLBACK;"
    generated, function = generated_procedure(corpus_snapshot, duo, proc(body))
    assert generated.file.manual_items == []
    expected, errors = duo.run("SET NOCOUNT ON; " + body.replace("sales.", "{s}."))
    assert errors == [] and expected
    ss = duo.session()

    result = function(ss)

    assert [values(s.collect()) for s in result.result_sets] == [values(expected)]
    assert_inventory_same(duo)


@pytest.mark.slow
def test_a_result_set_keeps_a_column_that_holds_only_null_and_a_strings_trailing_spaces(corpus_snapshot, duo):
    world(duo)
    query = "SELECT ProductId, NULL AS Nothing, 'ab ' AS Padded FROM sales.Inventory WHERE ProductId < 3 ORDER BY ProductId"
    body = f"{query};\nDELETE sales.Inventory WHERE ProductId = 1;"          # the write makes it a snapshot
    generated, function = generated_procedure(corpus_snapshot, duo, proc(body))
    assert generated.file.manual_items == []
    expected = values(duo.tsql(query.replace("sales.", "{s}.")))
    ss = duo.session()

    result = function(ss)

    [rows] = result.result_sets
    assert rows.columns == ["ProductId", "Nothing", "Padded"]
    assert values(rows.collect()) == expected


@pytest.mark.slow
def test_a_callees_result_set_keeps_its_rows_after_the_caller_writes_them(corpus_snapshot, duo, monkeypatch):
    world(duo)
    query = "SELECT ProductId, OnHand FROM sales.Inventory ORDER BY ProductId"
    callee_sql = f"CREATE PROCEDURE sales.uspCallee AS BEGIN\n{query};\nEND"
    caller_sql = "CREATE PROCEDURE sales.uspCaller AS BEGIN\nEXEC sales.uspCallee;\nUPDATE sales.Inventory SET OnHand = 0;\nEND"
    callee, caller, function = define(duo, monkeypatch, corpus_snapshot, callee_sql, [], caller_sql, [])
    assert callee.file.manual_items == [] and caller.file.manual_items == []
    expected = values(duo.tsql(query.replace("sales.", "{s}.")))
    ss = duo.session()

    [rows] = function(ss).result_sets

    assert values(rows.collect()) == expected


READ = "SELECT ProductId FROM sales.Inventory;"
CHANGE = "DELETE sales.Inventory WHERE ProductId = 1;"


@pytest.mark.parametrize("body,snapshots", [
    (READ, 0),
    (f"{CHANGE}\n{READ}", 0),                                          # written before it is read, not after
    (f"{READ}\nBEGIN TRAN;\nCOMMIT;", 0),                              # a commit changes no row
    (f"{READ}\n{CHANGE}", 1),
    (f"{READ}\n{CHANGE}\n{READ}", 1),                                  # only the one the write follows
    (f"BEGIN TRAN;\n{READ}\nROLLBACK;", 1),
    (f"BEGIN TRAN;\nSAVE TRAN s1;\n{READ}\nROLLBACK TRAN s1;\nCOMMIT;", 1),
    (f"DECLARE @i int = 0;\nWHILE @i < 2\nBEGIN\n{CHANGE}\n{READ}\nSET @i = @i + 1;\nEND", 1),     # the next pass writes
    (f"DECLARE @i int = 0;\nWHILE @i < 2\nBEGIN\n{READ}\nSET @i = @i + 1;\nEND", 0),
    (f"DECLARE @i int = 1;\nIF @i = 1 {READ}\nELSE {CHANGE}", 1),       # either branch may be later in the text
])
def test_a_result_set_is_a_snapshot_only_where_a_later_statement_can_change_its_rows(corpus_snapshot, body, snapshots):
    generated = generate_text(corpus_snapshot, proc(body), kind="procedure", name="uspTest")

    assert generated.file.manual_items == []
    assert generated.text.count("ss.result_set(") == snapshots


def test_a_batch_scripts_result_set_is_a_snapshot_where_a_later_batch_writes(corpus_snapshot):
    generated = generate_text(corpus_snapshot, f"{READ}\nGO\n{CHANGE}", kind="query_batch", name="load")

    assert generated.file.manual_items == []
    assert generated.text.count("ss.result_set(") == 1


@pytest.mark.slow
def test_a_procedures_result_sets_read_after_the_session_closes_raise_naming_the_procedure(corpus_snapshot, duo):
    """Held in a scratch table or left lazy, the result sets are not read after the close: no empty or partial rows."""
    world(duo)
    _, held = generated_procedure(corpus_snapshot, duo, proc(f"{FIRST};\n{WRITE};", name="uspHeld"), name="uspHeld")
    _, lazy = generated_procedure(corpus_snapshot, duo, proc(f"{FIRST};", name="uspLazy"), name="uspLazy")
    _, batch = generated_batch(corpus_snapshot, duo, f"{FIRST};")
    ss = duo.session()
    results = {"the procedure sales.uspHeld": held(ss), "the procedure sales.uspLazy": lazy(ss), "a batch script": batch(ss)}
    assert all(r.result_sets[0].count() == 3 for r in results.values())

    ss.close()

    for what, result in results.items():
        with pytest.raises(lib.ResultSetsClosed, match=what) as raised:
            result.result_sets
        assert "ss.close()" in str(raised.value)
        assert result.return_code == 0 and result.outputs == {}               # the rest of the result is plain values
