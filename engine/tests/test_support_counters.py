"""Counters shared beyond one table: the row-version counter (one per database) and sequence counters (one per sequence)
are drawn from by jobs that write different tables, so no table's write lease protects them. Every draw hands out each
value once, whatever runs at the same time, whatever the state table's reads show, and whatever fails around its write."""
import dataclasses
import threading

import pytest

from migrt_spark.state import StateTable
from support_harness import C

pytestmark = pytest.mark.slow

CONFLICT = "[DELTA_CONCURRENT_APPEND] io.delta.exceptions.ConcurrentAppendException: Files were added by a concurrent update."
DROPPED = "org.apache.spark.SparkException: Block rdd_1_0 does not exist"


def in_parallel(*work):
    """Run each piece of work on a thread of its own and re-raise the first failure on the test's thread."""
    errors: list[BaseException] = []

    def run(fn):
        try:
            fn()
        except BaseException as exc:                     # noqa: BLE001 - re-raised on the test's thread
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(fn,)) for fn in work]
    [t.start() for t in threads]
    [t.join() for t in threads]
    if errors:
        raise errors[0]


def hold_first_counter_read(state, kind, barrier):
    """Make the first read of a `kind` counter that `state.advance` makes wait, after reading, until every session sharing
    the barrier has made its own: each then writes from what it read, so the draws overlap. Later reads are not held."""
    real_get, real_advance = state.get, state.advance
    inside, held = threading.local(), []

    def advance(*args, **kwargs):
        inside.on = True
        try:
            return real_advance(*args, **kwargs)
        finally:
            inside.on = False

    def get(k, key):
        row = real_get(k, key)
        if k == kind and getattr(inside, "on", False) and not held:
            held.append(row)
            barrier.wait()
        return row

    state.get, state.advance = get, advance
    return held


def counter_rows(duo, kind, key):
    return duo.spark.table(duo.state_table).where(f"kind = '{kind}' AND key = '{key}'").collect()


def reserved(before, count, step):
    """The values a reservation that returned `before` holds."""
    return [before + step * i for i in range(1, count + 1)]


# ---------------------------------------------------------------------- overlapping draws

def test_1_two_runs_writing_different_tables_of_one_database_never_share_a_row_version(duo):
    database = "rv_shared"
    columns = [C("Id", "int", nullable=False), C("V", "int"), C("Ver", "rowversion")]
    for name in ("A", "B"):
        duo.table(name, columns)
        duo.specs[name] = dataclasses.replace(duo.specs[name], database=database)
    setup = duo.session(job="setup", run="setup")
    setup.insert_values(duo.target("A"), [{"Id": 0, "V": 0}])          # the counter exists: 1
    setup.close()
    first, second = duo.session(job="a", run="ra"), duo.session(job="b", run="rb")
    barrier = threading.Barrier(2, timeout=120)
    held = [hold_first_counter_read(ss.state, "rowversion", barrier) for ss in (first, second)]
    in_parallel(lambda: first.insert_values(duo.target("A"), [{"Id": 1, "V": 1}, {"Id": 2, "V": 1}]),
                lambda: second.insert_values(duo.target("B"), [{"Id": 1, "V": 2}, {"Id": 2, "V": 2}]))
    assert all(held), "the two draws did not overlap"
    versions = [int.from_bytes(bytes(r.Ver), "big") for name in ("A", "B") for r in duo.spark.table(duo.target(name)).collect()]
    assert sorted(versions) == [1, 2, 3, 4, 5], f"a row version was handed out twice: {sorted(versions)}"
    assert first.dbts(database) == 5


@pytest.mark.parametrize("start, increment", [(5, 3), (-50, -7)])
def test_2_two_runs_drawing_from_one_sequence_never_get_the_same_value(duo, start, increment):
    name = f"{duo.schema}.Seq"
    assert duo.session(job="setup").next_sequence_values(name, start=start, increment=increment) == start
    sessions = [duo.session(job="a"), duo.session(job="b")]
    barrier = threading.Barrier(2, timeout=120)
    held = [hold_first_counter_read(ss.state, "sequence", barrier) for ss in sessions]
    firsts: list[int] = []
    in_parallel(*[lambda ss=ss: firsts.append(ss.next_sequence_values(name, 2, start=start, increment=increment))
                  for ss in sessions])
    assert all(held), "the two draws did not overlap"
    handed = [start] + [f + increment * k for f in firsts for k in range(2)]
    assert sorted(handed) == sorted(start + increment * k for k in range(5)), f"a value was handed out twice: {handed}"
    rows = counter_rows(duo, "sequence", name)
    assert len(rows) == 1
    assert rows[0].value == start + increment * 4                      # the last value handed out


# ---------------------------------------------------------------------- forced interleaving

@pytest.mark.parametrize("stale, kind, step, initial", [
    ("the row before the first caller advanced it", "rowversion", 1, 0),
    ("None", "sequence", -4, 104),
])
def test_4_a_caller_that_read_a_stale_counter_still_gets_values_disjoint_from_the_first_callers(duo, stale, kind, step,
                                                                                               initial):
    key = f"{duo.schema}.{kind}"
    first = StateTable(duo.spark, duo.state_table, duo.clock)
    second = StateTable(duo.spark, duo.state_table, duo.clock)
    firsts: list[int] = []
    if stale == "None":
        firsts += reserved(first.advance(kind, key, 3, step, initial, "job", "run"), 3, step)
        seen = None
    else:
        firsts += reserved(first.advance(kind, key, 2, step, initial, "job", "run"), 2, step)
        seen = first.get(kind, key)
        firsts += reserved(first.advance(kind, key, 3, step, initial, "job", "run"), 3, step)
    assert firsts == [initial + step * k for k in range(1, len(firsts) + 1)]

    real_get, reads = second.get, []

    def stale_get(k, kk):
        reads.append((k, kk))
        return seen if len(reads) == 1 else real_get(k, kk)

    second.get = stale_get                                   # type: ignore[method-assign]
    theirs = reserved(second.advance(kind, key, 3, step, initial, "job", "run"), 3, step)
    assert reads and reads[0] == (kind, key)
    assert not set(theirs) & set(firsts), f"the stale caller got {theirs}, the first had {firsts}"
    assert len(counter_rows(duo, kind, key)) == 1
    after = reserved(first.advance(kind, key, 1, step, initial, "job", "run"), 1, step)
    assert not set(after) & set(firsts + theirs)


# ---------------------------------------------------------------------- faults around the write

class FaultySql:
    """A Spark session that forwards everything, except that its first UPDATE or MERGE statement fails with `error`, before
    it runs or after it has committed. Between the two, `meanwhile` runs: another caller's draw."""

    def __init__(self, spark, when, error, meanwhile):
        self._spark, self._when, self._error, self._meanwhile = spark, when, error, meanwhile
        self.injected: list[str] = []

    def __getattr__(self, name):
        return getattr(self._spark, name)

    def sql(self, statement, *args, **kwargs):
        if self.injected or not statement.lstrip().upper().startswith(("UPDATE", "MERGE")):
            return self._spark.sql(statement, *args, **kwargs)
        self.injected.append(statement)
        if self._when == "after its write committed":
            self._spark.sql(statement, *args, **kwargs).collect()
        self._meanwhile()
        raise Exception(self._error)


@pytest.mark.parametrize("when, error, counter", [
    ("before its write", CONFLICT, "existing"),
    ("after its write committed", DROPPED, "existing"),
    ("after its write committed", CONFLICT, "new"),
    ("before its write", DROPPED, "new"),
], ids=["conflict-before-update", "dropped-after-update", "conflict-after-create", "dropped-before-create"])
def test_5_a_draw_that_meets_a_conflict_or_a_dropped_block_hands_no_value_out_twice(duo, when, error, counter):
    kind, step, initial = "sequence", 10, -5
    key = f"{duo.schema}.faulty"
    plain = StateTable(duo.spark, duo.state_table, duo.clock)
    handed: dict[str, list[int]] = {}
    if counter == "existing":
        handed["setup"] = reserved(plain.advance(kind, key, 1, step, initial, "job", "setup"), 1, step)

    def meanwhile():
        handed["other"] = reserved(plain.advance(kind, key, 2, step, initial, "job", "other"), 2, step)

    faulty = StateTable(duo.spark, duo.state_table, duo.clock)
    proxy = FaultySql(duo.spark, when, error, meanwhile)
    faulty.spark = proxy                                     # type: ignore[assignment]
    handed["faulty"] = reserved(faulty.advance(kind, key, 2, step, initial, "job", "faulty"), 2, step)
    assert len(proxy.injected) == 1, "the draw's write did not go through spark.sql as one UPDATE or MERGE statement"
    handed["later"] = reserved(plain.advance(kind, key, 3, step, initial, "job", "later"), 3, step)
    values = [v for vs in handed.values() for v in vs]
    assert len(values) == len(set(values)), f"a value was handed out twice: {handed}"
    assert len(counter_rows(duo, kind, key)) == 1


@pytest.mark.parametrize("kind, step, initial, counter, error", [
    ("sequence", -3, 50, "existing", CONFLICT),
    ("sequence", -3, 50, "new", DROPPED),
    ("identity", 1, 0, "existing", DROPPED),
    ("identity", 1, 0, "new", CONFLICT),
], ids=["sequence-update-conflict", "sequence-create-dropped", "identity-update-dropped", "identity-create-conflict"])
def test_5b_a_draw_whose_own_write_committed_before_it_failed_keeps_its_values_with_no_gap(duo, kind, step, initial,
                                                                                          counter, error):
    key = f"{duo.schema}.T{kind}"
    plain = StateTable(duo.spark, duo.state_table, duo.clock)
    handed: list[int] = []
    if counter == "existing":
        before = plain.advance(kind, key, 1, step, initial, "job", "setup")
        assert before == initial
        handed += reserved(before, 1, step)
    faulty = StateTable(duo.spark, duo.state_table, duo.clock)
    proxy = FaultySql(duo.spark, "after its write committed", error, lambda: None)
    faulty.spark = proxy                                     # type: ignore[assignment]
    before = faulty.advance(kind, key, 2, step, initial, "job", "faulty")
    assert len(proxy.injected) == 1, "the draw's write did not go through spark.sql as one UPDATE or MERGE statement"
    assert before == initial + step * len(handed), "the draw that committed did not keep its own reservation"
    handed += reserved(before, 2, step)
    handed += reserved(plain.advance(kind, key, 1, step, initial, "job", "later"), 1, step)
    assert handed == [initial + step * k for k in range(1, len(handed) + 1)], f"values left a gap: {handed}"
    rows = counter_rows(duo, kind, key)
    assert len(rows) == 1 and rows[0].value == handed[-1]


# ---------------------------------------------------------------------- rollback

def test_6_a_sequence_value_drawn_in_a_rolled_back_transaction_is_not_handed_out_again(duo):
    duo.table("T", [C("Id", "int", nullable=False), C("V", "int")])
    name = f"{duo.schema}.Orders"
    ss = duo.session(job="nightly", run="r1")
    with ss.transaction() as tx:
        ss.insert_values(duo.target("T"), [{"Id": 1, "V": 1}])
        first = ss.next_sequence_values(name, 2, start=100, increment=-3)
        tx.rollback()
    assert duo.delta_rows("T", ["Id", "V"], "Id") == []                  # the transaction was rolled back
    assert first == 100
    again = ss.next_sequence_values(name, start=100, increment=-3)
    later = duo.session(job="other", run="r2").next_sequence_values(name, start=100, increment=-3)
    assert again not in (100, 97) and again <= 94 and (100 - again) % 3 == 0
    assert later not in (100, 97, again) and later < again and (100 - later) % 3 == 0
