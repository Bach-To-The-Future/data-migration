"""Reconciliation of a DML trigger. The engine says what it cannot run yet; the testing module runs the original on SQL
Server and hand-written converted triggers on Spark, through the support library's write wrappers, and compares."""
import hashlib
import os
import re
import shutil
import typing

import pytest

import procedure_reconciliation_helpers as helpers
from conftest import RUN, sa_connection, sandbox_server

pytestmark = pytest.mark.slow

DATABASE = f"MigrtTrigTest_{RUN}"
COLLATION = "SQL_Latin1_General_CP1_CI_AS"

# Reading `inserted` or `deleted` is not generated yet, so a trigger that does is manual work: the engine finds a trigger
# whole only where it reads neither.
COUNTS = "AS UPDATE s.Tally SET Fired = Fired % 1000 + 1"

# What each trigger under comparison does: count the statement, and log the rows it was given.
LOGS = """AS
BEGIN
    SET NOCOUNT ON;
    UPDATE s.Tally SET Fired = Fired % 1000 + 1;
    INSERT INTO s.Journal (ParcelId, Kind, Amount) SELECT i.{key}, 1, i.{amount} FROM inserted AS i;
    INSERT INTO s.Journal (ParcelId, Kind, Amount) SELECT d.{key}, 2, d.{amount} FROM deleted AS d;
END"""

BATCHES = [
    "CREATE SCHEMA s",
    "CREATE TABLE s.Depot (Id int NOT NULL CONSTRAINT PK_Depot PRIMARY KEY, Size int NOT NULL)",
    """CREATE TABLE s.Parcel (
        Id int IDENTITY(10, 3) NOT NULL CONSTRAINT PK_Parcel PRIMARY KEY,
        DepotId int NOT NULL CONSTRAINT FK_Parcel_Depot REFERENCES s.Depot (Id),
        Weight int NOT NULL CONSTRAINT CK_Parcel CHECK (Weight >= 0))""",
    "CREATE TABLE s.Badge (Code int NOT NULL CONSTRAINT UQ_Badge UNIQUE, Score int NOT NULL)",
    "CREATE TABLE s.Tally (Id int NOT NULL CONSTRAINT PK_Tally PRIMARY KEY, Fired int NOT NULL)",
    "CREATE TABLE s.Journal (ParcelId int NOT NULL, Kind int NOT NULL, Amount int NOT NULL)",
    "CREATE TRIGGER s.trParcel ON s.Parcel AFTER DELETE, INSERT, UPDATE " + LOGS.format(key="Id", amount="Weight"),
    "CREATE TRIGGER s.trBadge ON s.Badge INSTEAD OF UPDATE, INSERT " + LOGS.format(key="Code", amount="Score"),
    """CREATE TABLE s.Crate (Id int NOT NULL CONSTRAINT PK_Crate PRIMARY KEY,
        DepotId int NOT NULL CONSTRAINT FK_Crate_Depot REFERENCES s.Depot (Id))""",
    "CREATE TRIGGER s.trCrate ON s.Crate AFTER DELETE, INSERT, UPDATE " + COUNTS,
    "CREATE TRIGGER s.trCrateOff ON s.Crate AFTER INSERT, UPDATE, DELETE AS DELETE FROM s.Journal",
    "DISABLE TRIGGER s.trCrateOff ON s.Crate",
    "CREATE TABLE s.Sack (Code int NOT NULL CONSTRAINT UQ_Sack UNIQUE, Score int NOT NULL)",
    "CREATE TRIGGER s.trSack ON s.Sack INSTEAD OF UPDATE, INSERT " + COUNTS,
    "CREATE TABLE s.Noted (Id int NOT NULL CONSTRAINT PK_Noted PRIMARY KEY)",
    "CREATE TRIGGER s.trNoted ON s.Noted AFTER INSERT AS SELECT Id FROM inserted FOR XML PATH('item')",
    "CREATE TABLE s.Twice (Id int NOT NULL CONSTRAINT PK_Twice PRIMARY KEY)",
    "CREATE TRIGGER s.trTwiceA ON s.Twice AFTER INSERT AS SET NOCOUNT ON",
    "CREATE TRIGGER s.trTwiceB ON s.Twice AFTER DELETE AS SET NOCOUNT ON",
    "CREATE VIEW s.vDepot AS SELECT Id, Size FROM s.Depot",
    "CREATE TRIGGER s.trView ON s.vDepot INSTEAD OF INSERT " + COUNTS,
    "CREATE USER [migration_extractor] FOR LOGIN [migration_extractor]",
    "GRANT VIEW DEFINITION TO [migration_extractor]",
    "GRANT SELECT ON sys.sql_expression_dependencies TO [migration_extractor]",
]

# The descriptions the delivered project cannot carry yet, written by hand: each table as the database above declares it.
SPECS = {
    "Depot": 'columns=(Column("Id", "int", False), Column("Size", "int", False)), '
             'uniques=(Unique("PK_Depot", ("Id",), primary=True),)',
    "Parcel": 'columns=(Column("Id", "int", False, (10, 3)), Column("DepotId", "int", False), '
              'Column("Weight", "int", False)), uniques=(Unique("PK_Parcel", ("Id",), primary=True),), '
              'checks=(Check("CK_Parcel", "`Weight` >= 0", ("Weight",)),), '
              'foreign_keys=(ForeignKey("FK_Parcel_Depot", ("DepotId",), {Depot!r}, ("Id",)),)',
    "Badge": 'columns=(Column("Code", "int", False), Column("Score", "int", False)), '
             'uniques=(Unique("UQ_Badge", ("Code",)),)',
    "Tally": 'columns=(Column("Id", "int", False), Column("Fired", "int", False)), '
             'uniques=(Unique("PK_Tally", ("Id",), primary=True),)',
    "Journal": 'columns=(Column("ParcelId", "int", False), Column("Kind", "int", False), '
               'Column("Amount", "int", False))',
}
PASSING = [(1, "passed"), (2, "passed"), (3, "not built"), (4, "passed"), (5, "passed"), (6, "not built")]
PARCEL_TABLES = ("Depot", "Journal", "Parcel", "Tally")
BADGE_TABLES = ("Badge", "Journal", "Tally")


def name(object_name):
    return f"{DATABASE}.s.{object_name}"


def statuses(v):
    return [(layer.number, layer.status) for layer in v.layers]


def _drop(master):
    master.query(f"IF DB_ID(N'{DATABASE}') IS NOT NULL BEGIN ALTER DATABASE [{DATABASE}] SET SINGLE_USER WITH ROLLBACK "
                 f"IMMEDIATE; DROP DATABASE [{DATABASE}]; END")


@pytest.fixture(scope="module")
def engagement():
    from migrt import engine

    made = engine.Engagement(name=f"test_{RUN}_triggers", control_server_dsn=os.environ["MIGRT_CONTROL_DSN"])
    try:
        yield made
    finally:
        engine.delete_engagement_data(made)


@pytest.fixture(scope="module")
def reconciled(engagement, tmp_path_factory):
    """Each trigger reconciled once by the engine."""
    from migrt import engine

    found = {}

    def reconcile(trigger):
        if trigger not in found:
            found[trigger] = engine.reconcile(engagement, sandbox_server(databases=(DATABASE,)), name(trigger),
                                              tmp_path_factory.mktemp(trigger) / "out", helpers.sandbox())
        return found[trigger]

    with sa_connection() as master:
        _drop(master)
        master.query(f"CREATE DATABASE [{DATABASE}] COLLATE {COLLATION}")
    try:
        with sa_connection(DATABASE) as conn:
            for batch in BATCHES:
                conn.query(batch)
        yield reconcile
    finally:
        with sa_connection() as master:
            _drop(master)


def assert_nothing_ran(v):
    assert v.ran_on == {} and v.inputs == () and v.evidence is None, v.to_json()
    assert all(status in ("not run", "not built") for number, status in statuses(v) if number > 1), v.to_json()
    assert "#" not in v.reason and not any("#" in n["text"] for n in v.notes)


# ---------------------------------------------------------------- criteria 1 and 2: what the engine says

@pytest.mark.parametrize("trigger, table, events, tables", [
    ("trCrate", "Crate", ("insert", "update", "delete"), ("Crate", "Depot", "Tally")),     # a disabled one beside it
    ("trSack", "Sack", ("insert", "update"), ("Sack", "Tally")),
])
def test_c1_a_whole_trigger_is_not_reconciled_for_the_description_of_its_table(reconciled, engagement, trigger, table,
                                                                              events, tables):
    from migrt import engine
    from migrt.core.testing import inputs, verdict
    from migrt.sources.sqlserver import reconciliation as source_runner

    found = reconciled(trigger)
    v = found.verdict
    assert v.outcome == verdict.NOT_RECONCILED and v.manual_items == () and v.artefact == name(trigger), v.to_json()
    assert_nothing_ran(v)
    assert statuses(v)[0] == (1, "passed")
    assert any(n.get("waits_for") == ["#122"] and name(table) in n["text"] for n in v.notes), v.notes
    assert f"def {found.function}(" in (found.project / (found.module.replace(".", "/") + ".py")).read_text("utf-8")
    assert sorted(t.identity for t in found.target_tables) == [name(t) for t in tables]
    snapshot = engine.read_snapshot(engagement, found.snapshot_id)
    assert source_runner.trigger_of(snapshot, name(trigger)) == inputs.TriggerSpec(name(table), events)
    assert sorted(t.identity for t in source_runner.slice_of(snapshot, name(trigger)).tables) == [name(t) for t in tables]


@pytest.mark.parametrize("trigger, tables", [
    ("trNoted", ("Noted",)), ("trParcel", PARCEL_TABLES), ("trBadge", BADGE_TABLES),
])
def test_c1_a_trigger_with_manual_work_is_not_testable(reconciled, trigger, tables):
    from migrt.core.testing import verdict

    found = reconciled(trigger)
    v = found.verdict
    assert v.outcome == verdict.NOT_TESTABLE and v.manual_items and v.ran_on == {} and v.inputs == (), v.to_json()
    assert found.module and found.function
    assert sorted(t.identity for t in found.target_tables) == [name(t) for t in tables]


@pytest.mark.parametrize("trigger", ["trCrate", "trNoted"])
def test_c1_the_written_verdict_runs_again_and_is_the_same(reconciled, engagement, tmp_path, trigger):
    from migrt import engine

    found = reconciled(trigger)
    again = engine.rerun(engagement, found.verdict_path, tmp_path / "again", helpers.sandbox())
    assert again.verdict.to_json() == found.verdict.to_json()


@pytest.mark.parametrize("trigger, said, waits_for", [
    ("trCrateOff", ("disabled",), None),
    ("trTwiceA", ("more than one", "several", "other", "two"), "#52"),
    ("trView", ("view",), "#52"),
], ids=["disabled", "two-on-its-table", "on-a-view"])
def test_c2_a_trigger_of_a_shape_not_run_is_not_reconciled_and_says_why(reconciled, trigger, said, waits_for):
    from migrt.core.testing import verdict

    v = reconciled(trigger).verdict
    assert v.outcome == verdict.NOT_RECONCILED, v.to_json()
    assert_nothing_ran(v)
    assert any(words in v.reason.lower() for words in said), v.reason
    if waits_for:
        assert any(n.get("waits_for") == [waits_for] for n in v.notes), v.notes


# ---------------------------------------------------------------- criteria 3 to 5: both sides run

def target_of(found, table):
    [parts] = [t.name for t in found.target_tables if t.identity == name(table)]
    return ".".join(f"`{p}`" for p in parts)


def converted(found, project, *, trigger, table, timing, events, key, amount, before=""):
    """Write the converted trigger and the table descriptions into `project` by hand. `before` breaks it."""
    shutil.copytree(found.project, project)
    (project / (found.module.replace(".", "/") + ".py")).write_text(f'''from pyspark.sql import functions as F


def {found.function}(ss, inserted, deleted):
{before}    ss.update({target_of(found, "Tally")!r}, set={{"Fired": F.col("Fired") % 1000 + 1}})
    for kind, rows in ((1, inserted), (2, deleted)):
        ss.insert({target_of(found, "Journal")!r}, rows.select(
            F.col("{key}").alias("ParcelId"), F.lit(kind).alias("Kind"), F.col("{amount}").alias("Amount")))
''', encoding="utf-8")
    tables = [t.identity.rsplit(".", 1)[1] for t in found.target_tables]
    targets = {t: target_of(found, t) for t in tables}
    specs = []
    for t in tables:
        wired = (f", triggers=(Trigger({trigger!r}, {timing!r}, frozenset({events!r}), {found.function}),)"
                 if t == table else "")
        specs.append(f"    TableSpec({targets[t]!r}, {DATABASE!r}, 's', {t!r}, {SPECS[t].format(**targets)}, "
                     f"collation={COLLATION!r}{wired}),\n")
    (project / "generated" / "table_descriptions.py").write_text(
        "from migrt_spark import Check, Column, ForeignKey, TableSpec, Trigger, Unique\n"
        f"from {found.module} import {found.function}\n\nTABLES = [\n{''.join(specs)}]\n", encoding="utf-8")
    return project


class Recording:
    """A runner, with the inputs of the trigger's statements it was given kept."""

    def __init__(self, wrapped, seen):
        self.wrapped, self.seen = wrapped, seen

    def __getattr__(self, attribute):
        return getattr(self.wrapped, attribute)

    def observe(self, test_input):
        if test_input.role in ("visible", "holdout"):
            self.seen.append(test_input)
        return self.wrapped.observe(test_input)


def verify(found, engagement, project, trigger):
    """The testing module on `project`: the verdict, and the inputs each side was run with."""
    from migrt import engine
    from migrt.core.testing import layers
    from migrt.sources.sqlserver import reconciliation as source_runner
    from migrt.targets.pyspark import reconciliation as target_runner

    identity = name(trigger)
    snapshot = engine.read_snapshot(engagement, found.snapshot_id)
    subject = layers.Subject(identity, snapshot.id, True, (), (), None, source_runner.slice_of(snapshot, identity),
                             trigger=source_runner.trigger_of(snapshot, identity))
    original, generated = [], []
    v = layers.verify(
        subject,
        open_source=lambda: typing.cast(typing.Any, Recording(
            source_runner.Runner(helpers.address(), snapshot, identity), original)),
        open_target=lambda: typing.cast(typing.Any, Recording(target_runner.Runner(
            project, found.module, found.function, found.target_tables, settings=project / "settings.json",
            errors=project / "error-mapping.json", parameters=[], label=RUN), generated)),
        same_type=target_runner.same_type, seeds=found.seeds,
        catalogue_versions=found.verdict.definition["tolerance_catalogue"])
    return v, original, generated


PARCEL: dict[str, typing.Any] = dict(trigger="trParcel", table="Parcel", timing="after", events=("insert", "update", "delete"), key="Id",
              amount="Weight")
BADGE: dict[str, typing.Any] = dict(trigger="trBadge", table="Badge", timing="instead_of", events=("insert", "update"), key="Code",
             amount="Score")


@pytest.fixture(scope="module")
def after_trigger(reconciled, engagement, tmp_path_factory):
    """The matching AFTER trigger, verified once: the engine's result, the project and what the run gave."""
    found = reconciled("trParcel")
    project = converted(found, tmp_path_factory.mktemp("after") / "project", **PARCEL)
    return found, project, verify(found, engagement, project, "trParcel")


def assert_passes(v, original, generated, table, events):
    assert statuses(v) == PASSING and v.outcome == "Not reconciled", v.to_json()
    every = {(event, rows) for event in events for rows in (0, 1, 5)}
    for role in ("visible", "holdout"):
        assert {(i["event"], i["rows"]) for i in v.inputs if i["role"] == role} == every, v.inputs
    documents = [t.to_json() for t in original]
    assert [t.to_json() for t in generated] == documents
    assert [i["sha256"] for i in v.inputs] == [hashlib.sha256(d.encode("utf-8")).hexdigest() for d in documents]
    for entry, test_input in zip(v.inputs, original):
        dml = test_input.dml
        assert dml is not None
        assert (dml.table, dml.event, len(dml.rows)) == (name(table), entry["event"], entry["rows"])
        if dml.event != "insert":          # the rows named are loaded ones, so this many rows are affected
            loaded = test_input.tables[name(table)]
            held = {tuple(row[loaded.columns.index(c)] for c in dml.key) for row in loaded.rows}
            keys = [row[:len(dml.key)] for row in dml.rows]
            assert len(set(keys)) == len(keys) and set(keys) <= held, (dml, loaded)


def test_c3_a_matching_after_trigger_passes_with_every_event_at_0_1_and_5_rows(after_trigger):
    _, _, (v, original, generated) = after_trigger
    assert_passes(v, original, generated, "Parcel", ("insert", "update", "delete"))


def test_c3_a_matching_instead_of_trigger_passes_and_only_its_events_run(reconciled, engagement, tmp_path):
    found = reconciled("trBadge")
    v, original, generated = verify(found, engagement, converted(found, tmp_path / "project", **BADGE), "trBadge")
    assert_passes(v, original, generated, "Badge", ("insert", "update"))


@pytest.mark.parametrize("shape, before, table, rows", [
    (PARCEL, "    inserted, deleted = inserted.orderBy('Id').limit(1), deleted.orderBy('Id').limit(1)\n", "Journal", 5),
    (BADGE, "    if inserted.isEmpty() and deleted.isEmpty():\n        return\n", "Tally", 0),
], ids=["only-the-first-row", "nothing-on-no-rows"])
def test_c4_a_wrong_trigger_fails_naming_the_table_the_event_and_the_rows(reconciled, engagement, tmp_path, shape,
                                                                         before, table, rows):
    found = reconciled(shape["trigger"])
    project = converted(found, tmp_path / "project", before=before, **shape)
    v, _, _ = verify(found, engagement, project, shape["trigger"])
    assert v.outcome == "Failed" and dict(statuses(v))[4] == "failed" and v.evidence is not None, v.to_json()
    assert {d["where"] for d in v.evidence["differences"]} == {name(table)}, v.evidence["differences"]
    failing = v.inputs[-1]
    assert failing["rows"] == rows, v.inputs
    text = v.reason.replace(str(failing["seed"]), "").lower()
    count = r"(?<!\d)0(?!\d)|\bno rows?\b|\bzero\b" if rows == 0 else rf"(?<!\d){rows}(?!\d)"
    assert failing["event"] in text and "row" in text and re.search(count, text), v.reason


def test_c5_the_same_seeds_give_the_same_inputs_and_the_same_verdict(after_trigger, engagement):
    found, project, (v, original, _) = after_trigger
    again, repeated, _ = verify(found, engagement, project, "trParcel")
    assert [t.to_json() for t in repeated] == [t.to_json() for t in original]
    assert again.to_json() == v.to_json()
