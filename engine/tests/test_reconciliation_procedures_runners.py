"""The two runners on procedures: the SQL Server one runs the original by EXEC and observes its result sets, return
value, messages, errors and after-state; the PySpark one observes a ProcedureResult and the tables."""
import dataclasses
import textwrap

import pytest

import procedure_reconciliation_helpers as helpers
from conftest import RUN
from migrt.core.testing import layers
from migrt.core.testing.inputs import TableRows, TestInput
from migrt.sources.sqlserver import reconciliation as source_reconciliation
from migrt.sources.sqlserver.connection import Connection
from migrt.targets.pyspark import reconciliation as target_reconciliation

pytestmark = pytest.mark.slow

# ---------------------------------------------------------------------------- SQL Server

CATEGORY = (("Id", "ParentId", "Label"), (("1", "1", "root"), ("2", "1", "child")))
ITEM = (("Id", "Name", "Qty", "CategoryId"),
        (("11", "alpha", "5", "1"), ("12", "beta", "15", "2"), ("13", "gamma", "25", "2"), ("14", "delta", "35", "1")))
AUDIT = (("Id", "Code"), (("1", "7"), ("2", "30")))
CALC = (("Id", "Qty"), (("1", "4"), ("2", "-9")))


def given(**tables) -> TestInput:
    return TestInput(1, "visible", {helpers.name(t): TableRows(*rows) for t, rows in tables.items()})


@pytest.fixture(scope="module")
def database():
    with helpers.scratch():
        yield helpers.snapshot()


@pytest.fixture(scope="module")
def observed(database):
    """Each procedure observed once or twice, in a runner of its own."""
    found = {}

    def observe(procedure, times=1, **tables):
        if procedure not in found:
            runner = source_reconciliation.Runner(helpers.address(), database, helpers.name(procedure))
            try:
                found[procedure] = [runner.observe(given(**tables)) for _ in range(times)]
            finally:
                runner.close()
        return found[procedure]

    return observe


def columns(result):
    return [c.name for c in result.columns]


def kinds(result):
    return [c.type["vocabulary"]["name"] for c in result.columns]


def table(seen, name):
    state = seen.after_state[helpers.name(name)]
    return columns(state), sorted(state.rows)


def tables_of(seen):
    return set(seen.after_state)


def in_order(expected, counts) -> bool:
    remaining = iter(counts)
    return all(any(c == e for c in remaining) for e in expected)


def test_c5_several_result_sets_the_return_value_messages_and_server_row_counts(observed):
    [seen] = observed("uspMany", Category=CATEGORY, Item=ITEM)
    assert seen.error is None and seen.later_errors == ()
    first, second = seen.result_sets
    assert columns(first) == ["Id", "Qty"] and kinds(first) == ["integer", "integer"]
    assert first.rows == (("12", "15"), ("13", "25"), ("14", "35"))
    assert columns(second) == ["Name", "Amount", "Day"] and kinds(second) == ["string", "decimal", "date"]
    assert second.rows == (("gamma", "13.00", "2024-02-29"), ("delta", "14.00", "2024-02-29"))
    assert seen.return_value == 4
    assert seen.messages == ("counted",)
    assert in_order([3, 1, 2, 2], seen.row_counts), seen.row_counts      # SELECT, SELECT @v, SELECT INTO, SELECT
    assert tables_of(seen) == {helpers.name("Item")}                     # Category is reached by a foreign key only
    assert table(seen, "Item") == (list(ITEM[0]), sorted(ITEM[1]))


def test_c5_a_procedure_that_runs_more_statements_than_the_default_event_buffer_keeps_is_counted_whole(observed):
    [seen] = observed("uspLoop", Category=CATEGORY, Item=ITEM)
    ids, turns = seen.result_sets
    assert ids.rows == (("11",), ("12",), ("13",), ("14",)) and turns.rows == (("900",),)
    assert seen.row_counts[0] == 4 and len(seen.row_counts) > 900, len(seen.row_counts)


def test_c5_more_statements_than_can_be_counted_is_reported_and_never_as_a_disagreeing_client(observed):
    with pytest.raises(layers.NotBuilt, match="statements"):
        observed("uspEndless", Category=CATEGORY, Item=ITEM)


def test_c5_a_write_and_a_nested_call_give_their_after_state_and_row_counts(observed):
    first, again = observed("uspWrite", times=2, Category=CATEGORY, Item=ITEM)
    assert first.error is None and first.return_value == 0
    notes, items = first.result_sets
    assert columns(notes) == ["Note"] and notes.rows == (("nested",),)
    after = [("11", "5"), ("12", "115"), ("13", "125"), ("14", "135"), ("5000", "1")]     # 5000: the sequence default
    assert columns(items) == ["Id", "Qty"] and list(items.rows) == after
    assert table(first, "Item") == (list(ITEM[0]), [("11", "alpha", "5", "1"), ("12", "beta", "115", "2"),
                                                    ("13", "gamma", "125", "2"), ("14", "delta", "135", "1"),
                                                    ("5000", "added", "1", "1")])
    assert {helpers.name("Item")} <= tables_of(first) <= {helpers.name(t) for t in ("Item", "Log", "Category")}
    assert in_order([3, 1, 1, 1, 5], first.row_counts), first.row_counts
    assert list(again.result_sets[1].rows) == after and table(again, "Item") == table(first, "Item")   # reverted


def test_c5_a_statement_failing_after_a_result_set_is_observed_with_what_follows(observed):
    [seen] = observed("uspFail", Category=CATEGORY, Item=ITEM)
    assert seen.error is not None and (seen.error.number, seen.error.severity) == (8134, 16)
    assert [(e.number, e.severity) for e in seen.later_errors] == [(50000, 16)]
    assert seen.result_sets[0].rows == (("11",), ("12",), ("13",), ("14",))
    assert seen.result_sets[-1].rows == (("5",), ("15",), ("25",), ("35",))
    assert seen.return_value == 5


def test_c5_tables_read_through_a_view_or_a_function_are_in_the_after_state(observed):
    [seen] = observed("uspIndirect", Category=CATEGORY, Item=ITEM, Audit=AUDIT)
    first, second = seen.result_sets
    assert first.rows == (("11", "alpha", "5"), ("12", "beta", "15"), ("13", "gamma", "25"), ("14", "delta", "35"))
    assert columns(second) == ["Total"] and second.rows == (("37",),)
    assert tables_of(seen) == {helpers.name("Item"), helpers.name("Audit")}
    assert table(seen, "Audit") == (["Id", "Code"], [("1", "7"), ("2", "30")])


def test_c5_the_after_state_holds_the_columns_that_are_not_computed(observed):
    [seen] = observed("uspCalc", Calc=CALC)
    [result] = seen.result_sets
    assert result.rows == (("1", "8"), ("2", "-18"))
    assert table(seen, "Calc") == (["Id", "Qty"], [("1", "4"), ("2", "-9")])


# ---------------------------------------------------------------------------- the row cross-check

@pytest.fixture(scope="module")
def counting(database):
    """One runner per procedure, kept for every way the client is made to lose rows."""
    runners = {}

    def runner(procedure):
        if procedure not in runners:
            runners[procedure] = source_reconciliation.Runner(helpers.address(), database, helpers.name(procedure))
        return runners[procedure]

    yield runner
    for made in runners.values():
        made.close()


def lossy_client(monkeypatch, column, keep):
    """The client hands back `keep` rows of the result set whose first column is `column`, whatever it read."""
    original = Connection.execute
    changed = []

    def execute(self, *args, **kwargs):
        found = original(self, *args, **kwargs)
        sets = []
        for names, read in found.result_sets:
            if names[0] == column:
                changed.append(len(read))
                read = (list(read) + [(99,)] * keep)[:keep]
            sets.append((names, read))
        return dataclasses.replace(found, result_sets=sets)

    monkeypatch.setattr(Connection, "execute", execute)
    return changed


def test_c5a_an_untouched_client_passes_among_statements_that_send_no_rows(counting):
    seen = counting("uspCounted").observe(given(Category=CATEGORY, Item=ITEM))
    assert seen.error is None and seen.messages == ("half",)
    # A fetched row also carries SQL Server's hidden ROWSTAT column, so only the first name is asserted.
    assert [(columns(r)[0], len(r.rows)) for r in seen.result_sets] == [
        ("Whole", 4), ("Logged", 2), ("Nested", 3), ("Nothing", 0), ("Cursed", 1), ("Remaining", 2)]
    assert in_order([1, 3, 4, 2, 2, 1, 3, 0], seen.row_counts), seen.row_counts     # the server's, every statement's


@pytest.mark.parametrize("column, sent, keep", [
    ("Whole", 4, 3), ("Whole", 4, 2), ("Whole", 4, 1), ("Whole", 4, 0), ("Whole", 4, 5),
    ("Logged", 2, 1), ("Logged", 2, 0),
    ("Nested", 3, 2), ("Nested", 3, 0),
    ("Nothing", 0, 1), ("Nothing", 0, 3),
    ("Cursed", 1, 0),
    ("Remaining", 2, 1), ("Remaining", 2, 0),
])
def test_c5a_rows_lost_or_added_in_any_result_set_are_a_disagreement(counting, monkeypatch, column, sent, keep):
    runner = counting("uspCounted")
    changed = lossy_client(monkeypatch, column, keep)
    with pytest.raises(layers.ClientDisagrees):
        runner.observe(given(Category=CATEGORY, Item=ITEM))
    assert changed == [sent]


@pytest.mark.parametrize("keep", [3, 0])
def test_c5a_an_error_in_the_procedure_does_not_excuse_lost_rows(counting, monkeypatch, keep):
    runner = counting("uspFail")
    changed = lossy_client(monkeypatch, "Qty", keep)
    with pytest.raises(layers.ClientDisagrees):
        runner.observe(given(Category=CATEGORY, Item=ITEM))
    assert changed == [4]


# ---------------------------------------------------------------------------- PySpark

MAIN = target_reconciliation.TargetTable("Db.s.T", ("db", "s", "t odd"), (("Id", "int", False), ("Name", "string", True)))
OTHER = target_reconciliation.TargetTable("Db.s.Other", ("db", "s", "other"), (("K", "int", False), ("D", "date", True)))
MODE = target_reconciliation.TargetTable("Db.s.Mode", ("db", "s", "mode"), (("Mode", "string", False),))

MODULE = '''
def usp(ss):
    with ss.scope("s.usp", procedure_call=True):
        spark = ss.spark
        mode = spark.read.table("`db`.`s`.`mode`").first()["Mode"]
        t = spark.read.table("`db`.`s`.`t odd`")
        if mode == "sets":
            ss.print("first line")
            ss.print("second line")
            letters = spark.createDataFrame([("z", 4)], "Letter string, N int")
            return ss.result(7, {}, [t.select("Name"), letters, t.filter("Id > 1").select("Id")])
        if mode == "nothing":
            return ss.result(-4, {}, [])
        if mode == "write":
            spark.sql("UPDATE `db`.`s`.`other` SET K = K + 10")
            return ss.result(0, {}, [])
        spark.createDataFrame([(9, "late")], "Id int, Name string").writeTo("`db`.`s`.`t odd`").append()
        raise RuntimeError("failed after writing")
'''

T_ROWS = (("1", "Ann"), ("2", None), ("3", "Cy "))
OTHER_ROWS = (("5", "2020-02-29"), ("6", None))


def spark_input(mode: str) -> TestInput:
    return TestInput(len(mode), "visible", {"Db.s.T": TableRows(("Id", "Name"), T_ROWS),
                                            "Db.s.Other": TableRows(("K", "D"), OTHER_ROWS),
                                            "Db.s.Mode": TableRows(("Mode",), ((mode,),))})


@pytest.fixture(scope="module")
def spark_runner(tmp_path_factory):
    root = tmp_path_factory.mktemp("procedure") / "project"
    (root / "generated").mkdir(parents=True)
    (root / "generated" / "__init__.py").write_text("", encoding="utf-8")
    (root / "generated" / "usp.py").write_text(textwrap.dedent(MODULE), encoding="utf-8")
    made = target_reconciliation.Runner(root, "generated.usp", "usp", [MAIN, OTHER, MODE], label=RUN)
    yield made
    made.close()


def state(seen, identity):
    found = seen.after_state[identity]
    return [(c.name, c.type) for c in found.columns], sorted(found.rows, key=repr)


def rows(*values):
    return sorted(values, key=repr)


def test_c6_a_procedure_result_is_observed_with_every_result_set_and_every_table(spark_runner):
    seen = spark_runner.observe(spark_input("sets"))
    assert seen.error is None
    names, letters, ids = seen.result_sets
    assert [(c.name, c.type) for c in names.columns] == [("Name", {"spark": "string"})]
    assert sorted(names.rows, key=repr) == rows(("Ann",), (None,), ("Cy ",))
    assert [(c.name, c.type) for c in letters.columns] == [("Letter", {"spark": "string"}), ("N", {"spark": "int"})]
    assert letters.rows == (("z", "4"),)
    assert sorted(ids.rows) == [("2",), ("3",)]
    assert seen.return_value == 7
    assert seen.messages == ("first line", "second line")
    assert set(seen.after_state) == {"Db.s.T", "Db.s.Other", "Db.s.Mode"}
    assert state(seen, "Db.s.T") == ([("Id", {"spark": "int"}), ("Name", {"spark": "string"})], rows(*T_ROWS))
    assert state(seen, "Db.s.Other") == ([("K", {"spark": "int"}), ("D", {"spark": "date"})], rows(*OTHER_ROWS))


def test_c6_writes_show_in_the_after_state_and_the_next_input_starts_clean(spark_runner):
    written = spark_runner.observe(spark_input("write"))
    assert written.error is None and written.result_sets == () and written.return_value == 0
    assert state(written, "Db.s.Other")[1] == rows(("15", "2020-02-29"), ("16", None))
    assert state(written, "Db.s.T")[1] == rows(*T_ROWS)

    quiet = spark_runner.observe(spark_input("nothing"))
    assert quiet.result_sets == () and quiet.return_value == -4 and quiet.messages == ()
    assert state(quiet, "Db.s.Other")[1] == rows(*OTHER_ROWS)


def test_c6_the_after_state_is_observed_after_an_error_too(spark_runner):
    seen = spark_runner.observe(spark_input("fail"))
    assert seen.error is not None and "failed after writing" in seen.error.text
    assert state(seen, "Db.s.T")[1] == rows(*T_ROWS, ("9", "late"))
    assert state(seen, "Db.s.Other")[1] == rows(*OTHER_ROWS)
