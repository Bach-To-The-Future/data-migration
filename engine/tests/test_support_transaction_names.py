"""Transaction names, savepoint names and the isolation level, as SQL Server treats them: a rollback to a savepoint
consumes it and every later one, a name resolves when the rollback runs (the latest savepoint of that name, else the
outermost transaction's name, else error 6401), transaction names match exactly, and savepoint names ignore trailing
spaces always and case unless the database's default collation is case-sensitive or binary. Each step runs on SQL
Server and in the support library, and the errors, @@TRANCOUNT and the rows are compared after every step."""
import pytest

import migrt_spark as lib
from support_harness import C

pytestmark = pytest.mark.slow

COLUMNS = [C("Id", "int", nullable=False), C("V", "int")]


def one_table(duo):
    duo.table("T", COLUMNS, primary_key=("Id",))
    ss = duo.session()
    duo.tsql("INSERT {s}.T VALUES (1, 10), (2, 20)")
    ss.insert_values(duo.target("T"), [{"Id": 1, "V": 10}, {"Id": 2, "V": 20}])
    return ss


def step(duo, ss, tsql, call, number=None):
    """Run `tsql` on SQL Server and `call` in the library: the same error (or none), the error number the contract
    gives, the same @@TRANCOUNT and the same rows."""
    _, errors = duo.run(tsql)
    want = (errors[0].number, errors[0].severity, errors[0].state, errors[0].text) if errors else None
    try:
        call()
        got = None
    except lib.TsqlError as exc:
        got = (exc.number, exc.severity, exc.state, exc.message)
    assert (want[0] if want else None) == number, f"SQL Server gave {want} for {tsql}"
    assert got == want, tsql
    assert ss.trancount == duo.tsql("SELECT @@TRANCOUNT AS n")[0]["n"], tsql
    duo.assert_same("T", ["Id", "V"])


def insert(duo, ss, i):
    step(duo, ss, f"INSERT {{s}}.T VALUES ({i}, {i * 10})", lambda: ss.insert_values(duo.target("T"), [{"Id": i, "V": i * 10}]))


def test_1_a_rollback_to_a_savepoint_consumes_it_and_every_later_one_and_a_name_saved_twice_goes_back_one_at_a_time(duo):
    ss = one_table(duo)
    step(duo, ss, "BEGIN TRAN", ss.begin_transaction)
    insert(duo, ss, 3)
    step(duo, ss, "SAVE TRAN a", lambda: ss.save_transaction("a"))
    insert(duo, ss, 4)
    step(duo, ss, "SAVE TRAN b", lambda: ss.save_transaction("b"))
    insert(duo, ss, 5)
    step(duo, ss, "ROLLBACK TRAN a", lambda: ss.rollback_to_save_point("a"))                 # rows 1, 2, 3
    step(duo, ss, "ROLLBACK TRAN b", lambda: ss.rollback_to_save_point("b"), 6401)          # consumed with a
    step(duo, ss, "ROLLBACK TRAN a", lambda: ss.rollback_to_save_point("a"), 6401)          # consumed itself
    step(duo, ss, "SAVE TRAN x", lambda: ss.save_transaction("x"))
    insert(duo, ss, 6)
    step(duo, ss, "SAVE TRAN x", lambda: ss.save_transaction("x"))
    insert(duo, ss, 7)
    step(duo, ss, "ROLLBACK TRAN x", lambda: ss.rollback_to_save_point("x"))                 # to the later x: 6 stays
    insert(duo, ss, 8)
    step(duo, ss, "ROLLBACK TRAN x", lambda: ss.rollback_to_save_point("x"))                 # to the earlier x: 6 goes
    step(duo, ss, "ROLLBACK TRAN x", lambda: ss.rollback_to_save_point("x"), 6401)
    step(duo, ss, "COMMIT", ss.commit_transaction)
    assert duo.delta_rows("T", ["Id", "V"], "Id") == [(1, 10), (2, 20), (3, 30)]


def test_2_a_name_resolves_when_the_rollback_runs_savepoint_first_then_the_outermost_name_else_6401(duo):
    ss = one_table(duo)
    step(duo, ss, "BEGIN TRAN Main1", lambda: ss.begin_transaction("Main1"))
    insert(duo, ss, 3)
    step(duo, ss, "BEGIN TRAN Leaf", lambda: ss.begin_transaction("Leaf"))
    step(duo, ss, "SAVE TRAN Main1", lambda: ss.save_transaction("Main1"))                 # a savepoint named as the outermost
    insert(duo, ss, 4)
    step(duo, ss, "ROLLBACK TRAN Leaf", lambda: ss.rollback_transaction("Leaf"), 6401)      # an inner level's name
    step(duo, ss, "ROLLBACK TRAN Leaf", lambda: ss.rollback_to_save_point("Leaf"), 6401)
    step(duo, ss, "ROLLBACK TRAN Nowhere", lambda: ss.rollback_transaction("Nowhere"), 6401)
    step(duo, ss, "ROLLBACK TRAN Main1", lambda: ss.rollback_transaction("Main1"))           # the savepoint: still open
    assert ss.trancount == 2
    insert(duo, ss, 5)
    step(duo, ss, "ROLLBACK TRAN Main1", lambda: ss.rollback_to_save_point("Main1"))         # now the outermost: all of it
    assert ss.trancount == 0
    for call in (lambda: ss.rollback_transaction("Main1"), lambda: ss.rollback_to_save_point("Main1"),
                 ss.rollback_transaction):
        step(duo, ss, "ROLLBACK TRAN Main1", call, 3903)

    step(duo, ss, "BEGIN TRAN", lambda: ss.begin_transaction())
    insert(duo, ss, 6)
    step(duo, ss, "BEGIN TRAN deep", lambda: ss.begin_transaction("deep"))
    insert(duo, ss, 7)
    step(duo, ss, "ROLLBACK", lambda: ss.rollback_transaction())                             # everything, both levels
    assert duo.delta_rows("T", ["Id", "V"], "Id") == [(1, 10), (2, 20)]

    # the block form resolves names the same way
    step(duo, ss, "BEGIN TRAN Main2", lambda: ss.begin_transaction("Main2"))
    step(duo, ss, "BEGIN TRAN Mid", lambda: ss.begin_transaction("Mid"))
    with ss.transaction() as tx:
        duo.tsql("BEGIN TRAN")
        insert(duo, ss, 8)
        step(duo, ss, "SAVE TRAN p", lambda: tx.save("p"))
        insert(duo, ss, 9)
        step(duo, ss, "ROLLBACK TRAN Mid", lambda: tx.rollback_to("Mid"), 6401)
        step(duo, ss, "ROLLBACK TRAN p", lambda: tx.rollback_to("p"))
        assert ss.trancount == 3
        step(duo, ss, "ROLLBACK TRAN Main2", lambda: tx.rollback_to("Main2"))
        assert ss.trancount == 0
    assert ss.trancount == 0
    duo.assert_same("T", ["Id", "V"])


def test_3_transaction_names_are_exact_and_savepoint_names_ignore_trailing_spaces_and_case_unless_cs_or_bin(duo):
    ss = one_table(duo)                                                  # the sandbox database is ..._CI_AS
    step(duo, ss, "BEGIN TRAN t1", lambda: ss.begin_transaction("t1"))
    insert(duo, ss, 3)
    step(duo, ss, "ROLLBACK TRAN T1", lambda: ss.rollback_transaction("T1"), 6401)
    step(duo, ss, "ROLLBACK TRAN [t1 ]", lambda: ss.rollback_transaction("t1 "), 6401)      # exact: a trailing space too
    step(duo, ss, "ROLLBACK TRAN [t1 ]", lambda: ss.rollback_to_save_point("t1 "), 6401)
    step(duo, ss, "SAVE TRAN sp1", lambda: ss.save_transaction("sp1"))
    insert(duo, ss, 4)
    step(duo, ss, "ROLLBACK TRAN SP1", lambda: ss.rollback_to_save_point("SP1"))          # case ignored
    step(duo, ss, "SAVE TRAN Sp2", lambda: ss.save_transaction("Sp2"))
    insert(duo, ss, 5)
    step(duo, ss, "DECLARE @n varchar(10) = 'sP2   '; ROLLBACK TRAN @n",
         lambda: ss.rollback_transaction("sP2   "))                                       # case and trailing spaces ignored
    step(duo, ss, "ROLLBACK TRAN t1", lambda: ss.rollback_transaction("t1"))
    assert duo.delta_rows("T", ["Id", "V"], "Id") == [(1, 10), (2, 20)]

    expected = duo.tsql_error("BEGIN TRAN; ROLLBACK TRAN SP1")             # SQL Server's 6401 for the name SP1
    duo.run("ROLLBACK")
    consumed = duo.tsql_error("BEGIN TRAN; ROLLBACK TRAN sp1")             # ... and for the name sp1
    duo.run("ROLLBACK")

    def same(err, want, collation):
        assert (err.number, err.severity, err.state, err.message) == \
            (want.number, want.severity, want.state, want.text), collation

    for collation, exact in [("Latin1_General_CS_AS", True), ("SQL_Latin1_General_CP1_CS_AS", True),
                             ("Latin1_General_BIN", True), ("Latin1_General_100_BIN2", True),
                             ("Latin1_General_100_CS_AS_SC", True),
                             ("Latin1_General_CI_AI", False), ("Latin1_General_100_CI_AS_SC", False)]:
        # a job of its own: a new session of the first session's job would wait for that session's live write lease
        other = duo.session(job=f"names-{collation}",
                            config=lib.Config(scratch_schema=duo.schema, database=duo.database, clock=duo.clock,
                                              default_collation=collation))
        assert other.default_collation == collation
        other.begin_transaction()
        other.save_transaction("sp1")
        other.rollback_to_save_point("sp1   ")                          # trailing spaces ignored under every collation
        assert other.trancount == 1, collation
        with pytest.raises(lib.TsqlError) as raised:                     # it went to sp1: sp1 is consumed
            other.rollback_to_save_point("sp1")
        same(raised.value, consumed, collation)
        other.save_transaction("sp1")
        if exact:
            with pytest.raises(lib.TsqlError) as raised:
                other.rollback_to_save_point("SP1")
            same(raised.value, expected, collation)
            other.rollback_to_save_point("sp1")                          # the exact name still resolves
        else:
            other.rollback_to_save_point("SP1")
        assert other.trancount == 1, collation
        other.rollback_transaction()
        assert other.trancount == 0, collation


def test_5_savepoint_names_that_differ_only_in_what_the_collation_ignores_beyond_case_are_refused(duo):
    """SQL Server treats such names as one name; the library does not work that out, and says so instead of choosing."""
    one_table(duo)

    def session(collation):
        ss = duo.session(job=f"folded-{collation}",
                         config=lib.Config(scratch_schema=duo.schema, database=duo.database, clock=duo.clock,
                                           default_collation=collation))
        ss.begin_transaction()
        return ss

    accents = session("Latin1_General_CI_AI")
    accents.save_transaction("cafe")
    with pytest.raises(lib.UnsupportedCollation):
        accents.save_transaction("CAF\u00c9")
    with pytest.raises(lib.UnsupportedCollation):                    # not error 6401: SQL Server would roll back to it
        accents.rollback_to_save_point("caf\u00e9")
    accents.rollback_to_save_point("CAFE")
    accents.rollback_transaction()

    sensitive = session("Latin1_General_CI_AS")                      # accents count here, width and kana type do not
    sensitive.save_transaction("cafe")
    sensitive.save_transaction("caf\u00e9")
    sensitive.save_transaction("cafe")                               # the same name again is not two names
    sensitive.save_transaction("\u0111i\u1ec3m")                     # a name outside ASCII is an ordinary name
    sensitive.rollback_to_save_point("\u0110I\u1ec2M")
    sensitive.rollback_to_save_point("caf\u00e9")
    sensitive.save_transaction("a")
    for other in ("\uff41", "\uff21"):                               # the fullwidth a and A
        with pytest.raises(lib.UnsupportedCollation):
            sensitive.save_transaction(other)
    sensitive.save_transaction("\u304b")                             # hiragana ka
    with pytest.raises(lib.UnsupportedCollation):
        sensitive.save_transaction("\u30ab")                         # katakana ka
    sensitive.rollback_transaction()

    binary = session("Latin1_General_100_BIN2")
    for name in ("cafe", "caf\u00e9", "a", "\uff41", "\u304b", "\u30ab"):
        binary.save_transaction(name)
    binary.rollback_transaction()


LEVELS = {1: "READ UNCOMMITTED", 2: "READ COMMITTED", 3: "REPEATABLE READ", 4: "SERIALIZABLE", 5: "SNAPSHOT"}


def sql_server_level(duo) -> str:
    return LEVELS[duo.tsql("SELECT transaction_isolation_level AS l FROM sys.dm_exec_sessions WHERE session_id = @@SPID")[0]["l"]]


def test_4_the_isolation_level_starts_read_committed_is_set_by_name_and_is_restored_when_a_scope_ends(duo):
    ss = one_table(duo)
    assert ss.isolation_level == sql_server_level(duo) == "READ COMMITTED"
    for level in ("SNAPSHOT", "READ UNCOMMITTED", "SERIALIZABLE", "READ COMMITTED", "REPEATABLE READ"):
        ss.set_isolation_level(level)
        duo.tsql(f"SET TRANSACTION ISOLATION LEVEL {level}")
        assert ss.isolation_level == sql_server_level(duo) == level

    # a procedure's level ends with it, normally ...
    duo.tsql("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
    duo.tsql("CREATE PROCEDURE {s}.p AS SET TRANSACTION ISOLATION LEVEL SNAPSHOT")
    duo.tsql("EXEC {s}.p")
    ss.set_isolation_level("SERIALIZABLE")
    with ss.scope("p"):
        ss.set_isolation_level("SNAPSHOT")
        assert ss.isolation_level == "SNAPSHOT"
        with ss.scope("inner"):
            ss.set_isolation_level("READ UNCOMMITTED")
        assert ss.isolation_level == "SNAPSHOT"
    assert ss.isolation_level == sql_server_level(duo) == "SERIALIZABLE"

    # ... or by an error
    duo.tsql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    duo.tsql("CREATE PROCEDURE {s}.q AS BEGIN SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED; "
             "INSERT {s}.T VALUES (1, 99) END")
    assert duo.run("EXEC {s}.q")[1]
    ss.set_isolation_level("REPEATABLE READ")
    with pytest.raises(lib.TsqlError):
        with ss.scope("q"):
            ss.set_isolation_level("READ UNCOMMITTED")
            ss.insert_values(duo.target("T"), [{"Id": 1, "V": 99}])
    assert ss.isolation_level == sql_server_level(duo) == "REPEATABLE READ"

    for bad in ("CHAOS", "READ_COMMITTED", "SNAPSHOT ISOLATION", "READ COMMITTED SNAPSHOT", ""):
        with pytest.raises(ValueError):
            ss.set_isolation_level(bad)
        assert ss.isolation_level == "REPEATABLE READ", bad
