"""A procedure's result set holds the rows its SELECT read, in the SELECT's order, whatever a later statement does to
the tables they came from (spec section 7: a value read after a write to one of its sources is a snapshot).

SQL Server is the oracle: the same query runs on it at the same point between the same writes."""
import pytest

from test_procedural_writes import assert_inventory_same, generated_procedure, proc, world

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
    generated, function = generated_procedure(corpus_snapshot, duo, proc(f"{query};"))
    assert generated.file.manual_items == []
    expected = values(duo.tsql(query.replace("sales.", "{s}.")))
    ss = duo.session()

    result = function(ss)

    [rows] = result.result_sets
    assert rows.columns == ["ProductId", "Nothing", "Padded"]
    assert values(rows.collect()) == expected
    assert ss.rowcount == len(expected)
