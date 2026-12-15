"""Foreign-key checks and referential actions lease the tables they read (ADR 0021): a write takes the exclusive write
lease on every table its constraint checks and its referential actions read, so another job cannot change them between
the check and the write. Job A and job B are two open sessions of different jobs. Test names carry the criterion number."""
import os
import threading
import time

import pytest
from pyspark.sql import functions as F

import migrt_spark as lib
import test_support_leases as lease_tests
from migrt_spark import constraints
from migrt_spark.state import StateTable
from support_harness import C, FK
from test_support_leases import EXPIRY, config, leases, refuse, state_rows

pytestmark = pytest.mark.slow

stopped_clock = lease_tests.stopped_clock          # the lease tests' stopped clock, autouse here too

KEY = [C("Id", "int", nullable=False), C("V", "int")]


def child_columns(fk_column="PId"):
    return [C("Id", "int", nullable=False), C(fk_column, "int"), C("V", "int")]


def parent_and_child(duo):
    """P (1, 2, 3) and K, whose NO ACTION foreign key references P; K's rows reference P 1 and 2."""
    duo.table("P", KEY, primary_key=("Id",))
    duo.table("K", child_columns(), primary_key=("Id",), fks=(FK("FK_K_P", ("PId",), "P", ("Id",)),))
    setup = duo.session(job="setup", run="setup")
    setup.insert_values(duo.target("P"), [{"Id": 1, "V": 10}, {"Id": 2, "V": 20}, {"Id": 3, "V": 30}])
    setup.insert_values(duo.target("K"), [{"Id": 1, "PId": 1, "V": 5}, {"Id": 2, "PId": 2, "V": 6}])
    setup.close()


START_P = [(1, 10), (2, 20), (3, 30)]
START_K = [(1, 1, 5), (2, 2, 6)]


def p_rows(duo):
    return duo.delta_rows("P", ["Id", "V"], "Id")


def k_rows(duo):
    return duo.delta_rows("K", ["Id", "PId", "V"], "Id")


def a_writes_k(duo, ss, verb):
    """A's write to the child that sets its foreign-key column to P 3."""
    if verb == "insert":
        ss.insert_values(duo.target("K"), [{"Id": 7, "PId": 3, "V": 70}])
    else:
        ss.update(duo.target("K"), set={"PId": 3}, where="Id = 1")


def b_changes_p3(duo, ss, action):
    if action == "delete":
        ss.delete(duo.target("P"), where="Id = 3")
    else:
        ss.update(duo.target("P"), set={"Id": 30}, where="Id = 3")


# ---------------------------------------------------------------------------------------------------------- criterion 1

@pytest.mark.parametrize("verb", ["insert", "update-fk"])
def test_1_a_write_to_a_child_leases_the_parent_it_reads(duo, verb):
    parent_and_child(duo)
    a = duo.session(job="a", run="ra", config=config(duo))
    a_writes_k(duo, a, verb)
    assert leases(duo).get(duo.target("P")) == ("a", "ra"), "the parent is leased to A"
    b = duo.session(job="b", run="rb", config=config(duo))
    for action in ("delete", "key-update"):
        with pytest.raises(lib.LeaseHeld):
            b_changes_p3(duo, b, action)
    assert p_rows(duo) == START_P


@pytest.mark.parametrize("verb", ["insert", "update-fk"])
@pytest.mark.parametrize("action", ["delete", "key-update"])
def test_1_b_acting_between_as_check_and_as_write_is_refused_and_leaves_no_orphan(duo, monkeypatch, verb, action):
    parent_and_child(duo)
    a = duo.session(job="a", run="ra", config=config(duo))
    b = duo.session(job="b", run="rb", config=config(duo))
    real = constraints.check_foreign_keys
    seen: dict[str, object] = {}

    def between(*args, **kwargs):
        result = real(*args, **kwargs)
        if "reached" not in seen:                        # A's check has passed; its write has not happened yet
            seen["reached"] = True
            try:
                b_changes_p3(duo, b, action)
                seen["b"] = "wrote"
            except lib.LeaseHeld as exc:
                seen["b"] = exc
        return result

    monkeypatch.setattr(constraints, "check_foreign_keys", between)
    a_writes_k(duo, a, verb)
    monkeypatch.undo()
    assert seen.get("reached"), "the hook between A's check and A's write was reached"
    assert isinstance(seen["b"], lib.LeaseHeld), f"B's change of the parent went through: {seen['b']!r}"
    assert p_rows(duo) == START_P
    parents = {i for i, _ in p_rows(duo)}
    assert all(pid in parents for _, pid, _ in k_rows(duo) if pid is not None), f"orphan rows: {k_rows(duo)}"
    assert 3 in {pid for _, pid, _ in k_rows(duo)}, "A's write landed"


@pytest.mark.parametrize("verb", ["insert", "update-fk"])
def test_1_c_when_b_holds_the_parent_a_is_refused_naming_it_and_writes_nothing(duo, verb):
    parent_and_child(duo)
    b = duo.session(job="b", run="rb", config=config(duo))
    b.update(duo.target("P"), set={"V": 99}, where="Id = 1")
    a = duo.session(job="a", run="ra", config=config(duo))
    with pytest.raises(lib.LeaseHeld) as held:
        a_writes_k(duo, a, verb)
    assert (held.value.table, held.value.holder_job, held.value.holder_run) == (duo.target("P"), "b", "rb")
    assert k_rows(duo) == START_K


# ---------------------------------------------------------------------------------------------------------- criterion 2

def family(duo):
    """P with three children: K1 (NO ACTION), K2 (CASCADE) and K3 (SET NULL), on delete and on update; and G, a NO ACTION
    child of K2. Deleting P 2 or changing its key cascades into K2's row 1 and nulls K3's row 1; G references K2's row 2."""
    duo.table("P", KEY, primary_key=("Id",))
    duo.table("K1", child_columns(), primary_key=("Id",), fks=(FK("FK_K1", ("PId",), "P", ("Id",)),))
    duo.table("K2", child_columns(), primary_key=("Id",),
              fks=(FK("FK_K2", ("PId",), "P", ("Id",), on_delete="CASCADE", on_update="CASCADE"),))
    duo.table("K3", child_columns(), primary_key=("Id",),
              fks=(FK("FK_K3", ("PId",), "P", ("Id",), on_delete="SET NULL", on_update="SET NULL"),))
    duo.table("G", child_columns("KId"), primary_key=("Id",), fks=(FK("FK_G", ("KId",), "K2", ("Id",)),))
    setup = duo.session(job="setup", run="setup")
    setup.insert_values(duo.target("P"), [{"Id": 1, "V": 10}, {"Id": 2, "V": 20}, {"Id": 3, "V": 30}])
    setup.insert_values(duo.target("K1"), [{"Id": 1, "PId": 1, "V": 0}])
    setup.insert_values(duo.target("K2"), [{"Id": 1, "PId": 2, "V": 0}, {"Id": 2, "PId": 1, "V": 0}])
    setup.insert_values(duo.target("K3"), [{"Id": 1, "PId": 2, "V": 0}])
    setup.insert_values(duo.target("G"), [{"Id": 1, "KId": 2, "V": 0}])
    setup.close()


def family_rows(duo):
    return {name: duo.delta_rows(name, cols, "Id") for name, cols in (
        ("P", ["Id", "V"]), ("K1", ["Id", "PId", "V"]), ("K2", ["Id", "PId", "V"]), ("K3", ["Id", "PId", "V"]),
        ("G", ["Id", "KId", "V"]))}


def a_changes_p2(duo, ss, statement):
    if statement == "delete":
        ss.delete(duo.target("P"), where="Id = 2")
    else:
        ss.update(duo.target("P"), set={"Id": 5}, where="Id = 2")


@pytest.mark.parametrize("statement,expected", [
    ("delete", {"P", "K1", "K2", "K3", "G"}),
    ("update-key", {"P", "K1", "K2", "K3"}),
])
def test_2_a_change_of_a_parent_leases_every_child_under_every_action_and_what_the_actions_reach(duo, statement, expected):
    family(duo)
    a = duo.session(job="a", run="ra", config=config(duo))
    a_changes_p2(duo, a, statement)
    held = {k for k, v in leases(duo).items() if v == ("a", "ra")}
    missing = {duo.target(n) for n in expected} - held
    assert not missing, f"not leased: {sorted(missing)}"
    rows = family_rows(duo)
    assert rows["K3"] == [(1, None, 0)], "the statement ran: K3's row was set to null"


@pytest.mark.parametrize("statement,held_by_b", [
    ("delete", "K1"), ("delete", "K2"), ("delete", "K3"), ("delete", "G"),
    ("update-key", "K1"), ("update-key", "K3"),
])
def test_2_when_b_holds_any_of_them_a_is_refused_and_no_user_table_changes(duo, statement, held_by_b):
    family(duo)
    b = duo.session(job="b", run="rb", config=config(duo))
    b.update(duo.target(held_by_b), set={"V": 0}, where="Id = 1")
    before = family_rows(duo)
    a = duo.session(job="a", run="ra", config=config(duo))
    with pytest.raises(lib.LeaseHeld) as held:
        a_changes_p2(duo, a, statement)
    assert held.value.table == duo.target(held_by_b)
    assert family_rows(duo) == before


def grandchild_through_a_cascaded_key(duo):
    """P; K, whose PId cascades on P's key update and is itself unique and referenced by G (NO ACTION). Changing P 2's key
    rewrites K 1's PId, which G's foreign key reads; G references K's PId 1 only, so the statement succeeds."""
    duo.table("P", KEY, primary_key=("Id",))
    duo.table("K", child_columns(), primary_key=("Id",), uniques=(lib.Unique("UQ_K_PId", ("PId",)),),
              fks=(FK("FK_K", ("PId",), "P", ("Id",), on_update="CASCADE"),))
    duo.table("G", child_columns("KP"), primary_key=("Id",), fks=(FK("FK_G", ("KP",), "K", ("PId",)),))
    setup = duo.session(job="setup", run="setup")
    setup.insert_values(duo.target("P"), [{"Id": 1, "V": 10}, {"Id": 2, "V": 20}])
    setup.insert_values(duo.target("K"), [{"Id": 1, "PId": 2, "V": 0}, {"Id": 2, "PId": 1, "V": 0}])
    setup.insert_values(duo.target("G"), [{"Id": 1, "KP": 1, "V": 0}])
    setup.close()
    return ["P", "K", "G"], "G", lambda ss: ss.update(duo.target("P"), set={"Id": 5}, where="Id = 2")


def second_parent_of_the_set_column(duo, action):
    """P and Q; K's PId references both, and P's foreign key sets it (to null, or to its default 0) when P's row goes.
    Q's foreign key on the same column then reads Q."""
    duo.table("P", KEY, primary_key=("Id",))
    duo.table("Q", KEY, primary_key=("Id",))
    duo.table("K", [C("Id", "int", nullable=False), C("PId", "int", default="0"), C("V", "int")], primary_key=("Id",),
              fks=(FK("FK_K_P", ("PId",), "P", ("Id",), on_delete=action), FK("FK_K_Q", ("PId",), "Q", ("Id",))))
    setup = duo.session(job="setup", run="setup")
    for parent in ("P", "Q"):
        setup.insert_values(duo.target(parent), [{"Id": 0, "V": 0}, {"Id": 1, "V": 10}, {"Id": 2, "V": 20}])
    setup.insert_values(duo.target("K"), [{"Id": 1, "PId": 2, "V": 0}])
    setup.close()
    return ["P", "Q", "K"], "Q", lambda ss: ss.delete(duo.target("P"), where="Id = 2")


@pytest.mark.parametrize("case", ["grandchild-cascade", "second-parent-set-null", "second-parent-set-default"])
def test_2_what_referential_actions_reach_in_turn_is_leased(duo, case):
    if case == "grandchild-cascade":
        names, held_by_b, statement = grandchild_through_a_cascaded_key(duo)
    else:
        names, held_by_b, statement = second_parent_of_the_set_column(duo, case.split("-", 2)[2].replace("-", " ").upper())
    columns = {"P": ["Id", "V"], "Q": ["Id", "V"], "K": ["Id", "PId", "V"], "G": ["Id", "KP", "V"]}

    def rows():
        return {n: duo.delta_rows(n, columns[n], "Id") for n in names}

    b = duo.session(job="b", run="rb", config=config(duo))
    b.update(duo.target(held_by_b), set={"V": 7}, where="Id = 1")
    before = rows()
    a = duo.session(job="a", run="ra", config=config(duo))
    with pytest.raises(lib.LeaseHeld) as held:
        statement(a)
    assert held.value.table == duo.target(held_by_b)
    assert rows() == before, "no user table changes"


# ---------------------------------------------------------------------------------------------------------- criterion 3

def test_3_nothing_else_is_leased(duo):
    family(duo)
    cases = [
        ("update of K2's plain column", lambda ss: ss.update(duo.target("K2"), set={"V": 1}), {"K2"}),
        ("update of P's plain column", lambda ss: ss.update(duo.target("P"), set={"V": 1}), {"P"}),
        ("insert into a parent", lambda ss: ss.insert_values(duo.target("P"), [{"Id": 8, "V": 80}]), {"P"}),
        ("delete from a child", lambda ss: ss.delete(duo.target("K1"), where="Id = 1"), {"K1"}),
    ]
    for n, (what, write, expected) in enumerate(cases):
        ss = duo.session(job="a", run=f"ra{n}", config=config(duo))
        write(ss)
        assert set(leases(duo)) == {duo.target(t) for t in expected}, what
        ss.close()
    ss = duo.session(job="a", run="rdel", config=config(duo))
    ss.delete(duo.target("K2"), where="Id = 1")                       # K2 references P
    assert duo.target("P") not in leases(duo), "a delete leases no parent of its own table"
    assert duo.target("K2") in leases(duo)


def test_3_an_instead_of_triggers_statement_takes_no_parent_or_child_lease(duo):
    parent_and_child(duo)
    duo.table("V", child_columns(), primary_key=("Id",), fks=(FK("FK_V_P", ("PId",), "P", ("Id",)),))
    duo.table("VK", child_columns("VId"), primary_key=("Id",), fks=(FK("FK_VK_V", ("VId",), "V", ("Id",)),))
    duo.table("L", KEY, primary_key=("Id",))
    setup = duo.session(job="setup", run="setup")
    setup.insert_values(duo.target("V"), [{"Id": 1, "PId": 1, "V": 0}])
    setup.insert_values(duo.target("VK"), [{"Id": 1, "VId": 1, "V": 0}])
    setup.close()
    counter = iter(range(100, 200))

    def log(ss, inserted, deleted):
        ss.insert_values(duo.target("L"), [{"Id": next(counter), "V": 0}])

    duo.with_triggers("V", lib.Trigger("trV", "instead_of", frozenset({"insert", "update", "delete"}), log))
    statements = [
        ("insert", lambda ss: ss.insert_values(duo.target("V"), [{"Id": 2, "PId": 2, "V": 0}])),
        ("update of the foreign key and the referenced key",
         lambda ss: ss.update(duo.target("V"), set={"PId": 3, "Id": 9}, where="Id = 1")),
        ("delete", lambda ss: ss.delete(duo.target("V"), where="Id = 1")),
    ]
    for n, (what, write) in enumerate(statements):
        ss = duo.session(job="a", run=f"ra{n}", config=config(duo))
        write(ss)
        taken = set(leases(duo))
        assert duo.target("L") in taken, f"{what}: the trigger's own write leases as usual"
        assert not taken & {duo.target("P"), duo.target("VK")}, f"{what}: no parent or child lease: {sorted(taken)}"
        ss.close()
    assert len(duo.delta_rows("L", ["Id"], "Id")) == 3, "each trigger ran"


# ---------------------------------------------------------------------------------------------------------- criterion 4

@pytest.mark.parametrize("statement", ["insert", "delete"])
def test_4_leases_are_taken_in_order_of_lowercased_name_and_the_first_held_is_named(duo, statement):
    # The lowercased order and the plain order differ here: "Bp" < "aq" but "aq" < "bp"; "Zk" < "yk" but "yk" < "zk".
    if statement == "insert":
        duo.table("Bp", KEY, primary_key=("Id",))
        duo.table("aq", KEY, primary_key=("Id",))
        duo.table("Ck", [C("Id", "int", nullable=False), C("BId", "int"), C("AId", "int"), C("V", "int")],
                  primary_key=("Id",), fks=(FK("FK_Ck_Bp", ("BId",), "Bp", ("Id",)), FK("FK_Ck_aq", ("AId",), "aq", ("Id",))))
        held_by_b, first = ("Bp", "aq"), "aq"
    else:
        duo.table("Mp", KEY, primary_key=("Id",))
        duo.table("Zk", child_columns(), primary_key=("Id",), fks=(FK("FK_Zk", ("PId",), "Mp", ("Id",)),))
        duo.table("yk", child_columns(), primary_key=("Id",), fks=(FK("FK_yk", ("PId",), "Mp", ("Id",)),))
        held_by_b, first = ("Zk", "yk"), "yk"
    setup = duo.session(job="setup", run="setup")
    for name in held_by_b:
        setup.insert_values(duo.target(name), [{"Id": 1, "V": 1}])
    if statement == "delete":
        setup.insert_values(duo.target("Mp"), [{"Id": 1, "V": 1}, {"Id": 2, "V": 2}])
    setup.close()
    b = duo.session(job="b", run="rb", config=config(duo))
    for name in held_by_b:
        b.update(duo.target(name), set={"V": 5})
    a = duo.session(job="a", run="ra", config=config(duo))
    with pytest.raises(lib.LeaseHeld) as held:
        if statement == "insert":
            a.insert_values(duo.target("Ck"), [{"Id": 1, "BId": 1, "AId": 1, "V": 0}])
        else:
            a.delete(duo.target("Mp"), where="Id = 2")
    assert (held.value.table or "").lower() == duo.target(first).lower()


# ---------------------------------------------------------------------------------------------------------- criterion 5

@pytest.mark.parametrize("refused", ["parent", "child"])
def test_5_a_table_only_read_after_a_refused_restore_is_still_read_and_never_written(duo, refused):
    parent_and_child(duo)
    a = duo.session(job="a", run="ra", config=config(duo))
    table = "P" if refused == "parent" else "K"
    a.begin_transaction()
    a.update(duo.target(table), set={"V": 0})
    files_gone = pytest.MonkeyPatch()
    try:
        refuse(duo, files_gone, "vacuumed")
        with pytest.raises((lib.RestoreRefused, lib.VersionVacuumed)):
            a.rollback_transaction()
    finally:
        files_gone.undo()
    if refused == "parent":
        a.insert_values(duo.target("K"), [{"Id": 9, "PId": 3, "V": 90}])    # reads P
        assert (9, 3, 90) in k_rows(duo)
    else:
        a.delete(duo.target("P"), where="Id = 3")                          # reads its NO ACTION child K
        assert 3 not in {i for i, _ in p_rows(duo)}
    with pytest.raises(lib.WriteAfterRefusedRestore):
        a.update(duo.target(table), set={"V": 1}, where="Id = 1")


@pytest.mark.parametrize("read", ["parent", "child"])
def test_5_an_expired_lease_on_a_table_only_read_is_taken_over_after_undoing_the_dead_runs_transaction(duo, read):
    parent_and_child(duo)
    dead = duo.session(job="nightly", run="r1", config=config(duo))
    dead.transaction().__enter__()
    if read == "parent":
        dead.insert_values(duo.target("P"), [{"Id": 5, "V": 50}])        # undone, P 5 no longer exists
    else:
        dead.delete(duo.target("K"), where="Id = 1")                     # undone, K 1 references P 1 again
    dead.abandon()
    other = duo.session(job="other", run="r2", config=config(duo))      # its start-up sees a live lease
    duo.clock.skip(EXPIRY + 1)
    with pytest.raises(lib.TsqlError) as err:
        if read == "parent":
            other.insert_values(duo.target("K"), [{"Id": 9, "PId": 5, "V": 0}])
        else:
            other.delete(duo.target("P"), where="Id = 1")
    assert err.value.number == 547, "the foreign key is checked against the restored table"
    assert p_rows(duo) == START_P and k_rows(duo) == START_K
    assert state_rows(duo, "kind = 'tx'") == []
    taken = duo.target("P") if read == "parent" else duo.target("K")
    assert leases(duo).get(taken) == ("other", "r2")


# ---------------------------------------------------------------------------------------------------------- criterion 6

@pytest.mark.parametrize("stall", ["before-claim", "inside-claim"])
def test_6_two_jobs_asking_for_one_lease_leave_exactly_one_holder_wherever_one_stalls(duo, monkeypatch, tmp_path, stall):
    lease_tests.tables(duo)
    a = duo.session(job="a", run="ra", config=config(duo))          # "ra" < "rb": A would keep a doubled lease row
    b = duo.session(job="b", run="rb", config=config(duo))
    target = duo.target("T1")
    entered, release = str(tmp_path / "entered"), str(tmp_path / "release")
    stalled = threading.Event()
    go_on = threading.Event()
    gated: dict[str, bool] = {}
    a_thread: dict[str, threading.Thread] = {}

    def is_a() -> bool:
        return threading.current_thread() is a_thread.get("t")

    def first_lease_call(args, kwargs) -> bool:
        kind = args[0] if args else kwargs.get("kind")
        key = args[1] if len(args) > 1 else kwargs.get("key")
        if is_a() and kind == "lease" and key == target and not gated:
            gated["yes"] = True
            return True
        return False

    if stall == "before-claim":
        real_insert = StateTable.insert_if_absent

        def insert_if_absent(self, *args, **kwargs):
            if first_lease_call(args, kwargs):                  # A has checked the lease and not claimed it yet
                stalled.set()
                assert go_on.wait(300), "the test never released A"
            return real_insert(self, *args, **kwargs)

        monkeypatch.setattr(StateTable, "insert_if_absent", insert_if_absent)
    else:
        real_source = StateTable._source

        def gate(value):
            import os as os_
            import time as time_
            open(entered, "w").close()
            for _ in range(3000):                               # a guard only: the test releases it by the file
                if os_.path.exists(release):
                    break
                time_.sleep(0.1)
            return True

        gate_udf = F.udf(gate, "boolean").asNondeterministic()

        def source(self, *args, **kwargs):
            df = real_source(self, *args, **kwargs)
            if first_lease_call(args, kwargs):                  # runs inside the claim's MERGE, after it read the table
                return df.where(gate_udf(F.col("kind")))
            return df
        monkeypatch.setattr(StateTable, "_source", source)

    outcome: dict[str, object] = {}

    def attempt(name, ss, value):
        try:
            ss.update(target, set={"V": value})
            outcome[name] = "won"
        except lib.LeaseHeld:
            outcome[name] = "held"
        except Exception as exc:                                    # reported, never swallowed
            outcome[name] = exc

    t = threading.Thread(target=attempt, args=("a", a, 1))
    a_thread["t"] = t
    t.start()
    if stall == "before-claim":
        assert stalled.wait(300), "A never reached its claim"
    else:
        for _ in range(3000):
            if os.path.exists(entered) or not t.is_alive():
                break
            time.sleep(0.1)
        assert os.path.exists(entered), f"A's claim never ran its MERGE: {outcome}"
    attempt("b", b, 2)                                              # B asks for the same lease while A is stalled
    if stall == "before-claim":
        go_on.set()
    else:
        open(release, "w").close()
    t.join(600)
    assert not t.is_alive(), "A did not finish"
    monkeypatch.undo()
    assert sorted(map(str, outcome.values())) == ["held", "won"], outcome
    winner = "a" if outcome["a"] == "won" else "b"
    holders = [(r.job, r.run) for r in state_rows(duo, f"kind = 'lease' AND key = '{target}'")]
    assert holders == [(winner, "r" + winner)], holders
    value = 1 if winner == "a" else 2
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, value), (2, value)]


# ---------------------------------------------------------------------------------------------------------- criterion 7

@pytest.mark.parametrize("held_by_b", [None, "T", "P"])
def test_7_an_update_of_the_identity_column_is_refused_before_any_lease(duo, held_by_b):
    """T's Id is an identity; its PId references P. A's UPDATE sets both the identity and the foreign-key column."""
    duo.table("P", KEY, primary_key=("Id",))
    duo.table("T", [C("Id", "int", nullable=False, identity=(1, 1)), C("PId", "int"), C("V", "int")],
              primary_key=("Id",), fks=(FK("FK_T_P", ("PId",), "P", ("Id",)),))
    setup = duo.session(job="setup", run="setup")
    setup.insert_values(duo.target("P"), [{"Id": 1, "V": 10}, {"Id": 2, "V": 20}])
    setup.insert_values(duo.target("T"), [{"PId": 1, "V": 0}])
    setup.close()
    if held_by_b:
        b = duo.session(job="b", run="rb", config=config(duo))
        b.update(duo.target(held_by_b), set={"V": 7})
    before = (duo.delta_rows("P", ["Id", "V"], "Id"), duo.delta_rows("T", ["Id", "PId", "V"], "Id"))
    a = duo.session(job="a", run="ra", config=config(duo))
    with pytest.raises(lib.TsqlError) as err:
        a.update(duo.target("T"), set={"Id": 9, "PId": 2}, where="PId = 1")
    assert err.value.number == 8102
    assert [r.key for r in state_rows(duo, "kind = 'lease' AND run = 'ra'")] == [], "the refused statement took a lease"
    assert (duo.delta_rows("P", ["Id", "V"], "Id"), duo.delta_rows("T", ["Id", "PId", "V"], "Id")) == before


@pytest.mark.parametrize("statement", ["sets-a-second-foreign-key", "deletes-a-parent-row"])
def test_7_a_write_to_a_refused_table_is_refused_before_leasing_an_earlier_named_parent_or_child(duo, statement):
    """K references P (PId) and Aq (QId), and Ac references K. A's transaction writes K only, and its restore is refused,
    so A never needed Aq or Ac; B then holds both, and both sort before K by name."""
    duo.table("P", KEY, primary_key=("Id",))
    duo.table("Aq", KEY, primary_key=("Id",))
    duo.table("K", [C("Id", "int", nullable=False), C("PId", "int"), C("QId", "int"), C("V", "int")], primary_key=("Id",),
              fks=(FK("FK_K_P", ("PId",), "P", ("Id",)), FK("FK_K_Aq", ("QId",), "Aq", ("Id",))))
    duo.table("Ac", child_columns("KId"), primary_key=("Id",), fks=(FK("FK_Ac_K", ("KId",), "K", ("Id",)),))
    setup = duo.session(job="setup", run="setup")
    setup.insert_values(duo.target("P"), [{"Id": 1, "V": 10}])
    setup.insert_values(duo.target("Aq"), [{"Id": 1, "V": 10}, {"Id": 2, "V": 20}])
    setup.insert_values(duo.target("K"), [{"Id": 1, "PId": 1, "QId": 1, "V": 5}, {"Id": 2, "PId": 1, "QId": 1, "V": 6}])
    setup.insert_values(duo.target("Ac"), [{"Id": 1, "KId": 1, "V": 0}])
    setup.close()
    a = duo.session(job="a", run="ra", config=config(duo))
    a.begin_transaction()
    a.update(duo.target("K"), set={"V": 0})
    files_gone = pytest.MonkeyPatch()
    try:
        refuse(duo, files_gone, "vacuumed")
        with pytest.raises((lib.RestoreRefused, lib.VersionVacuumed)):
            a.rollback_transaction()
    finally:
        files_gone.undo()
    b = duo.session(job="b", run="rb", config=config(duo))
    b.update(duo.target("Aq"), set={"V": 7}, where="Id = 1")
    b.update(duo.target("Ac"), set={"V": 7}, where="Id = 1")
    columns = {"P": ["Id", "V"], "Aq": ["Id", "V"], "K": ["Id", "PId", "QId", "V"], "Ac": ["Id", "KId", "V"]}
    before = {n: duo.delta_rows(n, c, "Id") for n, c in columns.items()}
    with pytest.raises(Exception) as err:
        if statement == "sets-a-second-foreign-key":
            a.update(duo.target("K"), set={"QId": 2}, where="Id = 1")
        else:
            a.delete(duo.target("K"), where="Id = 2")
    assert isinstance(err.value, lib.WriteAfterRefusedRestore), repr(err.value)
    assert err.value.table == duo.target("K")
    assert {n: duo.delta_rows(n, c, "Id") for n, c in columns.items()} == before
