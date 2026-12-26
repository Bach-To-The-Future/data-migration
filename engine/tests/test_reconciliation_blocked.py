"""Outcomes decided before anything runs (issue #52): "Blocked by a dependency" when something the artefact runs has not
reached "Reconciled", and "Not reconcilable locally" when it uses memory-optimized objects. The objects are written for
these tests: folders of data-definition files, and for memory-optimized ones a server database of their own too."""
import dataclasses
import json
import os

import pytest

import procedure_reconciliation_helpers as helpers
from conftest import RUN, sa_connection, sandbox_server

pytestmark = pytest.mark.slow

BLOCKED = "Blocked by a dependency"
CANNOT = "Not reconcilable locally"
NOT_TESTABLE = "Not testable: contains manual work"
RECONCILED = "Reconciled"

DB = "Shop"
MEMORY_DB = f"MigrtMemoryTest_{RUN}"


def shop(name):
    return f"{DB}.s.{name}"


def table(name, more=""):
    return f"CREATE TABLE s.{name} (Id int NOT NULL CONSTRAINT PK_{name} PRIMARY KEY, Qty int NOT NULL{more})"


def child(name, parent):
    return (f"CREATE TABLE s.{name} (Id int NOT NULL CONSTRAINT PK_{name} PRIMARY KEY, "
            f"ParentId int NOT NULL CONSTRAINT FK_{name} REFERENCES s.{parent} (Id) ON DELETE CASCADE)")


def deletes(procedure, table_):
    return f"CREATE PROCEDURE s.{procedure} AS DELETE FROM s.{table_} WHERE Qty > 0"


def trigger(name, on, body):
    return f"CREATE TRIGGER s.{name} ON s.{on} AFTER DELETE AS BEGIN SET NOCOUNT ON; {body} END"


SHOP = [
    "CREATE SCHEMA s",
    table("Item"),
    "CREATE PROCEDURE s.uspLeaf AS SELECT Id, Qty FROM s.Item",
    "CREATE PROCEDURE s.uspLeaf2 AS SELECT Id FROM s.Item WHERE Qty > 1",
    "CREATE PROCEDURE s.uspMid AS EXEC s.uspLeaf",
    "CREATE PROCEDURE s.uspTop AS BEGIN EXEC s.uspMid; EXEC s.uspLeaf2; END",
    "CREATE FUNCTION s.fnSeven() RETURNS int AS BEGIN RETURN 7 END",
    "CREATE VIEW s.vBase AS SELECT i.Id, i.Qty FROM s.Item AS i",
    "CREATE VIEW s.vTop AS SELECT b.Id, s.fnSeven() AS Seven FROM s.vBase AS b",
    "CREATE PROCEDURE s.uspManual AS BEGIN EXEC s.uspLeaf; SELECT Id FROM s.Item FOR XML PATH('i'); END",
    "CREATE PROCEDURE s.uspExternal AS SELECT t.Id FROM OtherDb.dbo.Thing AS t",
    # Triggers, on a table written directly, through a view, and by a foreign key action.
    table("Stock"),
    "CREATE TRIGGER s.trStock ON s.Stock AFTER INSERT AS SET NOCOUNT ON",     # another event than the write's
    deletes("uspDirect", "Stock"),
    "CREATE VIEW s.vStock AS SELECT t.Id, t.Qty FROM s.Stock AS t",
    deletes("uspViaView", "vStock"),
    table("Parent"),
    child("Kid", "Parent"),
    trigger("trKid", "Kid", "SET NOCOUNT ON;"),
    deletes("uspCascade", "Parent"),
    table("Calm"),
    trigger("trCalm", "Calm", "SET NOCOUNT ON;"),
    "DISABLE TRIGGER s.trCalm ON s.Calm",
    deletes("uspCalm", "Calm"),
    # A ring of a procedure and the trigger of the table it writes, which also calls and reads things outside the ring.
    table("Ring"),
    deletes("uspRing", "Ring"),
    trigger("trRing", "Ring", "EXEC s.uspRing; EXEC s.uspLeaf; DECLARE @n int; SELECT @n = COUNT(*) FROM s.vBase; "
                              "SET @n = s.fnSeven();"),
    table("Loop"),
    deletes("uspLoop", "Loop"),
    trigger("trLoop", "Loop", "EXEC s.uspLoop;"),
    "CREATE PROCEDURE s.uspSelf AS BEGIN SELECT Id FROM s.Item; EXEC s.uspSelf; END",
    "CREATE PROCEDURE s.uspCallsSelf AS EXEC s.uspSelf",
    # A table whose foreign key points outside the extraction: it cannot be recreated as the client has it.
    "CREATE TABLE s.Orphan (Id int NOT NULL CONSTRAINT PK_Orphan PRIMARY KEY, Qty int NOT NULL, "
    "GoneId int NOT NULL CONSTRAINT FK_Orphan_Gone REFERENCES s.Gone (Id))",
    "CREATE PROCEDURE s.uspOrphan AS BEGIN DELETE FROM s.Orphan WHERE Qty > 0; EXEC s.uspLeaf; END",
    "CREATE PROCEDURE s.uspOrphanRead AS SELECT Id, Qty, GoneId FROM s.Orphan",
    "CREATE VIEW s.vOrphan AS SELECT o.Id, o.Qty FROM s.Orphan AS o",
    "CREATE PROCEDURE s.uspOrphanElsewhere AS INSERT INTO s.Item (Id, Qty) SELECT -700001, COUNT(*) FROM s.Orphan AS o",
]

NATIVE = ("WITH NATIVE_COMPILATION, SCHEMABINDING AS BEGIN ATOMIC WITH (TRANSACTION ISOLATION LEVEL = SNAPSHOT, "
          "LANGUAGE = N'us_english') SELECT 1 AS One; END")
HOT = "WITH (MEMORY_OPTIMIZED = ON, DURABILITY = SCHEMA_AND_DATA)"


def rows_type(name, optimized=None):
    key = "PRIMARY KEY NONCLUSTERED" if optimized == "ON" else "PRIMARY KEY"
    option = f" WITH (MEMORY_OPTIMIZED = {optimized})" if optimized else ""
    return f"CREATE TYPE s.{name} AS TABLE (Id int NOT NULL {key}){option}"


MEMORY = [
    "CREATE SCHEMA s",
    "CREATE TABLE s.Embers (Id int NOT NULL CONSTRAINT PK_Embers PRIMARY KEY NONCLUSTERED, Qty int NOT NULL) " + HOT,
    table("Cool") + " WITH (MEMORY_OPTIMIZED = OFF)",
    table("Log"),
    rows_type("Sparks", "ON"),
    rows_type("ColdRows", "OFF"),
    rows_type("PlainRows"),
    "CREATE PROCEDURE s.uspRead AS SELECT Id FROM s.Embers",
    "CREATE PROCEDURE s.uspWrite AS INSERT INTO s.Embers (Id, Qty) VALUES (1, 2)",
    "CREATE VIEW s.vEmbers AS SELECT e.Id, e.Qty FROM s.Embers AS e",
    "CREATE VIEW s.vOverView AS SELECT v.Id FROM s.vEmbers AS v",
    "CREATE PROCEDURE s.uspViaView AS SELECT v.Id FROM s.vEmbers AS v",
    table("Door"),
    trigger("trDoor", "Door", "UPDATE s.Embers SET Qty = 1;"),
    deletes("uspViaTrigger", "Door"),
    table("Up"),
    child("Down", "Up"),
    trigger("trDown", "Down", "UPDATE s.Embers SET Qty = 2;"),
    deletes("uspViaCascade", "Up"),
    "CREATE PROCEDURE s.uspTakes @rows s.Sparks READONLY AS SELECT Id FROM s.Log",
    "CREATE PROCEDURE s.uspDeclares AS BEGIN DECLARE @r s.Sparks; SELECT Id FROM s.Log; END",
    "CREATE PROCEDURE s.uspNative " + NATIVE,
    "CREATE PROCEDURE s.uspNativeRead " + NATIVE.replace("SELECT 1 AS One;", "SELECT Id FROM s.Embers;"),
    "CREATE PROCEDURE s.uspWritesView AS DELETE FROM s.vEmbers WHERE Qty > 0",
    "CREATE PROCEDURE s.uspDeclaresCold AS BEGIN DECLARE @a s.ColdRows; DECLARE @b s.PlainRows; SELECT Id FROM s.Cool; END",
    "CREATE PROCEDURE s.uspBoth AS BEGIN SELECT Id FROM s.Embers; EXEC s.uspOrdinary; END",
    "CREATE PROCEDURE s.uspEmbersManual AS SELECT Id FROM s.Embers FOR XML PATH('i')",
    "CREATE PROCEDURE s.uspCallsRead AS EXEC s.uspRead",
    "CREATE PROCEDURE s.uspCallsNative AS EXEC s.uspNative",
    "CREATE PROCEDURE s.uspOrdinary AS SELECT Id, Qty FROM s.Cool",
    "CREATE PROCEDURE s.uspTakesCold @rows s.ColdRows READONLY AS SELECT Id FROM s.Log",
    "CREATE PROCEDURE s.uspTakesPlain @rows s.PlainRows READONLY AS SELECT Id FROM s.Log",
    table("Still"),
    trigger("trStill", "Still", "UPDATE s.Embers SET Qty = 3;"),
    "DISABLE TRIGGER s.trStill ON s.Still",
    deletes("uspStill", "Still"),
    # A cycle through a trigger, one of whose procedures reads a memory-optimized table.
    table("Gate"),
    deletes("uspRingA", "Gate"),
    "CREATE PROCEDURE s.uspRingB AS BEGIN SELECT Id FROM s.Embers; EXEC s.uspRingA; END",
    trigger("trGate", "Gate", "EXEC s.uspRingB;"),
]


@pytest.fixture(scope="module")
def engagement():
    from migrt import engine

    made = engine.Engagement(name=f"test_{RUN}_blocked", control_server_dsn=os.environ["MIGRT_CONTROL_DSN"])
    try:
        yield made
    finally:
        engine.delete_engagement_data(made)


def reconciler(engagement, tmp_path_factory, database, source, folders, settings):
    """`reconcile(name, dependencies)`; a result with no dependencies supplied is kept and reused."""
    from migrt import engine

    kept = {}

    def reconcile(name, dependencies=()):
        if not dependencies and name in kept:
            return kept[name]
        found = engine.reconcile(engagement, source, f"{database}.s.{name}", tmp_path_factory.mktemp(name) / "out",
                                 helpers.sandbox(), folders=folders, settings=settings,
                                 **({"dependencies": dependencies} if dependencies else {}))
        if not dependencies:
            kept[name] = found
        return found

    return reconcile


def from_folder(engagement, tmp_path_factory, database, batches):
    from migrt import engine

    files = tmp_path_factory.mktemp("definitions")
    for i, batch in enumerate(batches):
        (files / f"{i:02d}.sql").write_text(batch + "\n", encoding="utf-8")
    settings = engine.FolderSettings({database: "SQL_Latin1_General_CP1_CI_AS"}, "UTC", "2022", {database: 160},
                                     "us_english")
    return reconciler(engagement, tmp_path_factory, database, None, [engine.Folder(files, database)], settings)


@pytest.fixture(scope="module")
def shop_run(engagement, tmp_path_factory):
    return from_folder(engagement, tmp_path_factory, DB, SHOP)


def drop_memory_database(master):
    master.query(f"IF DB_ID(N'{MEMORY_DB}') IS NOT NULL BEGIN ALTER DATABASE [{MEMORY_DB}] SET SINGLE_USER WITH ROLLBACK "
                 f"IMMEDIATE; DROP DATABASE [{MEMORY_DB}]; END")


@pytest.fixture(scope="module")
def memory_server():
    with sa_connection() as master:
        drop_memory_database(master)
        master.query(f"CREATE DATABASE [{MEMORY_DB}] COLLATE SQL_Latin1_General_CP1_CI_AS")
    try:
        with sa_connection(MEMORY_DB) as conn:
            conn.query(f"ALTER DATABASE [{MEMORY_DB}] ADD FILEGROUP InMemory CONTAINS MEMORY_OPTIMIZED_DATA")
            conn.query(f"ALTER DATABASE [{MEMORY_DB}] ADD FILE (NAME = N'inmemory', FILENAME = "
                       f"N'/var/opt/mssql/data/{MEMORY_DB}_inmemory') TO FILEGROUP InMemory")
            for batch in [*MEMORY, "CREATE USER [migration_extractor] FOR LOGIN [migration_extractor]",
                          "GRANT VIEW DEFINITION TO [migration_extractor]",
                          "GRANT SELECT ON sys.sql_expression_dependencies TO [migration_extractor]"]:
                conn.query(batch)
        yield
    finally:
        with sa_connection() as master:
            drop_memory_database(master)


@pytest.fixture(scope="module")
def memory_from_server(engagement, tmp_path_factory, memory_server):
    return reconciler(engagement, tmp_path_factory, MEMORY_DB, sandbox_server(databases=(MEMORY_DB,)), (), None)


@pytest.fixture(scope="module")
def memory_from_files(engagement, tmp_path_factory):
    return from_folder(engagement, tmp_path_factory, MEMORY_DB, MEMORY)


@pytest.fixture(scope="module", params=["server", "files"])
def memory_run(request):
    return request.getfixturevalue(f"memory_from_{request.param}")


def verdict_for(template, artefact, outcome=RECONCILED, **changes):
    """A real verdict on the same snapshot, made to be the one of `artefact` with `outcome`."""
    return dataclasses.replace(template, artefact=artefact, outcome=outcome, **changes)


def reconciled(run, *names):
    """A verdict of "Reconciled" for each of these objects of the shop. Functions and triggers get no verdict of their
    own, so each is made from the real one of a procedure on the same snapshot."""
    template = run("uspLeaf").verdict
    return tuple(verdict_for(template, shop(n)) for n in names)


def nothing_ran(v):
    assert v.ran_on == {} and v.inputs == (), v.to_json()
    assert not [layer for layer in v.layers if layer.number > 1 and layer.status == "passed"], v.to_json()


def assert_outcome(v, outcome):
    """`outcome`, except that manual work comes first: writing through a view and native compilation may still be manual
    work."""
    assert v.outcome == (NOT_TESTABLE if v.manual_items else outcome), v.to_json()


def assert_blocked(v, told):
    """`told`: identity -> the supplied outcome that counted, or None."""
    assert v.outcome == BLOCKED, v.to_json()
    assert v.dependencies == told, v.to_json()
    for identity, outcome in told.items():
        if outcome != RECONCILED:
            assert identity in v.reason, v.reason
            assert (outcome or "no verdict") in v.reason, v.reason
    assert "#" not in v.reason and not any("#" in n["text"] for n in v.notes)
    nothing_ran(v)
    assert v.information is None, v.to_json()


def assert_blocked_and_run(v, told):
    """Blocked, with the run kept as information only."""
    assert v.outcome == BLOCKED and v.dependencies == told, v.to_json()
    assert v.information is not None and v.information["outcome"] == "Not reconciled", v.to_json()
    assert v.inputs == () and v.evidence is None, v.to_json()
    assert not [layer for layer in v.layers if layer.number > 1 and layer.status != "not run"], v.to_json()


# ---------------------------------------------------------------- 1: what is run blocks

@pytest.mark.parametrize("artefact, runs", [
    ("uspTop", ("uspMid", "uspLeaf2")),            # called; what uspMid calls further down is not named
    ("vTop", ("vBase", "fnSeven")),                # a view and a function read
    ("uspDirect", ("trStock",)),                   # an enabled trigger, whatever its event
    ("uspViaView", ("vStock", "trStock")),         # written through a view
    ("uspCascade", ("trKid",)),                    # written by a foreign key action
])
def test_c1_with_no_verdict_for_what_it_runs_it_is_blocked_naming_each(shop_run, artefact, runs):
    v = shop_run(artefact).verdict
    told = {shop(n): None for n in runs}
    assert v.dependencies == told, v.to_json()
    if artefact == "uspViaView" and v.manual_items:                # writes through a view
        assert_outcome(v, BLOCKED)
        nothing_ran(v)
    else:
        assert_blocked(v, told)


@pytest.mark.parametrize("artefact, runs", [
    ("uspTop", ("uspMid", "uspLeaf2")),
    ("vTop", ("vBase", "fnSeven")),
    ("uspDirect", ("trStock",)),
    ("uspCascade", ("trKid",)),
])
def test_c1_with_a_reconciled_verdict_for_every_dependency_it_goes_on_as_before(shop_run, artefact, runs):
    v = shop_run(artefact, reconciled(shop_run, *runs)).verdict
    assert v.outcome != BLOCKED, v.to_json()
    assert v.dependencies == {shop(n): RECONCILED for n in runs}, v.to_json()
    if artefact == "vTop":          # reading a view and calling a function are not manual work
        assert v.outcome == "Not reconciled" and not v.manual_items, v.to_json()
    if artefact == "uspTop":        # a procedure that calls procedures is run as any other
        assert v.outcome == "Not reconciled" and not any(n.get("waits_for") == ["#52"] for n in v.notes), v.to_json()
        assert [layer.status for layer in v.layers] == ["passed", "passed", "not built", "passed", "passed",
                                                        "not built"], v.to_json()


@pytest.mark.parametrize("changes, counted", [
    ({"artefact": shop("uspLeaf")}, None),                  # of another artefact
    ({"snapshot": "another-snapshot"}, None),
    ({"fingerprint": "0" * 64}, None),                      # of another test definition
    ({"outcome": "Failed"}, "Failed"),
    ({"outcome": "Not reconciled"}, "Not reconciled"),
    ({"outcome": "Reconciled, weakly tested"}, "Reconciled, weakly tested"),
], ids=["artefact", "snapshot", "fingerprint", "failed", "not-reconciled", "weakly-tested"])
def test_c1_only_a_reconciled_verdict_of_that_artefact_snapshot_and_definition_unblocks(shop_run, changes, counted):
    mid, leaf = reconciled(shop_run, "uspMid", "uspLeaf2")
    v = shop_run("uspTop", (leaf, dataclasses.replace(mid, **changes))).verdict
    told = {shop("uspMid"): counted, shop("uspLeaf2"): RECONCILED}
    if changes == {"outcome": "Not reconciled"}:       # its layers passed, so the caller is run for information
        assert_blocked_and_run(v, told)
    else:
        assert_blocked(v, told)


def test_c1_a_dependencys_own_real_verdict_is_named_by_its_outcome(shop_run):
    """uspLeaf's verdict as reached (not Reconciled while layers are not built) blocks its caller."""
    real = shop_run("uspLeaf").verdict
    assert real.outcome == "Not reconciled" and real.dependencies == {}
    v = shop_run("uspMid", (real,)).verdict
    assert_blocked_and_run(v, {shop("uspLeaf"): "Not reconciled"})
    assert shop_run("uspMid", (verdict_for(real, real.artefact),)).verdict.outcome != BLOCKED


@pytest.mark.parametrize("artefact", ["uspCalm", "uspExternal"])
def test_c1_a_disabled_trigger_and_an_external_reference_never_block(shop_run, artefact):
    v = shop_run(artefact).verdict
    assert v.outcome != BLOCKED and v.dependencies == {}, v.to_json()


# ---------------------------------------------------------------- 2: call cycles

def test_c2_a_ring_is_blocked_only_by_what_one_of_its_members_runs_outside_it(shop_run):
    """uspRing runs only trRing, its fellow member; trRing also calls uspLeaf and reads vBase and fnSeven, outside the
    ring."""
    outside = ("uspLeaf", "vBase", "fnSeven")
    v = shop_run("uspRing").verdict
    assert v.outcome == BLOCKED, v.to_json()
    assert shop("uspRing") not in v.dependencies, v.dependencies
    for name in outside:
        assert v.dependencies[shop(name)] is None and shop(name) in v.reason, v.to_json()
    nothing_ran(v)

    one_short = shop_run("uspRing", reconciled(shop_run, "uspLeaf", "vBase")).verdict
    assert one_short.outcome == BLOCKED and shop("fnSeven") in one_short.reason, one_short.to_json()

    told = shop_run("uspRing", reconciled(shop_run, *outside)).verdict
    assert told.outcome != BLOCKED, told.to_json()
    assert {told.dependencies[shop(n)] for n in outside} == {RECONCILED}, told.to_json()


def test_c2_members_of_a_cycle_through_a_trigger_do_not_block_one_another(shop_run):
    v = shop_run("uspLoop").verdict
    assert v.outcome != BLOCKED and set(v.dependencies.values()) <= {None}, v.to_json()
    assert shop("uspLoop") not in v.dependencies


def test_c2_a_caller_of_a_self_recursive_procedure_is_blocked_though_the_callee_cannot_be_generated(shop_run):
    assert_blocked(shop_run("uspCallsSelf").verdict, {shop("uspSelf"): None})


# ---------------------------------------------------------------- 3: memory-optimized objects

def assert_memory_optimized(v, named):
    assert v.outcome == CANNOT, v.to_json()
    assert named.casefold() in v.reason.casefold(), v.reason
    if named != "natively compiled":
        assert "memory-optimized" in v.reason.casefold() or "memory optimized" in v.reason.casefold(), v.reason
    assert any(n.get("waits_for") == ["#103"] for n in v.notes), v.notes
    assert "#" not in v.reason and not any("#" in n["text"] for n in v.notes)
    nothing_ran(v)


@pytest.mark.parametrize("artefact, named", [
    ("uspRead", "Embers"),
    ("uspWrite", "Embers"),
    ("vEmbers", "Embers"),
    ("vOverView", "Embers"),            # a view through a view
    ("uspViaView", "Embers"),
    ("uspViaTrigger", "Embers"),
    ("uspViaCascade", "Embers"),        # the trigger of a table a cascade reaches
])
def test_c3_what_uses_memory_optimized_tables_is_not_reconcilable_locally(memory_run, artefact, named):
    assert_memory_optimized(memory_run(artefact).verdict, named)


@pytest.mark.parametrize("artefact", ["uspOrdinary", "uspStill"])
def test_c3_ordinary_tables_and_disabled_triggers_are_unaffected(memory_run, artefact):
    v = memory_run(artefact).verdict
    assert v.outcome not in (CANNOT, BLOCKED), v.to_json()
    assert not any(n.get("waits_for") == ["#103"] for n in v.notes), v.notes


def use_of(memory_run, engagement, artefact):
    """What the source says `artefact` uses that is memory-optimized, on the snapshot a reconciliation stored."""
    from migrt import engine
    from migrt.sources.sqlserver import reconciliation

    snapshot = engine.read_snapshot(engagement, memory_run("uspRead").snapshot_id)
    return reconciliation.memory_optimized_use(snapshot, f"{MEMORY_DB}.s.{artefact}")


@pytest.mark.parametrize("artefact, named", [
    ("uspTakes", ("Sparks",)),
    ("uspDeclares", ("Sparks",)),
    ("uspNative", ("natively compiled",)),
    ("uspNativeRead", ("natively compiled", "Embers")),
    ("uspWritesView", ("Embers",)),             # written through a view
])
def test_c3_table_types_native_compilation_and_writes_through_a_view_are_detected(memory_run, engagement, artefact,
                                                                                  named):
    from migrt.core.testing import layers

    found = use_of(memory_run, engagement, artefact)
    assert isinstance(found, layers.NotReconcilableLocally), found
    assert found.waits_for == ("#103",)
    reason = str(found)
    for name in named:
        assert name.casefold() in reason.casefold(), reason
    if named != ("natively compiled",):
        assert "memory-optimized" in reason.casefold() or "memory optimized" in reason.casefold(), reason
    assert "#" not in reason, reason


@pytest.mark.parametrize("artefact", [
    "uspOrdinary", "uspTakesCold", "uspTakesPlain", "uspDeclaresCold", "uspStill",
    "uspCallsRead", "uspCallsNative",           # what they call uses such objects, and they do not
])
def test_c3_an_artefact_that_uses_none_of_its_own_has_no_memory_optimized_use(memory_run, engagement, artefact):
    assert use_of(memory_run, engagement, artefact) is None


# ---------------------------------------------------------------- 4: the order

def test_c4_manual_work_comes_before_blocked(shop_run):
    v = shop_run("uspManual").verdict
    assert v.outcome == NOT_TESTABLE and v.manual_items, v.to_json()
    assert v.dependencies == {shop("uspLeaf"): None}, v.to_json()
    nothing_ran(v)


@pytest.mark.parametrize("artefact, outcome", [
    ("uspEmbersManual", NOT_TESTABLE),          # manual work before memory-optimized
    ("uspBoth", CANNOT),                        # memory-optimized before blocked
])
def test_c4_manual_work_then_memory_optimized_then_blocked(memory_run, artefact, outcome):
    v = memory_run(artefact).verdict
    assert v.outcome == outcome, v.to_json()
    nothing_ran(v)


@pytest.mark.parametrize("caller, callee", [("uspCallsRead", "uspRead"), ("uspCallsNative", "uspNative")])
def test_c4_a_caller_of_a_memory_optimized_artefact_is_blocked(memory_run, caller, callee):
    identity = f"{MEMORY_DB}.s.{callee}"
    found = memory_run(caller)
    assert_blocked(found.verdict, {identity: None})
    assert not any(n.get("waits_for") == ["#103"] for n in found.verdict.notes), found.verdict.notes

    real = memory_run(callee).verdict
    assert_outcome(real, CANNOT)
    assert_blocked(memory_run(caller, (real,)).verdict, {identity: real.outcome})


# ---------------------------------------------------------------- 5: the record

def same_when_run_again(found, engagement, tmp_path):
    from migrt import engine
    from migrt.core.testing.verdict import Verdict

    again = engine.rerun(engagement, found.verdict_path, tmp_path / "again", helpers.sandbox())
    assert again.verdict.to_json() == found.verdict.to_json()
    assert again.rerun is not None and not again.rerun.outcome_changed
    record = json.loads(found.verdict_path.read_text(encoding="utf-8"))
    assert record["dependencies"] == found.verdict.dependencies
    assert Verdict.from_json(json.dumps(record)) == Verdict.from_json(found.verdict.to_json())
    del record["dependencies"]                  # a record from before dependencies were recorded
    assert Verdict.from_json(json.dumps(record)).dependencies == {}


def test_c5_a_blocked_verdict_records_what_it_was_told_and_runs_again_the_same(shop_run, engagement, tmp_path):
    from migrt.core.testing import verdict as verdicts

    assert verdicts.BLOCKED_BY_DEPENDENCY == BLOCKED
    mid, leaf = reconciled(shop_run, "uspMid", "uspLeaf2")
    found = shop_run("uspTop", (dataclasses.replace(mid, outcome="Failed"), leaf))
    assert found.verdict.dependencies == {shop("uspMid"): "Failed", shop("uspLeaf2"): RECONCILED}
    same_when_run_again(found, engagement, tmp_path)


def test_c5_a_verdict_unblocked_by_what_it_was_told_runs_again_without_being_told(shop_run, engagement, tmp_path):
    found = shop_run("uspTop", reconciled(shop_run, "uspMid", "uspLeaf2"))
    assert found.verdict.outcome != BLOCKED
    same_when_run_again(found, engagement, tmp_path)


def test_c5_a_memory_optimized_verdict_runs_again_the_same(memory_run, engagement, tmp_path):
    found = memory_run("uspViaTrigger")
    assert found.verdict.outcome == CANNOT, found.verdict.to_json()
    same_when_run_again(found, engagement, tmp_path)


# ---------------------------------------------------------------- what the first review found

def test_a_cycle_uses_what_any_of_its_members_uses(memory_run):
    assert_memory_optimized(memory_run("uspRingA").verdict, "Embers")


def test_a_table_that_cannot_be_recreated_is_not_reconcilable_locally_before_it_is_blocked(shop_run):
    v = shop_run("uspOrphan").verdict
    assert v.outcome == CANNOT and "Orphan" in v.reason, v.to_json()
    assert "#" not in v.reason and not any("#" in n["text"] for n in v.notes)
    nothing_ran(v)


@pytest.mark.parametrize("artefact", ["uspOrphanRead", "vOrphan", "uspOrphanElsewhere"])
def test_what_only_reads_a_table_whose_reference_leaves_the_extraction_runs(shop_run, artefact):
    """The table is created without the foreign key: only a write would have to check it."""
    v = shop_run(artefact).verdict
    assert v.outcome == "Not reconciled", v.to_json()
    assert [layer.status for layer in v.layers] == ["passed", "passed", "not built", "passed", "passed", "not built"], (
        v.to_json())
    said = [n["text"] for n in v.notes if "outside the extraction" in n["text"]]
    assert len(said) == 1 and shop("Orphan") in said[0] and shop("Gone") in said[0], v.notes


@pytest.mark.parametrize("artefact, waits_for", [
    ("vTop", [["#282"]]),                # a function has no verdict of its own yet
    ("uspDirect", [["#52"]]),            # nor has a trigger
    ("uspTop", []),                      # a procedure has one: nothing is unbuilt
])
def test_a_blocked_verdict_says_what_is_not_built_for_what_it_waits_for(shop_run, artefact, waits_for):
    v = shop_run(artefact).verdict
    assert v.outcome == BLOCKED, v.to_json()
    assert [n["waits_for"] for n in v.notes if "waits_for" in n] == waits_for, v.notes
    assert not any("#" in n["text"] for n in v.notes)


def test_the_test_definition_records_the_rules_that_decide_before_anything_runs(shop_run):
    assert shop_run("uspLeaf").verdict.definition["decided_before_running"] == 2
