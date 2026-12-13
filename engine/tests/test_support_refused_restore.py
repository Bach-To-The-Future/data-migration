"""A refused restore ends the transaction, and nothing the run does afterwards can commit over it or write the tables the
refused transaction wrote (ADR 0002, amended; ADR 0021). The refusal is simulated by a commit another writer made, or by
files VACUUM removed (as the up-front check sees them). Each test builds one refused state and checks everything that
applies to it, in order, because each setup is expensive."""
import pytest

import migrt_spark as lib
import test_support_leases as lease_tests
from support_harness import C, FK
from test_support_leases import FLAGGED, REFUSALS, config, refuse, state_rows, tables

pytestmark = pytest.mark.slow

stopped_clock = lease_tests.stopped_clock          # the lease tests' stopped clock, autouse here too

START_T1 = [(1, 10), (2, 20)]
START_P = [(1, 10), (2, 20)]
START_K = [(1, 1, 5), (2, 2, 6)]
WRITES = ["plain", "new-tx", "trigger", "cascade", "temp"]


def setup(duo):
    """T1 and T2 (from the lease tests); an after-insert trigger on T2 that writes T1; a parent P with a child K whose
    foreign key cascades on delete and update and whose check refuses a parent key of 100 or more, so a cascading update
    of P fails after P is written; and a temp table #t. Returns the run's session, which seeded P, K and #t itself."""
    tables(duo)
    duo.table("P", [C("Id", "int", nullable=False), C("V", "int")], primary_key=("Id",))
    duo.table("K", [C("Id", "int", nullable=False), C("PId", "int"), C("V", "int")], primary_key=("Id",),
              checks=(lib.Check("CK_K", "PId < 100", ("PId",)),),
              fks=(FK("FK_K", ("PId",), "P", ("Id",), on_delete="CASCADE", on_update="CASCADE"),))
    duo.with_triggers("T2", lib.Trigger("trT2", "after", frozenset({"insert"}),
                                        lambda ss, i, d: ss.update(duo.target("T1"), set={"V": 3}, where="Id = 1")))
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    ss.insert_values(duo.target("P"), [{"Id": 1, "V": 10}, {"Id": 2, "V": 20}])
    ss.insert_values(duo.target("K"), [{"Id": 1, "PId": 1, "V": 5}, {"Id": 2, "PId": 2, "V": 6}])
    ss.create_temp_table(lib.TableSpec(target="#t", database=duo.database, schema="dbo", name="#t",
                                       columns=(lib.Column("Id", "INT"),)))
    ss.insert_values("#t", [{"Id": 1}])
    return ss


def write_in_tx(duo, ss):
    """The refused transaction's writes: T1, the child K and the temp table #t."""
    ss.update(duo.target("T1"), set={"V": 0})
    ss.update(duo.target("K"), set={"V": 0}, where="Id = 1")
    ss.insert_values("#t", [{"Id": 2}])


def refused(duo, files_gone, ss, kind):
    """Leave `ss` after a refused restore of `kind`, outside any `with` block, with VACUUM's files missing as the check
    sees them (through `files_gone`, which the caller lifts); returns the refusal. Asserts that it propagated."""
    ss.begin_transaction()
    if kind == "savepoint":
        ss.save_transaction("s1")
    write_in_tx(duo, ss)
    refuse(duo, files_gone, "vacuumed")
    with pytest.raises(lib.VersionVacuumed) as caught:
        if kind == "rollback":
            ss.rollback_transaction()
        elif kind == "savepoint":
            ss.rollback_to_save_point("s1")
        else:                                                   # one failed statement in the explicit transaction
            ss.update(duo.target("P"), set={"Id": 500}, where="Id = 1")   # P is written, the cascade into K fails CK_K
    return caught.value


def tx_rows(duo):
    return sorted((r.key, r.value, r.status) for r in state_rows(duo, "kind = 'tx'"))


def contents(duo, ss):
    return (duo.delta_rows("T1", ["Id", "V"], "Id"), duo.delta_rows("T2", ["Id", "V"], "Id"),
            duo.delta_rows("P", ["Id", "V"], "Id"), duo.delta_rows("K", ["Id", "PId", "V"], "Id"),
            sorted(r[0] for r in ss.table("#t").collect()))


def is_3902(err):
    return isinstance(err, lib.TsqlError) and (err.error_class, err.number) == ("transaction_request_without_begin", 3902)


def write_after(duo, ss, write):
    """A later write by the run that reaches a table the refused transaction wrote."""
    if write == "plain":
        ss.update(duo.target("T1"), set={"V": 77}, where="Id = 2")
    elif write == "new-tx":
        with ss.transaction():
            ss.insert_values(duo.target("K"), [{"Id": 9, "PId": 2, "V": 9}])
    elif write == "trigger":
        ss.insert_values(duo.target("T2"), [{"Id": 5, "V": 50}])         # T2 is not refused; its trigger writes T1
    elif write == "cascade":
        ss.delete(duo.target("P"), where="Id = 1")                       # cascades into K
    else:
        ss.insert_values("#t", [{"Id": 3}])


def refused_table(duo, kind, write):
    """The refused table a later write reaches first; None for the temp table, whose stored name is the library's. In the
    failed-statement kind the refused transaction wrote P too, so the cascade's delete is stopped at P itself."""
    if write == "cascade":
        return duo.target("P") if kind == "statement" else duo.target("K")
    return {"plain": duo.target("T1"), "new-tx": duo.target("K"), "trigger": duo.target("T1"), "temp": None}[write]


@pytest.mark.parametrize("kind", ["rollback", "savepoint", "statement"])
def test_1_to_5_after_a_refused_restore_the_run_cannot_commit_or_write_the_refused_tables_and_a_retry_restores_them(
        duo, kind):
    ss = setup(duo)
    files_gone = pytest.MonkeyPatch()
    try:
        refusal = refused(duo, files_gone, ss, kind)            # criterion 1: the refusal propagated
    finally:
        files_gone.undo()                                       # VACUUM no longer in the way: the retry can restore
    rows = tx_rows(duo)
    assert rows and {s for _, _, s in rows} == {FLAGGED}, "criterion 1/2: the entries stay, flagged"
    assert duo.target("T1") in {k.split("|", 1)[1] for k, _, _ in rows}, "criterion 1/2: the transaction's entries"
    if kind != "rollback":
        assert (ss.trancount, ss.xact_state()) == (0, 0), "criterion 1: the refused partial restore ends the transaction"

    before = contents(duo, ss)
    with pytest.raises(lib.TsqlError) as err:
        ss.commit_transaction()
    assert is_3902(err.value), ("criterion 2: COMMIT is 3902", err.value.error_class, err.value.number)
    assert tx_rows(duo) == rows, "criterion 2: the commit keeps the flagged entries"
    assert contents(duo, ss) == before, "criterion 2: the commit writes nothing"

    for write in WRITES:
        with pytest.raises(Exception) as err:
            write_after(duo, ss, write)
        what = f"criterion 3 ({write})"
        assert isinstance(err.value, lib.WriteAfterRefusedRestore), (what, repr(err.value))
        table = err.value.table
        expected = refused_table(duo, kind, write)
        if expected is not None:
            assert table == expected, what
        else:
            assert table, what                                  # "#t" or its scratch table's name
        message = str(err.value)
        assert table in message, f"{what}: the message names the table"
        assert str(refusal) in message, f"{what}: the message carries the refusal"
        assert "recovery" in message, f"{what}: the message says recovery"
        assert contents(duo, ss) == before, f"{what}: nothing written, a multi-table statement undone as a whole"
        assert tx_rows(duo) == rows, f"{what}: the flagged entries are untouched"

    ss.update(duo.target("T2"), set={"V": 11}, where="Id = 1")
    assert duo.delta_rows("T2", ["Id", "V"], "Id") == [(1, 11)], "criterion 4 (plain)"
    with ss.transaction():
        ss.update(duo.target("T2"), set={"V": 44}, where="Id = 1")
    assert (ss.trancount, ss.xact_state()) == (0, 0), "criterion 4 (new transaction): it commits and ends"
    assert duo.delta_rows("T2", ["Id", "V"], "Id") == [(1, 44)], "criterion 4 (new transaction)"
    assert tx_rows(duo) == rows, "criterion 4: the flagged entries are untouched"

    try:
        ss.close()
    except REFUSALS:
        pass                                                    # the contract leaves close's own report open
    lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo))
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == START_T1, "criterion 5: T1 back to its start version"
    assert duo.delta_rows("P", ["Id", "V"], "Id") == START_P, "criterion 5: P back to its start version"
    assert duo.delta_rows("K", ["Id", "PId", "V"], "Id") == START_K, "criterion 5: K back to its start version"
    assert tx_rows(duo) == [], "criterion 5: the flagged entries are gone"


def test_2_leaving_a_block_normally_after_a_caught_refused_rollback_is_3902(duo, monkeypatch):
    tables(duo)
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    rows, before = [], None                                 # set inside the block, before it is left
    with pytest.raises(lib.TsqlError) as err:
        with ss.transaction() as tx:
            ss.update(duo.target("T1"), set={"V": 0})
            refuse(duo, monkeypatch, "foreign")
            with pytest.raises(lib.RestoreRefused):
                tx.rollback()
            rows = tx_rows(duo)
            before = duo.delta_rows("T1", ["Id", "V"], "Id")
    assert is_3902(err.value), ("criterion 2: leaving the block is 3902", err.value.error_class, err.value.number)
    assert rows and {s for _, _, s in rows} == {FLAGGED} and tx_rows(duo) == rows, "criterion 2: the entries stay flagged"
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == before, "criterion 2: nothing written"
    assert ss.trancount == 0, "criterion 2: no transaction left open"


def test_2_a_refused_rollback_to_that_leaves_the_block_is_not_replaced(duo, monkeypatch):
    tables(duo)
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    with pytest.raises(REFUSALS) as err:
        with ss.transaction() as tx:
            tx.save("s1")
            ss.update(duo.target("T1"), set={"V": 0})
            refuse(duo, monkeypatch, "vacuumed")
            tx.rollback_to("s1")
    assert type(err.value) is lib.VersionVacuumed, ("criterion 2: the refusal is not replaced", repr(err.value))
    assert duo.target("T1") in str(err.value), "criterion 2: it is the refusal of T1"
