"""Write leases, heartbeats and recovery on start (spec section 7; ADR 0021 and its amendments). A crash is simulated by
abandoning a session: its heartbeat stops and nothing else is cleaned up, as when a driver is killed.

The clock these tests give the library stands still (`StoppedClock`): time passes on it only when a test moves it, or while
a run waits. A lease's age is then what the test made it, never how slow the machine was. On the wall clock, a machine
stalled by load for longer than the expiry made a live lease look expired, and a second writer took it (#197)."""
import contextlib
import threading
import time

import pytest
from delta import DeltaTable

import migrt_spark as lib
from migrt_spark import recovery as recovery_module
from migrt_spark import session as session_module
from migrt_spark.state import StateTable
from support_harness import C, FK, ShiftedClock

pytestmark = pytest.mark.slow

EXPIRY, HEARTBEAT, POLL = 30.0, 1.0, 0.5


class StoppedClock(ShiftedClock):
    """A clock that stands still: it moves only by `skip`, which the tests and a waiting run call."""

    def __init__(self):
        super().__init__()
        self.stopped_at = time.time()

    def __call__(self) -> float:
        return self.stopped_at + self.offset


class WaitsPassOnTheClock:
    """The `time` module as the library's waits see it here: a run that waits for a lease sleeps for real, and the wait
    passes on the stopped clock too, so a bounded wait still ends, and a run that did not wait left the clock where it was."""

    def __init__(self, clock: StoppedClock):
        self.clock = clock

    def __getattr__(self, name):
        return getattr(time, name)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)
        self.clock.skip(seconds)


@contextlib.contextmanager
def no_wait(duo):
    """What runs inside did not wait: no time passed on the stopped clock, as a wait for a lease would pass it."""
    started = duo.clock()
    yield
    assert duo.clock() == started, "a run waited"


@pytest.fixture(autouse=True)
def stopped_clock(duo, monkeypatch):
    duo.clock = StoppedClock()
    for module in (session_module, recovery_module):          # the two places a run waits: a lease, and recovery on start
        monkeypatch.setattr(module, "time", WaitsPassOnTheClock(duo.clock))
    return duo.clock


def config(duo, **more):
    base = dict(lease_expiry_seconds=EXPIRY, heartbeat_seconds=HEARTBEAT, poll_seconds=POLL,
                scratch_schema=duo.schema, database=duo.database, clock=duo.clock)
    return lib.Config(**{**base, **more})


def tables(duo):
    duo.table("T1", [C("Id", "int", nullable=False), C("V", "int")], primary_key=("Id",))
    duo.table("T2", [C("Id", "int", nullable=False), C("V", "int")], primary_key=("Id",))
    setup = duo.session(job="setup", run="setup")
    setup.insert_values(duo.target("T1"), [{"Id": 1, "V": 10}, {"Id": 2, "V": 20}])
    setup.insert_values(duo.target("T2"), [{"Id": 1, "V": 10}])
    setup.close()


def state_rows(duo, where):
    """Rows of the state table, read as the library reads them: a live session's heartbeat commits to the table meanwhile,
    so a plain read can meet a dropped block too."""
    return StateTable(duo.spark, duo.state_table, duo.clock).rows(where)


def leases(duo):
    return {r.key: (r.job, r.run) for r in state_rows(duo, "kind = 'lease'")}


def lease_beat(duo, run):
    """The heartbeat of `run`'s lease, in seconds on the test's clock."""
    return state_rows(duo, f"kind = 'lease' AND run = '{run}'")[0].hb


def crashed_mid_transaction(duo, job="nightly", run="r1"):
    """A run that wrote T1 inside a transaction and died: the lease, the start version and a scratch table remain."""
    ss = duo.session(job=job, run=run, config=config(duo))
    tx = ss.transaction()
    tx.__enter__()
    ss.update(duo.target("T1"), set={"V": 0})
    ss.create_temp_table(lib.TableSpec(target="#t", database=duo.database, schema="dbo", name="#t",
                                       columns=(lib.Column("Id", "INT"),)))
    ss.abandon()
    return ss


def test_a_lease_is_taken_on_each_table_before_its_first_write_and_released_at_the_end(duo):
    tables(duo)
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    assert leases(duo) == {}
    ss.table(duo.target("T1")).count()                       # reading takes no lease
    assert leases(duo) == {}
    ss.update(duo.target("T1"), set={"V": 1})
    assert leases(duo) == {duo.target("T1"): ("nightly", "r1")}
    ss.close()
    assert leases(duo) == {}


def test_a_lease_covers_the_tables_a_trigger_writes_too(duo):
    tables(duo)
    duo.with_triggers("T1", lib.Trigger("trT1", "after", frozenset({"update"}),
                                        lambda ss, i, d: ss.insert_values(duo.target("T2"), [{"Id": 99, "V": 0}])))
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    ss.update(duo.target("T1"), set={"V": 1}, where="Id = 1")
    assert set(leases(duo)) == {duo.target("T1"), duo.target("T2")}


def test_a_heartbeat_on_a_background_thread_keeps_the_lease_live_while_the_job_is_busy(duo):
    tables(duo)
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    ss.update(duo.target("T1"), set={"V": 1})
    first = lease_beat(duo, "r1")
    duo.clock.skip(EXPIRY + 1)                                # the job does nothing for longer than the expiry
    wait_until(lambda: lease_beat(duo, "r1") > duo.clock() - EXPIRY)      # only the heartbeat's thread can renew it
    assert lease_beat(duo, "r1") > first
    other = duo.session(job="other", run="r2", config=config(duo))
    with pytest.raises(lib.LeaseHeld):
        other.update(duo.target("T1"), set={"V": 2})


def test_a_second_writer_of_another_job_fails_at_once_naming_the_table_the_holder_and_the_expiry(duo):
    tables(duo)
    holder = duo.session(job="nightly", run="r1", config=config(duo))
    holder.update(duo.target("T1"), set={"V": 1})
    other = duo.session(job="other", run="r2", config=config(duo))
    with no_wait(duo), pytest.raises(lib.LeaseHeld) as held:
        other.update(duo.target("T1"), set={"V": 2})
    assert (held.value.table, held.value.holder_job, held.value.holder_run) == (duo.target("T1"), "nightly", "r1")
    text = str(held.value)
    assert duo.target("T1") in text and "nightly" in text and "r1" in text and "expires" in text
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 1), (2, 1)]


def test_a_lease_is_free_again_once_its_holder_has_ended(duo):
    tables(duo)
    holder = duo.session(job="nightly", run="r1", config=config(duo))
    holder.update(duo.target("T1"), set={"V": 1})
    holder.close()
    other = duo.session(job="other", run="r2", config=config(duo))
    other.update(duo.target("T1"), set={"V": 2})
    assert leases(duo) == {duo.target("T1"): ("other", "r2")}


def test_two_writers_racing_for_one_table_leave_exactly_one_winner(duo):
    tables(duo)
    first = duo.session(job="a", run="ra", config=config(duo))
    second = duo.session(job="b", run="rb", config=config(duo))
    barrier = threading.Barrier(2)
    outcome: dict[str, str] = {}

    def attempt(name, ss):
        barrier.wait()
        try:
            ss.update(duo.target("T1"), set={"V": 5})
            outcome[name] = "won"
        except lib.LeaseHeld:
            outcome[name] = "held"

    threads = [threading.Thread(target=attempt, args=(n, s)) for n, s in (("a", first), ("b", second))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(outcome.values()) == ["held", "won"]
    assert len(leases(duo)) == 1


def test_an_expired_lease_is_taken_over_after_recovering_the_crashed_runs_transaction_and_scratch_tables(duo):
    tables(duo)
    crashed_mid_transaction(duo)
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 0), (2, 0)]
    other = duo.session(job="other", run="r2", config=config(duo))
    with pytest.raises(lib.LeaseHeld):
        other.update(duo.target("T1"), set={"V": 7})
    duo.clock.skip(EXPIRY + 1)
    other.update(duo.target("T1"), set={"V": 7}, where="Id = 1")
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 7), (2, 20)]        # the crashed transaction was undone first
    assert state_rows(duo, "kind IN ('tx', 'scratch')") == []
    assert leases(duo) == {duo.target("T1"): ("other", "r2")}
    assert not [t for t in duo.spark.catalog.listTables(duo.schema) if "r1" in t.name]


def test_a_recovery_that_a_restore_refuses_stops_only_writers_of_that_table_and_warns_the_run_that_starts(duo):
    tables(duo)
    crashed_mid_transaction(duo, job="nightly", run="r1")
    duo.spark.sql(f"INSERT INTO {duo.target('T1')} VALUES (9, 90)")          # another writer's commit since the start version
    duo.clock.skip(EXPIRY + 1)
    with pytest.warns(UserWarning, match="manual reconciliation"):
        other = duo.session(job="other", run="r2", config=config(duo))      # it starts all the same
    assert other.startup.refused
    other.update(duo.target("T2"), set={"V": 5})                              # a table the crashed run never touched
    with pytest.raises(lib.RestoreRefused, match=duo.target("T1")):
        other.update(duo.target("T1"), set={"V": 7})                          # the table needing a person
    assert {r.status for r in state_rows(duo, "kind = 'tx'")} == {"needs manual reconciliation"}


def test_a_start_up_recovery_leaves_alone_everything_under_a_live_lease_and_recovers_what_has_expired(duo):
    tables(duo)
    crashed_mid_transaction(duo)
    other = duo.session(job="other", run="r2", config=config(duo))           # its start-up recovery runs here
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 0), (2, 0)]        # the lease is live: nothing was touched
    assert len(state_rows(duo, "kind = 'tx'")) == 1
    duo.clock.skip(EXPIRY + 1)
    again = duo.session(job="third", run="r3", config=config(duo))           # now it has expired
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 10), (2, 20)]
    assert state_rows(duo, "kind IN ('tx', 'scratch', 'lease')") == []
    assert other is not again


def test_a_run_of_the_same_job_restarted_within_the_expiry_waits_and_then_proceeds(duo):
    tables(duo)
    crashed_mid_transaction(duo, job="nightly", run="r1")
    result: dict[str, object] = {}

    def restart():
        started = time.monotonic()
        result["ss"] = duo.session(job="nightly", run="r2", config=config(duo))      # waits for r1's lease to expire
        result["waited"] = time.monotonic() - started

    thread = threading.Thread(target=restart)
    thread.start()
    thread.join(timeout=4 * POLL + 4)
    assert thread.is_alive() and "ss" not in result                  # it is waiting: r1's lease is still live
    duo.clock.skip(EXPIRY + 1)                                        # now it has expired
    thread.join(timeout=60)
    assert "ss" in result and result["waited"] >= 2  # type: ignore[operator]
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 10), (2, 20)]       # recovered before any other work
    restarted = result["ss"]
    restarted.update(duo.target("T1"), set={"V": 7}, where="Id = 1")           # type: ignore[attr-defined]
    assert leases(duo) == {duo.target("T1"): ("nightly", "r2")}


def test_a_restart_that_may_not_wait_fails_at_once_stating_when_the_lease_expires(duo):
    tables(duo)
    crashed_mid_transaction(duo, job="nightly", run="r1")
    with no_wait(duo), pytest.raises(lib.LeaseHeld) as held:
        duo.session(job="nightly", run="r2", config=config(duo, restart_wait_timeout_seconds=0))
    assert type(held.value) is lib.LeaseHeld                                  # not LeaseWaitTimeout, which is a LeaseHeld too
    assert "expires" in str(held.value) and held.value.expires_at > duo.clock()


def test_a_same_job_restart_gives_up_after_its_bounded_timeout_if_the_lease_stays_live(duo):
    tables(duo)
    live = duo.session(job="nightly", run="r1", config=config(duo))
    live.update(duo.target("T1"), set={"V": 1})
    started = duo.clock()
    with pytest.raises(lib.LeaseWaitTimeout):
        duo.session(job="nightly", run="r2", config=config(duo, restart_wait_timeout_seconds=2.0))
    assert 2.0 <= duo.clock() - started < 2.0 + 2 * POLL                      # its own waits, and no more


def test_the_recovery_command_by_default_leaves_a_live_lease_alone(duo):
    tables(duo)
    live = duo.session(job="nightly", run="r1", config=config(duo))
    live.update(duo.target("T1"), set={"V": 1})
    report = lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo))
    assert report.skipped_live == [duo.target("T1")] and report.recovered == []
    assert leases(duo) == {duo.target("T1"): ("nightly", "r1")}


@pytest.mark.parametrize("confirmation", [None, "r-wrong"], ids=["none", "another-run"])
def test_forcing_recovery_is_refused_until_the_holder_possibly_mid_write_is_confirmed_by_name(duo, confirmation):
    tables(duo)
    crashed_mid_transaction(duo, job="nightly", run="r1")             # its lease is still live
    with pytest.raises(lib.RecoveryRefused) as refused:
        lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo),
                    force_holder_run="r1", confirm_mid_write_of=confirmation)
    text = str(refused.value)
    assert "may be in the middle of a write" in text and "confirm_mid_write_of='r1'" in text
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 0), (2, 0)]        # nothing was restored or released
    assert leases(duo) == {duo.target("T1"): ("nightly", "r1")}
    assert lib.forced_recoveries(duo.spark.newSession(), duo.state_table) == []


def test_forcing_recovery_of_a_live_lease_needs_the_holders_run_and_is_recorded(duo):
    tables(duo)
    live = duo.session(job="nightly", run="r1", config=config(duo))
    with live.transaction():
        live.update(duo.target("T1"), set={"V": 0})
        with pytest.raises(lib.RecoveryRefused, match="r-wrong"):
            lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo),
                        force_holder_run="r-wrong")
        with pytest.warns(UserWarning, match="may be in the middle of a write"):
            report = lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo),
                                 force_holder_run="r1", confirm_mid_write_of="r1")
        assert report.forced == [("nightly", "r1")]
        recorded = lib.forced_recoveries(duo.spark.newSession(), duo.state_table)
        assert [(f.holder_job, f.holder_run, f.by_job, f.by_run) for f in recorded] == [("nightly", "r1", "ops", "cmd")]
        assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 10), (2, 20)]
        assert leases(duo) == {}
        wait_until(lambda: live._lost)                                            # its heartbeat has seen the lease go
        with pytest.raises(lib.LeaseLost, match=duo.target("T1")):                # the holder finds out at its next write
            live.update(duo.target("T1"), set={"V": 5})


DROPPED = 15530                                  # the cached block's RDD in the error these tests raise


def drop_blocks(monkeypatch, duo, operation, thread, times=None, after=False):
    """Make the state table's reads or writes on one thread fail as when Spark drops a cached block that a task is reading:
    the error is Spark's own, from releasing a block that is gone. It fails the first `times` calls, or every call, before
    the call does anything or `after` it has done it, and returns the list it adds to each time it fails. "counter" is a
    counter's draw, which is one UPDATE or MERGE statement run with `spark.sql`."""
    jvm = duo.spark._jvm
    owner, method = {"write": (DeltaTable, "update"), "read": (type(duo.spark.range(1)), "collect"),
                     "counter": (type(duo.spark), "sql")}[operation]
    original, failed = getattr(owner, method), []

    def faulty(*args, **kwargs):
        if threading.current_thread().name != thread or (times is not None and len(failed) >= times) or (
                operation == "counter" and not str(args[1]).lstrip().upper().startswith(("UPDATE", "MERGE"))):
            return original(*args, **kwargs)
        if after:
            original(*args, **kwargs)
        failed.append(operation)
        jvm.org.apache.spark.SparkEnv.get().blockManager().releaseLock(
            jvm.org.apache.spark.storage.RDDBlockId(DROPPED, 0), jvm.scala.Option.apply(None))

    monkeypatch.setattr(owner, method, faulty)
    return failed


def wait_until(condition, seconds=60.0):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "the condition never held"
        time.sleep(0.2)


@pytest.mark.parametrize("operation", ["write", "read"])
def test_a_heartbeat_that_meets_a_dropped_block_goes_on_and_the_run_ends_clean(duo, monkeypatch, operation):
    tables(duo)
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    ss.update(duo.target("T1"), set={"V": 1})
    failed = drop_blocks(monkeypatch, duo, operation, thread="migrt-heartbeat-r1", times=1)
    wait_until(lambda: failed)
    after = lease_beat(duo, "r1")
    duo.clock.skip(HEARTBEAT)
    wait_until(lambda: lease_beat(duo, "r1") > after)              # it still beats
    ss.update(duo.target("T1"), set={"V": 2})                       # and the run may still write
    ss.close()                                                     # and end, with no LeaseLost
    assert leases(duo) == {}


def test_a_write_whose_lease_read_meets_a_dropped_block_goes_through(duo, monkeypatch):
    tables(duo)
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    failed = drop_blocks(monkeypatch, duo, "read", thread=threading.current_thread().name, times=1)
    ss.update(duo.target("T1"), set={"V": 3})                       # its first read is of the table's lease
    assert failed
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 3), (2, 3)]
    assert leases(duo) == {duo.target("T1"): ("nightly", "r1")}


def test_a_counter_write_that_commits_and_then_meets_a_dropped_block_reserves_no_value_twice(duo, monkeypatch):
    duo.table("Seq", [C("Id", "int", nullable=False, identity=(1, 1)), C("V", "int")])
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    ss.insert_values(duo.target("Seq"), [{"V": 10}])                  # the counter now exists
    failed = drop_blocks(monkeypatch, duo, "counter", thread=threading.current_thread().name, times=1, after=True)
    ss.insert_values(duo.target("Seq"), [{"V": 20}])
    assert failed
    assert duo.delta_rows("Seq", ["Id", "V"], "Id") == [(1, 10), (2, 20)]
    assert ss.ident_current(duo.target("Seq")) == 2


def test_a_heartbeat_that_keeps_meeting_a_dropped_block_still_ends_the_run_in_lease_lost(duo, monkeypatch):
    tables(duo)
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    ss.update(duo.target("T1"), set={"V": 1})
    drop_blocks(monkeypatch, duo, "write", thread="migrt-heartbeat-r1")

    def refused():
        try:
            ss.update(duo.target("T1"), set={"V": 2})
        except lib.LeaseLost:
            return True
        return False

    wait_until(refused)                                              # it is not retried for ever
    with pytest.raises(lib.LeaseLost, match=f"Block rdd_{DROPPED}_0 does not exist"):
        ss.close()


# ---------------------------------------------------------------------- a refused restore stays on record

FLAGGED = "needs manual reconciliation"
REFUSALS = (lib.RestoreRefused, lib.VersionVacuumed)


def version_of(duo, name):
    return duo.spark.sql(f"DESCRIBE HISTORY {duo.target(name)}").agg({"version": "max"}).collect()[0][0]


def refuse(duo, monkeypatch, how, name="T1"):
    """Make a later rollback of `name` refused: a commit by another writer, or files VACUUM removed (as the up-front check
    sees them). Returns the refusal's type."""
    if how == "foreign":
        duo.spark.sql(f"INSERT INTO {duo.target(name)} VALUES (9, 90)")
        return lib.RestoreRefused
    from migrt_spark import deltaops
    monkeypatch.setattr(deltaops, "missing_files", lambda *a: ["part-00000-gone.snappy.parquet"])
    return lib.VersionVacuumed


def refused_close(duo, monkeypatch, how="foreign", job="nightly", run="r1", also_in_tx=False):
    """A run that writes T2 outside its transaction and T1 (and T2 if `also_in_tx`) inside it, and whose close() is
    refused the rollback. Returns the start versions and the refusal's type."""
    ss = duo.session(job=job, run=run, config=config(duo))
    if not also_in_tx:
        ss.update(duo.target("T2"), set={"V": 2})
    start = {"T1": version_of(duo, "T1"), "T2": version_of(duo, "T2")}
    tx = ss.transaction()
    tx.__enter__()
    ss.update(duo.target("T1"), set={"V": 0})
    if also_in_tx:
        ss.update(duo.target("T2"), set={"V": 0})
    kind = refuse(duo, monkeypatch, how)
    with pytest.raises(kind):
        ss.close()
    return start, kind


def flagged_rows(duo, run="r1"):
    return state_rows(duo, f"kind = 'tx' AND run = '{run}'")


def quietly(fn):
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return fn()


def first_clearing_call(duo, run="r1", by_run="look"):
    """The first step of a clearance: told only the run, the command retries and, if still refused, shows the tables."""
    return quietly(lambda: lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run=by_run,
                                       config=config(duo), clear_flagged_run=run))


def confirmed_clearance(duo, token, run="r1", by="Dana from data ops", by_run="cmd"):
    return lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run=by_run, config=config(duo),
                       clear_flagged_run=run, clearance_token=token, tables_reconciled_by=by)


def clear_in_two_steps(duo, run="r1", by="Dana from data ops", by_run="cmd"):
    preview = first_clearing_call(duo, run).awaiting_confirmation
    assert preview is not None and preview.run == run
    return confirmed_clearance(duo, preview.token, run=run, by=by, by_run=by_run)


@pytest.mark.parametrize("how", ["foreign", "vacuumed"])
@pytest.mark.parametrize("where", ["in-close", "earlier"])
def test_1_after_a_refused_rollback_close_keeps_the_flagged_rows_drops_scratch_and_frees_the_other_leases(
        duo, monkeypatch, how, where):
    tables(duo)
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    ss.create_temp_table(lib.TableSpec(target="#t", database=duo.database, schema="dbo", name="#t",
                                       columns=(lib.Column("Id", "INT"),)))
    ss.update(duo.target("T2"), set={"V": 2})                                 # outside the transaction
    start = version_of(duo, "T1")
    tx = ss.transaction()
    tx.__enter__()
    ss.update(duo.target("T1"), set={"V": 0})
    kind = refuse(duo, monkeypatch, how)
    if where == "in-close":
        with pytest.raises(kind, match=duo.target("T1")):
            ss.close()                                                        # its own rollback is refused: it says so
    else:
        with pytest.raises(kind):
            tx.rollback()
        try:
            ss.close()
        except REFUSALS:
            pass                                                              # the contract leaves this open
    rows = flagged_rows(duo)
    assert [(r.key.split("|", 1)[1], r.value, r.status) for r in rows] == [(duo.target("T1"), start, FLAGGED)]
    assert duo.target("T2") not in leases(duo)
    assert not [t for t in duo.spark.catalog.listTables(duo.schema) if "r1" in t.name]


@pytest.mark.parametrize("how", ["foreign", "vacuumed"])
def test_2_a_flagged_table_stops_other_jobs_at_once_with_the_refusal_and_nothing_else(duo, monkeypatch, how):
    tables(duo)
    _, kind = refused_close(duo, monkeypatch, how)                            # no clock advance from here on
    with pytest.warns(UserWarning, match="manual reconciliation"):
        other = duo.session(job="other", run="r2", config=config(duo))
    assert other.startup.refused
    other.update(duo.target("T2"), set={"V": 5}, where="Id = 1")              # a table that is not flagged
    with no_wait(duo), pytest.raises(kind, match=duo.target("T1")):
        other.update(duo.target("T1"), set={"V": 7})
    assert duo.delta_rows("T2", ["Id", "V"], "Id") == [(1, 5)]


def test_2_a_restart_of_the_same_job_after_a_refused_close_does_not_wait(duo, monkeypatch):
    tables(duo)
    refused_close(duo, monkeypatch, "foreign")
    with no_wait(duo):
        again = quietly(lambda: duo.session(job="nightly", run="r3",
                                            config=config(duo, restart_wait_timeout_seconds=EXPIRY / 2)))
    again.update(duo.target("T2"), set={"V": 6})
    assert duo.delta_rows("T2", ["Id", "V"], "Id") == [(1, 6)]


def test_2_a_crashed_run_whose_recovery_is_refused_frees_its_tables_that_are_not_flagged(duo):
    tables(duo)
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    ss.update(duo.target("T2"), set={"V": 2})                                 # leased, outside the transaction
    tx = ss.transaction()
    tx.__enter__()
    ss.update(duo.target("T1"), set={"V": 0})
    ss.abandon()
    duo.spark.sql(f"INSERT INTO {duo.target('T1')} VALUES (9, 90)")
    duo.clock.skip(EXPIRY + 1)
    other = quietly(lambda: duo.session(job="other", run="r2", config=config(duo)))
    other.update(duo.target("T2"), set={"V": 5})
    assert duo.delta_rows("T2", ["Id", "V"], "Id") == [(1, 5)]
    with pytest.raises(lib.RestoreRefused, match=duo.target("T1")):
        other.update(duo.target("T1"), set={"V": 7})


@pytest.mark.parametrize("at", ["start-up", "take-over", "recover"])
def test_3_a_retry_that_succeeds_clears_the_flag_by_itself(duo, monkeypatch, at):
    tables(duo)
    refused_close(duo, monkeypatch, "vacuumed", also_in_tx=True)
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 0), (2, 0)]
    if at == "start-up":
        monkeypatch.undo()                                                    # the files are back: it can be restored
        duo.session(job="other", run="r2", config=config(duo))
    elif at == "take-over":
        other = quietly(lambda: duo.session(job="other", run="r2", config=config(duo)))   # still refused here
        assert flagged_rows(duo)
        monkeypatch.undo()
        other.update(duo.target("T1"), set={"V": 7}, where="Id = 2")
    else:
        monkeypatch.undo()
        report = lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo))
        assert duo.target("T1") in report.restored and report.cleared == []
    expected_t1 = [(1, 10), (2, 7)] if at == "take-over" else [(1, 10), (2, 20)]
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == expected_t1
    assert duo.delta_rows("T2", ["Id", "V"], "Id") == [(1, 10)]
    assert flagged_rows(duo) == []
    assert lib.cleared_transactions(duo.spark.newSession(), duo.state_table) == []


def test_3_a_close_whose_restore_fails_otherwise_keeps_the_start_versions_for_the_next_start_up(duo, monkeypatch):
    from migrt_spark import deltaops
    tables(duo)
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    start = version_of(duo, "T1")
    tx = ss.transaction()
    tx.__enter__()
    ss.update(duo.target("T1"), set={"V": 0})

    def storage_down(*a, **k):
        raise OSError("the storage account did not answer")

    monkeypatch.setattr(deltaops, "restore", storage_down)                   # a storage fault, not a refusal
    with pytest.raises(OSError):
        ss.close()
    monkeypatch.undo()
    assert [(r.key.split("|", 1)[1], r.value) for r in flagged_rows(duo)] == [(duo.target("T1"), start)]
    duo.clock.skip(EXPIRY + 1)
    quietly(lambda: duo.session(job="other", run="r2", config=config(duo)))
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 10), (2, 20)]
    assert flagged_rows(duo) == []


def test_4_clearing_first_retries_and_a_retry_that_succeeds_needs_nothing_more(duo, monkeypatch):
    tables(duo)
    refused_close(duo, monkeypatch, "vacuumed")
    monkeypatch.undo()
    report = lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo),
                         clear_flagged_run="r1")
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 10), (2, 20)]
    assert flagged_rows(duo) == [] and report.cleared == []
    assert lib.cleared_transactions(duo.spark.newSession(), duo.state_table) == []


@pytest.mark.parametrize("by", [None, "", "   "], ids=["none", "empty", "blank"])
def test_4_clearing_a_run_still_refused_without_a_name_shows_why_for_each_table(duo, monkeypatch, by):
    tables(duo)
    start, _ = refused_close(duo, monkeypatch, "foreign", also_in_tx=True)    # T1 has a foreign commit; T2 is held back
    current = {"T1": version_of(duo, "T1"), "T2": version_of(duo, "T2")}
    before = sorted((r.key, r.value, r.status) for r in flagged_rows(duo))
    report = quietly(lambda: lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd",
                                         config=config(duo), clear_flagged_run="r1", tables_reconciled_by=by))
    assert report.awaiting_confirmation is not None
    lines = [line for line in report.awaiting_confirmation.tables if "start version" in line]
    t1 = [line for line in lines if duo.target("T1") in line and duo.target("T2") not in line]
    t2 = [line for line in lines if duo.target("T2") in line]
    assert len(lines) == 2 and len(t1) == 1 and len(t2) == 1
    for line, name in ((t1[0], "T1"), (t2[0], "T2")):
        assert f"start version {start[name]}" in line and f"current version {current[name]}" in line
        assert "not made by this job run" in line                             # T1's own refusal; T2 held back by it
    assert duo.target("T1") in t2[0]                                          # the refusal that held T2 back
    assert sorted((r.key, r.value, r.status) for r in flagged_rows(duo)) == before
    assert lib.cleared_transactions(duo.spark.newSession(), duo.state_table) == []
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 0), (2, 0), (9, 90)]


def test_5_clearing_with_a_name_removes_the_flag_and_keeps_a_cleared_record_in_every_later_report(duo, monkeypatch):
    tables(duo)
    refused_close(duo, monkeypatch, "foreign")
    report = clear_in_two_steps(duo)
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 0), (2, 0), (9, 90)]          # nothing restored
    assert state_rows(duo, "run = 'r1' AND kind IN ('tx', 'lease', 'scratch')") == []
    recorded = lib.cleared_transactions(duo.spark.newSession(), duo.state_table)
    assert [(c.holder_job, c.holder_run, c.confirmed_by, c.by_job, c.by_run) for c in recorded] == [
        ("nightly", "r1", "Dana from data ops", "ops", "cmd")]
    assert duo.target("T1") in recorded[0].reason and "not made by this job run" in recorded[0].reason
    assert isinstance(recorded[0].at, float)
    assert isinstance(recorded[0], lib.ClearedTransaction)
    assert report.cleared == recorded
    other = duo.session(job="other", run="r2", config=config(duo))           # other jobs can write again
    other.update(duo.target("T1"), set={"V": 7}, where="Id = 9")
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 0), (2, 0), (9, 7)]
    assert other.startup.cleared == recorded
    later = lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd2", config=config(duo))
    assert later.cleared == recorded


@pytest.mark.parametrize("case", ["no-flagged-transaction", "unknown-run", "still-live"])
def test_5_clearing_is_refused_for_a_run_with_nothing_flagged_or_still_live(duo, monkeypatch, case):
    tables(duo)
    if case == "no-flagged-transaction":
        holder = duo.session(job="nightly", run="r1", config=config(duo))
        holder.update(duo.target("T1"), set={"V": 1})
        holder.abandon()
        duo.clock.skip(EXPIRY + 1)                                            # dead, with a lease and nothing flagged
    elif case == "unknown-run":
        refused_close(duo, monkeypatch, "foreign", run="r0")
    else:
        live = duo.session(job="nightly", run="r1", config=config(duo))
        with pytest.raises(lib.RestoreRefused):
            with live.transaction() as tx:
                live.update(duo.target("T1"), set={"V": 0})
                refuse(duo, monkeypatch, "foreign")
                tx.rollback()
    before = sorted((r.kind, r.key, r.run, r.status) for r in state_rows(duo, "kind IN ('tx', 'lease')"))
    with pytest.raises(lib.RecoveryRefused):
        lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo),
                    clear_flagged_run="r1")                                   # the first step; a name alone is refused anyway
    assert sorted((r.kind, r.key, r.run, r.status) for r in state_rows(duo, "kind IN ('tx', 'lease')")) == before
    assert lib.cleared_transactions(duo.spark.newSession(), duo.state_table) == []


@pytest.mark.parametrize("case", ["temp-table-dropped", "table-dropped", "table-recreated"])
def test_6_a_flagged_transaction_whose_tables_changed_by_hand_gives_a_refusal_and_nothing_else(duo, monkeypatch, case):
    tables(duo)
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    ss.create_temp_table(lib.TableSpec(target="#t", database=duo.database, schema="dbo", name="#t",
                                       columns=(lib.Column("Id", "INT"),)))
    tx = ss.transaction()
    tx.__enter__()
    ss.insert_values("#t", [{"Id": 1}])                                       # the temp table is in the transaction
    ss.update(duo.target("T1"), set={"V": 0})
    refuse(duo, monkeypatch, "foreign")
    with pytest.raises(lib.RestoreRefused):
        ss.close()                                                            # and close() drops it
    if case != "temp-table-dropped":
        duo.spark.sql(f"DROP TABLE {duo.target('T1')}")
    if case == "table-recreated":
        duo.spark.sql(f"CREATE TABLE {duo.target('T1')} (Id INT NOT NULL, V INT) USING DELTA")
    duo.clock.skip(EXPIRY + 1)                                                # whatever counts as live, r1 is not now
    report = lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo))
    assert report.refused and duo.target("T1") in report.needs_manual
    with pytest.warns(UserWarning, match="manual reconciliation"):
        other = duo.session(job="other", run="r2", config=config(duo))
    with pytest.raises(lib.RestoreRefused, match=duo.target("T1")):
        other.update(duo.target("T1"), set={"V": 7})


def test_6_recovery_without_clearing_lists_a_refused_run_and_recovers_the_others(duo):
    tables(duo)
    crashed_mid_transaction(duo, job="a", run="r1")                          # T1, refused below
    duo.spark.sql(f"INSERT INTO {duo.target('T1')} VALUES (9, 90)")
    other = duo.session(job="b", run="r3", config=config(duo))
    tx = other.transaction()
    tx.__enter__()
    other.update(duo.target("T2"), set={"V": 0})
    other.abandon()
    duo.clock.skip(EXPIRY + 1)
    report = lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo))
    assert report.refused and any(duo.target("T1") in why for why in report.refused)
    assert duo.target("T1") in report.needs_manual
    assert "r3" in report.recovered and "r1" not in report.recovered
    assert duo.delta_rows("T2", ["Id", "V"], "Id") == [(1, 10)]
    assert state_rows(duo, "run = 'r3' AND kind IN ('tx', 'lease', 'scratch')") == []


def crashed_in_tx(duo, job, run, name):
    """A run that updated `name` inside a transaction and died, without a scratch table."""
    ss = duo.session(job=job, run=run, config=config(duo))
    tx = ss.transaction()
    tx.__enter__()
    ss.update(duo.target(name), set={"V": 0})
    ss.abandon()


def entries(duo, run):
    return sorted((r.kind, r.key, r.value, r.status) for r in state_rows(duo, f"run = '{run}' AND kind IN ('tx', 'lease')"))


@pytest.mark.parametrize("refused,blocked", [("r1", "r2"), ("r2", "r1")], ids=["refused-sorts-first", "blocked-sorts-first"])
@pytest.mark.parametrize("via", ["recover", "start-up", "take-over"])
def test_7_a_refused_restore_holds_back_every_run_sharing_a_table_and_recovery_goes_on_for_the_rest(
        duo, via, refused, blocked):
    tables(duo)
    duo.table("T3", [C("Id", "int", nullable=False), C("V", "int")], primary_key=("Id",))
    setup = duo.session(job="setup", run="setup3")
    setup.insert_values(duo.target("T3"), [{"Id": 1, "V": 30}])
    setup.close()
    crashed_in_tx(duo, "a", refused, "T1")
    duo.spark.sql(f"INSERT INTO {duo.target('T1')} VALUES (9, 90)")          # the refused run's restore is refused
    crashed_in_tx(duo, "b", blocked, "T2")
    StateTable(duo.spark, duo.state_table, duo.clock).put(                    # the blocked run also has T1 in a transaction
        "tx", f"{blocked}-0|{duo.target('T1')}", job="b", run=blocked, value=version_of(duo, "T1"),
        heartbeat=duo.clock(), status="open")
    crashed_in_tx(duo, "c", "r3", "T3")                                       # shares no table: recovered
    held_back = entries(duo, blocked)
    line = f"{blocked}: blocked by {refused}"
    if via == "recover":
        duo.clock.skip(EXPIRY + 1)
        report = lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo))
        assert report.blocked == [line]
        assert report.refused and "r3" in report.recovered and blocked not in report.recovered
    elif via == "start-up":
        duo.clock.skip(EXPIRY + 1)
        other = quietly(lambda: duo.session(job="other", run="r9", config=config(duo)))
        assert other.startup.blocked == [line]
        assert other.startup.refused and "r3" in other.startup.recovered
    else:
        other = duo.session(job="other", run="r9", config=config(duo))      # everything is live: nothing recovered yet
        duo.clock.skip(EXPIRY + 1)
        with pytest.raises(lib.RestoreRefused, match=duo.target("T1")):
            other.update(duo.target("T2"), set={"V": 7})                      # a held-back run's table
        other.update(duo.target("T3"), set={"V": 33}, where="Id = 2")         # takes over r3's lease, recovering it
    assert duo.delta_rows("T2", ["Id", "V"], "Id") == [(1, 0)]                # the held-back run was not touched
    assert entries(duo, blocked) == held_back
    assert {r.status for r in state_rows(duo, f"kind = 'tx' AND run = '{refused}'")} == {FLAGGED}
    assert duo.delta_rows("T3", ["Id", "V"], "Id") == [(1, 30)]
    assert state_rows(duo, "run = 'r3' AND kind IN ('tx', 'scratch')") == []


def test_7_a_live_run_with_a_refused_rollback_on_record_holds_back_a_dead_run_sharing_its_table(duo):
    tables(duo)
    live = duo.session(job="a", run="r1", config=config(duo))
    with pytest.raises(lib.RestoreRefused):
        with live.transaction() as tx:
            live.update(duo.target("T1"), set={"V": 0})
            duo.spark.sql(f"INSERT INTO {duo.target('T1')} VALUES (9, 90)")
            tx.rollback()                                                     # refused; the run carries on, live
    crashed_in_tx(duo, "b", "r2", "T2")
    state = StateTable(duo.spark, duo.state_table, duo.clock)
    old = duo.clock() - EXPIRY - 1                                            # r2 is dead; r1's heartbeat keeps it live
    tx_id = None
    for r in state_rows(duo, "run = 'r2' AND kind IN ('tx', 'lease')"):
        state.put(r.kind, r.key, job=r.job, run=r.run, value=r.value, heartbeat=old, status=r.status)
        tx_id = r.key.split("|", 1)[0] if r.kind == "tx" else tx_id
    state.put("tx", f"{tx_id}|{duo.target('T1')}", job="b", run="r2", value=version_of(duo, "T1"),
              heartbeat=old, status="open")                                  # r2 also has T1 in its transaction
    held_back = entries(duo, "r2")
    report = lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo))
    assert report.blocked == ["r2: blocked by r1"]
    assert "r2" not in report.recovered
    assert duo.delta_rows("T2", ["Id", "V"], "Id") == [(1, 0)]                # nothing restored
    assert entries(duo, "r2") == held_back                                    # nothing released
    assert {r.status for r in state_rows(duo, "kind = 'tx' AND run = 'r1'")} == {FLAGGED}


def make_dead(duo, run):
    """Age every lease and transaction row of `run` past the expiry, so it is dead while other runs stay live."""
    state = StateTable(duo.spark, duo.state_table, duo.clock)
    old = duo.clock() - EXPIRY - 1
    for r in state_rows(duo, f"run = '{run}' AND kind IN ('tx', 'lease', 'scratch')"):
        state.put(r.kind, r.key, job=r.job, run=r.run, value=r.value, heartbeat=old, status=r.status, detail=r.detail)
    return state, old


def split_transaction(duo, run, keys):
    """Give each of `run`'s transaction rows the transaction id `keys` names for its table (target -> new id)."""
    state = StateTable(duo.spark, duo.state_table, duo.clock)
    for r in state_rows(duo, f"run = '{run}' AND kind = 'tx'"):
        table = r.key.split("|", 1)[1]
        state.delete(f"kind = 'tx' AND key = '{r.key}'")
        state.put("tx", f"{keys[table]}|{table}", job=r.job, run=r.run, value=r.value, heartbeat=r.hb, status=r.status)


def test_6a_a_cascade_into_a_flagged_child_dropped_by_hand_gives_the_refusal_naming_the_child(duo, monkeypatch):
    duo.table("P", [C("Id", "int", nullable=False), C("V", "int")], primary_key=("Id",))
    duo.table("Ch", [C("Id", "int", nullable=False), C("PId", "int")], primary_key=("Id",),
              fks=(FK("FK_Ch", ("PId",), "P", ("Id",), on_update="CASCADE"),))
    setup = duo.session(job="setup", run="setup")
    setup.insert_values(duo.target("P"), [{"Id": 1, "V": 10}, {"Id": 2, "V": 20}])
    setup.insert_values(duo.target("Ch"), [{"Id": 1, "PId": 1}])
    setup.close()
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    tx = ss.transaction()
    tx.__enter__()
    ss.update(duo.target("Ch"), set={"PId": 2})
    duo.spark.sql(f"INSERT INTO {duo.target('Ch')} VALUES (9, 1)")           # another writer
    with pytest.raises(lib.RestoreRefused):
        ss.close()
    duo.spark.sql(f"DROP TABLE {duo.target('Ch')}")                           # by hand
    other = quietly(lambda: duo.session(job="other", run="r2", config=config(duo)))
    with pytest.raises(lib.RestoreRefused, match=duo.target("Ch")):
        other.update(duo.target("P"), set={"Id": 5}, where="Id = 1")          # cascades into the child


def test_7a_a_transaction_on_a_table_another_run_flagged_is_never_restored_even_if_its_run_is_refused_otherwise(duo):
    tables(duo)
    t1_before = version_of(duo, "T1")
    crashed_in_tx(duo, "b", "r2", "T1")                                       # B: T1 in one transaction ...
    state = StateTable(duo.spark, duo.state_table, duo.clock)
    t2_start = version_of(duo, "T2")
    duo.spark.sql(f"INSERT INTO {duo.target('T2')} VALUES (9, 90)")          # ... and T2 in another, refused
    state.put("tx", f"r2-9|{duo.target('T2')}", job="b", run="r2", value=t2_start, heartbeat=duo.clock(), status="open")
    state.put("tx", f"r1-0|{duo.target('T1')}", job="a", run="r1", value=t1_before,   # A: T1 flagged
              heartbeat=duo.clock(), status=FLAGGED)
    b_t1 = sorted((r.key, r.value) for r in state_rows(duo, f"run = 'r2' AND key LIKE '%|{duo.target('T1')}'"))
    duo.clock.skip(EXPIRY + 1)
    report = quietly(lambda: lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd",
                                         config=config(duo)))
    assert report.blocked == ["r2: blocked by r1"]                            # C: listed although refused itself too
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 0), (2, 0)]        # B's T1 transaction was not restored
    assert sorted((r.key, r.value) for r in state_rows(duo, f"run = 'r2' AND key LIKE '%|{duo.target('T1')}'")) == b_t1


def test_7b_a_flagged_run_is_retried_first_and_a_late_refusal_holds_back_the_run_sharing_its_table(duo, monkeypatch):
    from migrt_spark import deltaops
    tables(duo)
    crashed_in_tx(duo, "s", "r1", "T2")                                       # the sharing run: its id sorts first
    f = duo.session(job="f", run="r2", config=config(duo))
    tx = f.transaction()
    tx.__enter__()
    f.update(duo.target("T1"), set={"V": 0})
    monkeypatch.setattr(deltaops, "missing_files", lambda *a: ["part-00000-gone.snappy.parquet"])
    with pytest.raises(lib.VersionVacuumed):
        f.close()                                                             # flagged
    duo.spark.sql(f"VACUUM {duo.target('T1')} RETAIN 0 HOURS")                # really gone now ...
    monkeypatch.setattr(deltaops, "missing_files", lambda *a: [])            # ... but found only during the restore
    state, old = make_dead(duo, "r1")
    state.put("tx", f"r1-7|{duo.target('T1')}", job="s", run="r1", value=version_of(duo, "T1"), heartbeat=old,
              status="open")                                                  # the sharing run has T1 in a transaction
    held_back = entries(duo, "r1")
    duo.clock.skip(EXPIRY + 1)
    report = lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo))
    assert report.blocked == ["r1: blocked by r2"]
    assert duo.delta_rows("T2", ["Id", "V"], "Id") == [(1, 0)]                # not restored
    assert entries(duo, "r1") == held_back
    assert {r.status for r in state_rows(duo, "kind = 'tx' AND run = 'r2'")} == {FLAGGED}


def test_4a_a_refused_clearance_names_the_tables_it_restored_before_the_refusal(duo):
    tables(duo)
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    tx = ss.transaction()
    tx.__enter__()
    ss.update(duo.target("T2"), set={"V": 0})
    ss.update(duo.target("T1"), set={"V": 0})
    ss.abandon()
    split_transaction(duo, "r1", {duo.target("T2"): "r1-1", duo.target("T1"): "r1-2"})   # T2's sorts first
    state = StateTable(duo.spark, duo.state_table, duo.clock)
    row = state_rows(duo, f"run = 'r1' AND key = 'r1-2|{duo.target('T1')}'")[0]
    state.put("tx", row.key, job=row.job, run=row.run, value=row.value, heartbeat=row.hb, status=FLAGGED)
    duo.spark.sql(f"INSERT INTO {duo.target('T1')} VALUES (9, 90)")          # T1 stays refused
    duo.clock.skip(EXPIRY + 1)
    report = first_clearing_call(duo, by_run="cmd")
    assert report.awaiting_confirmation is not None                           # still refused: it waits for a person
    assert duo.delta_rows("T2", ["Id", "V"], "Id") == [(1, 10)]               # restored by the retry
    assert duo.target("T2") in report.restored


def test_5a_each_transaction_is_checked_against_the_table_it_was_noted_for(duo):
    tables(duo)
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    with pytest.raises(lib.RestoreRefused):
        with ss.transaction() as tx:
            ss.update(duo.target("T1"), set={"V": 0})
            duo.spark.sql(f"INSERT INTO {duo.target('T1')} VALUES (9, 90)")
            tx.rollback()
    first = [(r.key, r.value) for r in state_rows(duo, "kind = 'tx' AND run = 'r1'")]
    duo.spark.sql(f"DROP TABLE {duo.target('T1')}")                           # by hand: a new table of the same name
    duo.spark.sql(f"CREATE TABLE {duo.target('T1')} (Id INT NOT NULL, V INT) USING DELTA")
    duo.spark.sql(f"INSERT INTO {duo.target('T1')} VALUES (1, 11), (3, 33)")
    from migrt_spark import deltaops
    # The run cannot write T1 again after the refusal (#194), so the second transaction is written down by hand, as a
    # crashed run would have left it: a start version and the new table's id, and a commit under the run's own marker.
    second = version_of(duo, "T1")
    ss.spark.sql(f"UPDATE {duo.target('T1')} SET V = 5")
    StateTable(duo.spark, duo.state_table, duo.clock).put(
        "tx", f"r1-9|{duo.target('T1')}", job="nightly", run="r1", value=second, heartbeat=duo.clock(), status="open",
        detail=deltaops.table_id(duo.spark, duo.target("T1")))
    ss.abandon()
    duo.clock.skip(EXPIRY + 1)
    quietly(lambda: lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo)))
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 11), (3, 33)]      # the second transaction was restored
    assert [(r.key, r.value, r.status) for r in state_rows(duo, "kind = 'tx' AND run = 'r1'")] == [
        (key, value, FLAGGED) for key, value in first]                        # the first stays flagged


def test_8_opening_a_session_with_a_run_id_that_has_a_flagged_transaction_is_refused(duo, monkeypatch):
    tables(duo)
    refused_close(duo, monkeypatch, "foreign", run="run-7f3a")
    every = lambda: sorted(tuple(r) for r in state_rows(duo, "true"))  # noqa: E731
    before = every()
    with pytest.raises(ValueError, match="run-7f3a"):
        quietly(lambda: duo.session(job="nightly", run="run-7f3a", config=config(duo)))
    assert every() == before


@pytest.mark.parametrize("case", ["partly-restorable", "one-transaction-partly-restorable"])
def test_A_a_confirmed_clearance_restores_nothing_and_keeps_a_record_per_transaction(duo, monkeypatch, case):
    tables(duo)
    if case == "partly-restorable":
        ss = duo.session(job="nightly", run="r1", config=config(duo))
        tx = ss.transaction()
        tx.__enter__()
        ss.update(duo.target("T2"), set={"V": 0})
        ss.update(duo.target("T1"), set={"V": 0})
        ss.abandon()
        split_transaction(duo, "r1", {duo.target("T2"): "r1-1", duo.target("T1"): "r1-2"})
        state = StateTable(duo.spark, duo.state_table, duo.clock)
        row = state_rows(duo, f"run = 'r1' AND key = 'r1-2|{duo.target('T1')}'")[0]
        state.put("tx", row.key, job=row.job, run=row.run, value=row.value, heartbeat=row.hb, status=FLAGGED)
        duo.spark.sql(f"INSERT INTO {duo.target('T1')} VALUES (9, 90)")      # T1's restore is refused; T2's would succeed
        duo.clock.skip(EXPIRY + 1)
        preview = first_clearing_call(duo).awaiting_confirmation              # its retry restores T2: only T1 is left
        expected = {"T1": [(1, 0), (2, 0), (9, 90)], "T2": [(1, 10)]}
        transactions = 1
    else:
        refused_close(duo, monkeypatch, "foreign", also_in_tx=True)         # one transaction: T1 refused, T2 restorable
        preview = first_clearing_call(duo).awaiting_confirmation
        expected = {"T1": [(1, 0), (2, 0), (9, 90)], "T2": [(1, 0)]}
        transactions = 1
    assert preview is not None
    report = confirmed_clearance(duo, preview.token)
    for name, rows in expected.items():
        assert duo.delta_rows(name, ["Id", "V"], "Id") == rows                # nothing restored
    assert not {duo.target("T1"), duo.target("T2")} & set(report.restored)
    assert state_rows(duo, "run = 'r1' AND kind IN ('tx', 'lease')") == []
    recorded = lib.cleared_transactions(duo.spark.newSession(), duo.state_table)
    assert len(recorded) == transactions and report.cleared == recorded
    assert {(c.holder_run, c.confirmed_by) for c in recorded} == {("r1", "Dana from data ops")}
    if case == "partly-restorable":
        assert any(duo.target("T1") in c.reason and "not made by this job run" in c.reason for c in recorded)


def test_B_a_confirmed_clearance_frees_in_the_same_call_a_run_it_alone_held_back(duo):
    tables(duo)
    crashed_in_tx(duo, "b", "r2", "T2")                                       # held back only by r1, below
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    tx = ss.transaction()
    tx.__enter__()
    ss.update(duo.target("T1"), set={"V": 0})
    duo.spark.sql(f"INSERT INTO {duo.target('T1')} VALUES (9, 90)")
    with pytest.raises(lib.RestoreRefused):
        ss.close()                                                            # r1 flagged on T1
    state, old = make_dead(duo, "r2")
    state.put("tx", f"r2-7|{duo.target('T1')}", job="b", run="r2", value=version_of(duo, "T1"), heartbeat=old,
              status="open")                                                  # r2 shares T1
    report = clear_in_two_steps(duo)
    assert report.blocked == []
    assert "r2" in report.recovered
    assert duo.delta_rows("T2", ["Id", "V"], "Id") == [(1, 10)]               # r2 restored by that same call
    assert state_rows(duo, "run IN ('r1', 'r2') AND kind IN ('tx', 'lease', 'scratch')") == []


# ---------------------------------------------------------------------- clearing takes two steps

def table_t3(duo, name="T3"):
    duo.table(name, [C("Id", "int", nullable=False), C("V", "int")], primary_key=("Id",))
    setup = duo.session(job="setup", run=f"setup-{name}")
    setup.insert_values(duo.target(name), [{"Id": 1, "V": 30}])
    setup.close()


def token_of(report):
    assert report.awaiting_confirmation is not None
    return report.awaiting_confirmation.token


def says_call_again_without_a_token(text):
    """The message tells the person to call again and to leave the token out, whatever the wording."""
    import re
    again = re.search(r"(?i)\bagain\b", text)
    no_token = re.search(r"(?i)\b(without|no|omit\w*|drop\w*|leav\w*\s+out)\W+(\w+\W+){0,3}?\w*token"
                         r"|token\w*\W+(\w+\W+){0,3}?(omitted|left\s+out|removed|dropped)\b", text)
    return bool(again and no_token)


def snapshot(duo, names=("T1", "T2", "T3")):
    """Every state entry and the rows of each table that exists: what a refused call must leave as it was."""
    existing = {t.name.lower() for t in duo.spark.catalog.listTables(duo.schema)}
    data = {n: duo.delta_rows(n, ["Id", "V"], "Id") for n in names if n.lower() in existing}
    rows = sorted((r.kind, r.key, r.run, r.value, r.status) for r in state_rows(duo, "kind IN ('tx', 'lease', 'scratch')"))
    return data, rows, lib.cleared_transactions(duo.spark.newSession(), duo.state_table)


def test_200_1_a_first_clearing_call_still_refused_returns_the_tables_warns_and_recovers_the_rest_as_usual(
        duo, monkeypatch):
    import dataclasses
    tables(duo)
    for name in ("T3", "T4", "T5"):
        table_t3(duo, name)
    start, _ = refused_close(duo, monkeypatch, "foreign", also_in_tx=True)    # T1 refused; T2 held back by it
    current = {"T1": version_of(duo, "T1"), "T2": version_of(duo, "T2")}
    quietly(lambda: crashed_in_tx(duo, "b", "r2", "T3"))                                       # dead, and shares T1 with r1
    StateTable(duo.spark, duo.state_table, duo.clock).put(
        "tx", f"r2-7|{duo.target('T1')}", job="b", run="r2", value=current["T1"], heartbeat=duo.clock(), status="open")
    quietly(lambda: crashed_in_tx(duo, "c", "r3", "T4"))                                       # dead, sharing no table
    quietly(lambda: crashed_in_tx(duo, "d", "r4", "T5"))                                       # live: recovered only by force
    make_dead(duo, "r2")
    make_dead(duo, "r3")
    r1_before, r2_before = entries(duo, "r1"), entries(duo, "r2")
    assert {k for k, *_ in r1_before} == {"tx", "lease"}
    with pytest.warns(Warning) as warned:
        report = lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo),
                             clear_flagged_run="r1", force_holder_run="r4", confirm_mid_write_of="r4")
    preview = report.awaiting_confirmation
    assert isinstance(preview, lib.ClearancePreview)
    with pytest.raises(dataclasses.FrozenInstanceError):
        preview.token = "x"  # type: ignore[misc]
    assert preview.run == "r1" and isinstance(preview.token, str) and preview.token.strip()
    assert len(preview.tables) == 2
    for name in ("T1", "T2"):
        prefix = f"{duo.target(name)}: start version {start[name]}, current version {current[name]}: "
        [line] = [line for line in preview.tables if line.startswith(prefix)]
        assert line[len(prefix):].strip()                                     # why
    text = "\n".join(str(w.message) for w in warned)
    assert all(line in text for line in preview.tables) and "clearance_token" in text
    assert not {duo.target("T1"), duo.target("T2")} & set(report.restored) and report.cleared == []
    assert entries(duo, "r1") == r1_before                                    # flag and leases stay
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 0), (2, 0), (9, 90)]
    assert duo.delta_rows("T2", ["Id", "V"], "Id") == [(1, 0)]
    assert report.blocked == ["r2: blocked by r1"]                            # the sharing run is held back
    assert entries(duo, "r2") == r2_before and duo.delta_rows("T3", ["Id", "V"], "Id") == [(1, 0)]
    assert "r3" in report.recovered and duo.delta_rows("T4", ["Id", "V"], "Id") == [(1, 30)]
    assert report.forced == [("d", "r4")] and duo.delta_rows("T5", ["Id", "V"], "Id") == [(1, 30)]
    assert state_rows(duo, "run IN ('r3', 'r4') AND kind IN ('tx', 'lease', 'scratch')") == []
    assert lib.cleared_transactions(duo.spark.newSession(), duo.state_table) == []
    confirmed = confirmed_clearance(duo, preview.token, by="Ann", by_run="cmd2")   # the token confirms right afterwards
    assert [(c.holder_run, c.confirmed_by) for c in confirmed.cleared] == [("r1", "Ann")]
    assert state_rows(duo, "run = 'r1' AND kind IN ('tx', 'lease')") == []


def test_200_1_the_warning_names_the_tables_the_retry_restored_before_the_refusal(duo):
    tables(duo)
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    tx = ss.transaction()
    tx.__enter__()
    ss.update(duo.target("T2"), set={"V": 0})
    ss.update(duo.target("T1"), set={"V": 0})
    ss.abandon()
    split_transaction(duo, "r1", {duo.target("T2"): "r1-1", duo.target("T1"): "r1-2"})   # T2's sorts first
    state = StateTable(duo.spark, duo.state_table, duo.clock)
    row = state_rows(duo, f"run = 'r1' AND key = 'r1-2|{duo.target('T1')}'")[0]
    state.put("tx", row.key, job=row.job, run=row.run, value=row.value, heartbeat=row.hb, status=FLAGGED)
    duo.spark.sql(f"INSERT INTO {duo.target('T1')} VALUES (9, 90)")          # T1 stays refused
    duo.clock.skip(EXPIRY + 1)
    with pytest.warns(Warning) as warned:
        report = lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo),
                             clear_flagged_run="r1")
    assert report.awaiting_confirmation is not None
    assert not any(duo.target("T2") in line for line in report.awaiting_confirmation.tables)
    assert report.restored == [duo.target("T2")]
    assert duo.target("T2") in "\n".join(str(w.message) for w in warned)


def test_200_1_a_first_clearing_call_whose_retry_succeeds_clears_and_awaits_nothing(duo, monkeypatch):
    tables(duo)
    refused_close(duo, monkeypatch, "vacuumed", also_in_tx=True)
    monkeypatch.undo()
    report = lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo),
                         clear_flagged_run="r1")
    assert report.awaiting_confirmation is None
    assert {duo.target("T1"), duo.target("T2")} <= set(report.restored)
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 10), (2, 20)]
    assert state_rows(duo, "run = 'r1' AND kind IN ('tx', 'lease')") == []
    assert lib.cleared_transactions(duo.spark.newSession(), duo.state_table) == []


def test_200_2_confirming_with_the_token_and_a_name_clears_restoring_nothing_and_records_the_name(duo, monkeypatch):
    tables(duo)
    refused_close(duo, monkeypatch, "foreign", also_in_tx=True)
    preview = first_clearing_call(duo).awaiting_confirmation
    assert preview is not None
    report = confirmed_clearance(duo, preview.token, by="Ann")
    assert report.awaiting_confirmation is None
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 0), (2, 0), (9, 90)]     # nothing restored
    assert duo.delta_rows("T2", ["Id", "V"], "Id") == [(1, 0)]
    assert not {duo.target("T1"), duo.target("T2")} & set(report.restored)
    assert state_rows(duo, "run = 'r1' AND kind IN ('tx', 'lease', 'scratch')") == []
    recorded = lib.cleared_transactions(duo.spark.newSession(), duo.state_table)
    assert [(c.holder_job, c.holder_run, c.confirmed_by, c.by_job, c.by_run) for c in recorded] == [
        ("nightly", "r1", "Ann", "ops", "cmd")]
    assert report.cleared == recorded


@pytest.mark.parametrize("case", ["token-no-name", "token-empty-name", "token-blank-name", "name-no-token",
                                  "token-no-run"])
def test_200_3_a_token_without_a_name_a_name_without_a_token_or_a_token_without_a_run_is_refused(
        duo, monkeypatch, case):
    tables(duo)
    refused_close(duo, monkeypatch, "foreign", also_in_tx=True)
    token = token_of(first_clearing_call(duo))
    table_t3(duo)
    crashed_in_tx(duo, "c", "r3", "T3")                                       # a plain recovery would restore it
    duo.clock.skip(EXPIRY + 1)
    args = {"token-no-name": dict(clear_flagged_run="r1", clearance_token=token),
            "token-empty-name": dict(clear_flagged_run="r1", clearance_token=token, tables_reconciled_by=""),
            "token-blank-name": dict(clear_flagged_run="r1", clearance_token=token, tables_reconciled_by=" \t "),
            "name-no-token": dict(clear_flagged_run="r1", tables_reconciled_by="Ann"),
            "token-no-run": dict(clearance_token=token, tables_reconciled_by="Ann")}[case]
    before = snapshot(duo)
    with pytest.raises(lib.RecoveryRefused):
        lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd", config=config(duo), **args)
    assert snapshot(duo) == before
    assert duo.delta_rows("T3", ["Id", "V"], "Id") == [(1, 0)]


@pytest.mark.parametrize("change", ["commit", "commit-to-held-back-table", "dropped", "recreated"])
def test_200_4_a_stale_token_is_refused_and_a_new_first_call_gives_one_that_works(duo, monkeypatch, change):
    tables(duo)
    refused_close(duo, monkeypatch, "foreign", also_in_tx=True)
    old = token_of(first_clearing_call(duo))
    if change == "commit":
        duo.spark.sql(f"INSERT INTO {duo.target('T1')} VALUES (8, 80)")
    elif change == "commit-to-held-back-table":
        duo.spark.sql(f"INSERT INTO {duo.target('T2')} VALUES (8, 80)")
    else:
        duo.spark.sql(f"DROP TABLE {duo.target('T1')}")
        if change == "recreated":
            duo.spark.sql(f"CREATE TABLE {duo.target('T1')} (Id INT NOT NULL, V INT) USING DELTA")
    before = snapshot(duo, ("T1", "T2"))
    with pytest.raises(lib.RecoveryRefused) as stale:
        confirmed_clearance(duo, old, by="Ann")
    assert says_call_again_without_a_token(str(stale.value))
    assert snapshot(duo, ("T1", "T2")) == before
    new = first_clearing_call(duo).awaiting_confirmation
    assert new is not None and new.token != old
    report = confirmed_clearance(duo, new.token, by="Ann")
    assert state_rows(duo, "run = 'r1' AND kind IN ('tx', 'lease', 'scratch')") == []
    assert [(c.holder_run, c.confirmed_by) for c in report.cleared] == [("r1", "Ann")]


def test_200_5_the_token_depends_only_on_the_shown_state_and_confirms_only_its_own_run(duo):
    tables(duo)
    state = StateTable(duo.spark, duo.state_table, duo.clock)
    for job, run, name in (("a", "r1", "T1"), ("b", "r2", "T2")):
        crashed_in_tx(duo, job, run, name)
        duo.spark.sql(f"INSERT INTO {duo.target(name)} VALUES (9, 90)")      # another writer: refused
        for r in state_rows(duo, f"kind = 'tx' AND run = '{run}'"):
            state.put("tx", r.key, job=r.job, run=r.run, value=r.value, heartbeat=r.hb, status=FLAGGED)
    duo.clock.skip(EXPIRY + 1)
    once = token_of(first_clearing_call(duo, "r1", by_run="look1"))
    duo.clock.skip(5)
    twice = token_of(first_clearing_call(duo, "r1", by_run="look2"))
    assert once == twice
    other = token_of(first_clearing_call(duo, "r2"))
    before = snapshot(duo, ("T1", "T2"))
    with pytest.raises(lib.RecoveryRefused):
        confirmed_clearance(duo, once, run="r2", by="Ann")
    assert snapshot(duo, ("T1", "T2")) == before
    confirmed_clearance(duo, once, run="r1", by="Ann")
    recorded = lib.cleared_transactions(duo.spark.newSession(), duo.state_table)
    assert {c.holder_run for c in recorded} == {"r1"}
    confirmed_clearance(duo, other, run="r2", by="Ann", by_run="cmd2")
    assert state_rows(duo, "run IN ('r1', 'r2') AND kind IN ('tx', 'lease')") == []


@pytest.mark.parametrize("flag", ["appears", "disappears"])
def test_200_4_a_token_goes_stale_when_another_runs_flag_on_a_shown_table_appears_or_disappears(duo, monkeypatch, flag):
    tables(duo)
    refused_close(duo, monkeypatch, "foreign")                                # r1 flagged on T1
    state = StateTable(duo.spark, duo.state_table, duo.clock)

    def flag_r5():
        state.put("tx", f"r5-0|{duo.target('T1')}", job="e", run="r5", value=version_of(duo, "T1"),
                  heartbeat=duo.clock(), status=FLAGGED)

    if flag == "disappears":
        flag_r5()
    versions = {n: version_of(duo, n) for n in ("T1", "T2")}
    old = token_of(first_clearing_call(duo))
    if flag == "appears":
        flag_r5()
    else:
        state.delete("kind = 'tx' AND run = 'r5'")
    assert {n: version_of(duo, n) for n in ("T1", "T2")} == versions          # no table version changed
    before = snapshot(duo, ("T1", "T2"))
    with pytest.raises(lib.RecoveryRefused) as stale:
        confirmed_clearance(duo, old, by="Ann")
    assert says_call_again_without_a_token(str(stale.value))
    assert snapshot(duo, ("T1", "T2")) == before
    new = token_of(first_clearing_call(duo))
    assert new != old
    report = confirmed_clearance(duo, new, by="Ann")
    assert [(c.holder_run, c.confirmed_by) for c in report.cleared] == [("r1", "Ann")]
    assert state_rows(duo, "run = 'r1' AND kind IN ('tx', 'lease')") == []


@pytest.mark.parametrize("case", ["no-flagged-transaction", "unknown-run", "still-live"])
def test_200_existing_refusals_hold_for_the_confirming_call_too(duo, monkeypatch, case):
    import re
    tables(duo)
    state = StateTable(duo.spark, duo.state_table, duo.clock)
    if case == "unknown-run":
        table_t3(duo)
        crashed_in_tx(duo, "z", "r0", "T3")                                   # a flagged run whose token is real
        duo.spark.sql(f"INSERT INTO {duo.target('T3')} VALUES (9, 90)")
        for r in state_rows(duo, "kind = 'tx' AND run = 'r0'"):
            state.put("tx", r.key, job=r.job, run=r.run, value=r.value, heartbeat=r.hb, status=FLAGGED)
        make_dead(duo, "r0")
        token = token_of(first_clearing_call(duo, "r0"))
    else:
        refused_close(duo, monkeypatch, "foreign", also_in_tx=True)           # r1 flagged and dead
        make_dead(duo, "r1")
        token = token_of(first_clearing_call(duo, "r1"))                      # r1's own genuine token
        rows = state_rows(duo, "run = 'r1' AND kind IN ('tx', 'lease', 'scratch')")
        assert rows
        for r in rows:
            if case == "still-live":                                          # it was only paused: heartbeats again
                state.put(r.kind, r.key, job=r.job, run=r.run, value=r.value, heartbeat=duo.clock(), status=r.status,
                          detail=r.detail)
            elif r.kind == "tx":                                              # an ordinary open transaction now
                state.put(r.kind, r.key, job=r.job, run=r.run, value=r.value, heartbeat=r.hb, status="open",
                          detail=r.detail)
    before = snapshot(duo)
    with pytest.raises(lib.RecoveryRefused) as refused:
        confirmed_clearance(duo, token, run="r1", by="Ann")
    assert snapshot(duo) == before
    text = str(refused.value)
    if case == "still-live":
        assert re.search(r"(?i)\blive\b|still running|still active|heartbeat|not (yet )?expired|in progress", text)
    elif case == "no-flagged-transaction":
        assert re.search(r"(?i)\b(nothing|no|not|none)\b\W+(\w+\W+){0,4}?(flagged|marked)", text)


def test_200_a_confirmed_clearance_keeps_one_record_per_transaction_still_refused(duo):
    tables(duo)
    ss = duo.session(job="nightly", run="r1", config=config(duo))
    tx = ss.transaction()
    tx.__enter__()
    ss.update(duo.target("T2"), set={"V": 0})
    ss.update(duo.target("T1"), set={"V": 0})
    ss.abandon()
    split_transaction(duo, "r1", {duo.target("T2"): "r1-1", duo.target("T1"): "r1-2"})   # two transactions
    state = StateTable(duo.spark, duo.state_table, duo.clock)
    for r in state_rows(duo, "kind = 'tx' AND run = 'r1'"):
        state.put("tx", r.key, job=r.job, run=r.run, value=r.value, heartbeat=r.hb, status=FLAGGED)
    for name in ("T1", "T2"):
        duo.spark.sql(f"INSERT INTO {duo.target(name)} VALUES (9, 90)")      # both stay refused
    duo.clock.skip(EXPIRY + 1)
    report = clear_in_two_steps(duo, by="Ann")
    recorded = lib.cleared_transactions(duo.spark.newSession(), duo.state_table)
    assert len(recorded) == 2 and report.cleared == recorded
    assert {(c.holder_run, c.confirmed_by) for c in recorded} == {("r1", "Ann")}
    for name in ("T1", "T2"):
        assert sum(duo.target(name) in c.reason for c in recorded) >= 1
    assert duo.delta_rows("T2", ["Id", "V"], "Id") == [(1, 0), (9, 90)]       # nothing restored
    assert state_rows(duo, "run = 'r1' AND kind IN ('tx', 'lease')") == []


def test_A_a_token_taken_while_refused_is_stale_once_the_refusal_goes_away_and_the_next_call_restores(duo, monkeypatch):
    tables(duo)
    refused_close(duo, monkeypatch, "vacuumed", also_in_tx=True)
    old = token_of(first_clearing_call(duo))
    monkeypatch.undo()                                                        # the files are back: no longer refused
    before = snapshot(duo, ("T1", "T2"))
    with pytest.raises(lib.RecoveryRefused):
        confirmed_clearance(duo, old)
    assert snapshot(duo, ("T1", "T2")) == before                              # nothing changed
    report = lib.recover(duo.spark.newSession(), duo.state_table, job="ops", run="cmd2", config=config(duo),
                         clear_flagged_run="r1")
    assert report.awaiting_confirmation is None
    assert duo.delta_rows("T1", ["Id", "V"], "Id") == [(1, 10), (2, 20)]
    assert duo.delta_rows("T2", ["Id", "V"], "Id") == [(1, 10)]
    assert state_rows(duo, "run = 'r1' AND kind IN ('tx', 'lease')") == []
    assert report.cleared == [] and lib.cleared_transactions(duo.spark.newSession(), duo.state_table) == []
