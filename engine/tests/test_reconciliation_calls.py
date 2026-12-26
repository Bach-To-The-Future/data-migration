"""Procedures that call procedures are run on both sides and compared, and a caller that is "Blocked by a dependency"
only because its callees await the testing layers not built yet is run too, for information that counts for nothing."""
import dataclasses
import json
import os
import shutil

import pytest

import procedure_reconciliation_helpers as helpers
from conftest import RUN, sa_connection, sandbox_server
from migrt.core.testing import layers, verdict
from migrt.core.testing.observation import Failure, Observation
from test_reconciliation_procedures import PASSING, statuses, verify_broken, verify_project
from test_reconciliation_verify import VERSIONS, Source, Target, never_opened, same_type, subject

slow = pytest.mark.slow

BLOCKED = "Blocked by a dependency"
ONLY_THE_ERROR = "only the error was compared"
CARRIED_ON = "after an error the original carried on from"
INFORMATION_KEYS = {"outcome", "reason", "layers", "notes", "evidence", "inputs"}
LAYER_1_ONLY = [(1, "passed"), (2, "not run"), (3, "not run"), (4, "not run"), (5, "not run"), (6, "not run")]


def run_of(v) -> dict:
    """The run a verdict keeps as information."""
    assert v.information is not None, v.to_json()
    return v.information


def information_statuses(information):
    return [(layer["number"], layer["status"]) for layer in information["layers"]]


def assert_run_for_information(v, told):
    """Blocked as before, and the run is in `information`: nothing of it at the top level."""
    assert v.outcome == BLOCKED, v.to_json()
    assert v.dependencies == told, v.to_json()
    assert statuses(v) == LAYER_1_ONLY, v.to_json()
    assert v.evidence is None and v.inputs == (), v.to_json()
    for identity in told:
        assert identity in v.reason, v.reason
    assert "information only" in v.reason and "counts for nothing" in v.reason, v.reason
    information = run_of(v)
    assert set(information) == INFORMATION_KEYS, information
    assert "#" not in v.reason and "#" not in information["reason"], v.to_json()
    assert not any("#" in n["text"] for n in (*v.notes, *information["notes"])), v.to_json()


def assert_nothing_ran(v):
    assert v.information is None, v.to_json()
    assert v.ran_on == {} and v.inputs == () and v.evidence is None, v.to_json()
    assert not [layer for layer in v.layers if layer.number > 1 and layer.status == "passed"], v.to_json()


# ---------------------------------------------------------------- the gate and the record, with stand-in runners

CALLEE, OTHER = "Db.s.uspCallee", "Db.s.uspOther"
WAITED = {CALLEE: "Not reconciled", OTHER: BLOCKED}


def gate(source=None, target=None, *, open_source=None, open_target=None, **changes):
    made = subject(**{"procedure": True, "dependencies": dict(WAITED), "layers_passed": frozenset(WAITED), **changes})
    source, target = source or Source(), target or Target()
    return layers.verify(made, open_source=open_source or (lambda: source),
                         open_target=open_target or (lambda: target), same_type=same_type,
                         seeds=layers.seeds_for("calls"), catalogue_versions=VERSIONS)


def test_c2_a_subject_whose_blockers_all_pass_is_run_and_stays_blocked():
    source, target = Source(), Target()
    v = gate(source, target)
    assert_run_for_information(v, WAITED)
    information = run_of(v)
    assert information["outcome"] == "Not reconciled", information
    assert information_statuses(information) == PASSING, information
    assert information["evidence"] is None
    assert [i["seed"] for i in information["inputs"]] == [i.seed for i in source.observed] and len(source.observed) == 8
    assert any(n.get("waits_for") == ["#54"] for n in information["notes"]), information["notes"]
    assert source.closed and target.closed
    assert gate().to_json() == v.to_json()


def test_c2_the_information_is_written_and_read_back():
    v = gate()
    record = json.loads(v.to_json())
    assert record["information"] == json.loads(json.dumps(v.information))
    assert verdict.Verdict.from_json(v.to_json()).to_json() == v.to_json()
    del record["information"]                   # a record from before it was recorded
    assert verdict.Verdict.from_json(json.dumps(record)).information is None


@pytest.mark.parametrize("changes", [
    {"layers_passed": frozenset()},
    {"layers_passed": frozenset({CALLEE})},                  # one of the two that block
    {"layers_passed": frozenset({CALLEE, "Db.s.uspNone"})},
    {"manual_items": ("m1: not generated",)},
    {"layer1_passed": False, "layer1_failures": ("imports os",)},
    {"cannot_run": layers.NotReconcilableLocally("It cannot run here.")},
], ids=["none-pass", "one-passes", "another-passes", "manual-work", "layer-1-failed", "not-reconcilable-locally"])
def test_c3_the_gate_runs_nothing_unless_every_blocker_passes_and_nothing_else_stops_it(changes):
    v = gate(open_source=never_opened, open_target=never_opened, **changes)
    if changes.get("layer1_passed") is False:       # its own failure, which keeps layer 1's evidence
        assert v.information is None and v.ran_on == {} and v.inputs == (), v.to_json()
    else:
        assert_nothing_ran(v)


def test_c3_a_subject_that_nothing_blocks_is_run_as_usual_with_no_information():
    v = gate(dependencies={CALLEE: "Reconciled"}, layers_passed=frozenset({CALLEE}))
    assert v.outcome == "Not reconciled" and v.information is None, v.to_json()
    assert statuses(v) == PASSING and len(v.inputs) == 8


def test_c4_a_wrong_result_is_in_the_information_and_the_outcome_stays_blocked():
    seed = layers.seeds_for("calls").holdout[0]
    v = gate(target=Target(wrong_on=seed))
    assert_run_for_information(v, WAITED)
    information = run_of(v)
    assert information["outcome"] == "Failed", information
    assert information_statuses(information)[3:5] == [(4, "passed"), (5, "failed")], information
    assert information["evidence"]["layer"] == 5 and information["evidence"]["seed"] == seed
    assert information["evidence"]["differences"][0]["what"] == "missing row"
    assert "Layer 5" in information["reason"], information["reason"]
    assert "Layer 5" in v.reason, v.reason


class Raising(Target):
    def __init__(self, error):
        super().__init__()
        self.error = error

    def observe(self, test_input):
        raise self.error


@pytest.mark.parametrize("error, outcome", [
    (layers.NotBuilt("This is not built.", ("#999",)), "Not reconciled"),
    (layers.NotReconcilableLocally("This cannot run here."), "Not reconcilable locally"),
], ids=["not-built", "cannot-run"])
def test_c2_what_stops_the_run_for_information_leaves_the_verdict_blocked(error, outcome):
    target = Raising(error)
    v = gate(target=target)
    assert_run_for_information(v, WAITED)
    assert run_of(v)["outcome"] == outcome and str(error) in run_of(v)["reason"], v.information
    assert target.closed


def test_c4_an_error_only_the_generated_code_raises_on_empty_tables_is_in_the_information():
    class Broken(Target):
        def observe(self, test_input):
            return Observation(error=Failure(None, None, None, "AnalysisException: no such column"))

    class Quiet(Source):
        def observe(self, test_input):
            return Observation()

    v = gate(Quiet(), Broken())
    assert_run_for_information(v, WAITED)
    assert run_of(v)["outcome"] == "Failed" and run_of(v)["evidence"]["layer"] == 2, v.information
    assert "Layer 2" in v.reason, v.reason


def test_c2_the_rules_decided_before_running_have_a_new_version():
    assert verdict.DECIDED_BEFORE_RUNNING == 2


# ---------------------------------------------------------------- end to end

DATABASE = f"MigrtCallTest_{RUN}"

BATCHES = [
    "CREATE SCHEMA s",
    "CREATE TABLE s.Stock (Id int NOT NULL CONSTRAINT PK_Stock PRIMARY KEY, Qty int NOT NULL)",
    """CREATE TABLE s.Journal (
        Id int IDENTITY(50, 3) NOT NULL CONSTRAINT PK_Journal PRIMARY KEY,
        Note nvarchar(30) NULL,
        Amount int NULL)""",
    "CREATE TABLE s.Tag (Id int NOT NULL CONSTRAINT PK_Tag PRIMARY KEY, Weight int NOT NULL)",
    # ------------------------------------------------------------ a chain of calls
    """CREATE PROCEDURE s.uspPick @floor int = 2, @label nvarchar(10) = N'plain', @seen int = NULL OUTPUT AS
    BEGIN
        SELECT Id, Qty FROM s.Stock WHERE Qty > @floor;
        SELECT Id FROM s.Stock WHERE @label = N'plain';
        SET @seen = ISNULL(@floor, 0) % 1000 + 3;
        RETURN 6;
    END""",
    """CREATE PROCEDURE s.uspRecord @note nvarchar(30), @amount int AS
        INSERT INTO s.Journal (Note, Amount) VALUES (@note, @amount)""",
    """CREATE PROCEDURE s.uspDaily @least int = 1 AS
    BEGIN
        DECLARE @found int, @code int;
        EXEC @code = s.uspPick @floor = @least, @label = DEFAULT, @seen = @found OUTPUT;
        EXEC s.uspRecord @note = N'picked', @amount = @found;
        EXEC s.uspRecord @note = N'returned', @amount = @code;
        SELECT Id FROM s.Stock WHERE Qty > @found;
    END""",
    """CREATE PROCEDURE s.uspWeekly AS
    BEGIN
        EXEC s.uspDaily @least = 4;
        SELECT Id FROM s.Stock WHERE Qty <= 4;
    END""",
    """CREATE PROCEDURE s.uspByHand AS
    BEGIN
        EXEC s.uspRecord @note = N'hand', @amount = 1;
        SELECT Id FROM s.Stock FOR XML PATH('i');
    END""",
    # ------------------------------------------------------------ calls that form a ring
    """CREATE PROCEDURE s.uspPing AS
    BEGIN
        SELECT Id FROM s.Stock WHERE Qty > 3;
        EXEC s.uspPong @back = 1;
    END""",
    """CREATE PROCEDURE s.uspPong @back int = 0 AS
    BEGIN
        IF @back = 0 EXEC s.uspPing;
        ELSE SELECT Qty FROM s.Stock WHERE Qty <= 3;
    END""",
    """CREATE PROCEDURE s.uspAgain @level int = 1 AS
    BEGIN
        IF @level IS NULL OR @level <> 0
        BEGIN
            SELECT Id FROM s.Stock WHERE Qty > 5;
            EXEC s.uspAgain @level = 0;
        END
        ELSE SELECT Id FROM s.Stock WHERE Qty <= 5;
    END""",
    # ------------------------------------------------------------ errors inside a callee
    """CREATE PROCEDURE s.uspClash AS
    BEGIN
        INSERT INTO s.Tag (Id, Weight) VALUES (-700001, 1);
        INSERT INTO s.Tag (Id, Weight) VALUES (-700001, 2);
        UPDATE s.Tag SET Weight = 44;
    END""",
    "CREATE PROCEDURE s.uspMiddle AS EXEC s.uspClash",
    """CREATE PROCEDURE s.uspOuter AS
    BEGIN
        EXEC s.uspMiddle;
        SELECT Id, Weight FROM s.Tag;
    END""",
    """CREATE PROCEDURE s.uspTried AS
    BEGIN
        BEGIN TRY
            EXEC s.uspClash;
        END TRY
        BEGIN CATCH
            UPDATE s.Tag SET Weight = 333 WHERE Weight > 0;
        END CATCH
        SELECT Id, Weight FROM s.Tag;
    END""",
    "CREATE PROCEDURE s.uspGuard AS BEGIN SET XACT_ABORT ON; SELECT Id FROM s.Stock WHERE Qty > 0; END",
    """CREATE PROCEDURE s.uspBeside AS
    BEGIN
        EXEC s.uspGuard;
        EXEC s.uspClash;
    END""",
    "CREATE USER [migration_extractor] FOR LOGIN [migration_extractor]",
    "GRANT VIEW DEFINITION TO [migration_extractor]",
    "GRANT SELECT ON sys.sql_expression_dependencies TO [migration_extractor]",
]

# What each runs directly, outside its own ring.
RUNS = {"uspPick": (), "uspRecord": (), "uspDaily": ("uspPick", "uspRecord"), "uspWeekly": ("uspDaily",),
        "uspClash": (), "uspMiddle": ("uspClash",), "uspOuter": ("uspMiddle",), "uspTried": ("uspClash",),
        "uspGuard": (), "uspBeside": ("uspGuard", "uspClash")}


def name(object_name):
    return f"{DATABASE}.s.{object_name}"


def generated_file(procedure):
    return f"generated/{DATABASE}/s/procedures/{procedure}.py"


def _drop(master):
    master.query(f"IF DB_ID(N'{DATABASE}') IS NOT NULL BEGIN ALTER DATABASE [{DATABASE}] SET SINGLE_USER WITH ROLLBACK "
                 f"IMMEDIATE; DROP DATABASE [{DATABASE}]; END")


@pytest.fixture(scope="module")
def engagement():
    from migrt import engine

    made = engine.Engagement(name=f"test_{RUN}_calls", control_server_dsn=os.environ["MIGRT_CONTROL_DSN"])
    try:
        yield made
    finally:
        engine.delete_engagement_data(made)


@pytest.fixture(scope="module")
def database():
    with sa_connection() as master:
        _drop(master)
        master.query(f"CREATE DATABASE [{DATABASE}] COLLATE SQL_Latin1_General_CP1_CI_AS")
    try:
        with sa_connection(DATABASE) as conn:
            for batch in BATCHES:
                conn.query(batch)
        yield
    finally:
        with sa_connection() as master:
            _drop(master)


@pytest.fixture(scope="module")
def reconcile(database, engagement, tmp_path_factory):
    """`reconcile(procedure, dependencies)`; a result with no dependencies supplied is kept and reused. The result comes
    with the subject the engine handed the testing module: the first it records, since `verify` may enter itself."""
    from migrt import engine

    verify, kept, subjects = layers.verify, {}, []

    def recording(made, **kwargs):
        subjects.append(made)
        return verify(made, **kwargs)

    def run(procedure, dependencies=()):
        if not dependencies and procedure in kept:
            return kept[procedure]
        first = len(subjects)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(layers, "verify", recording)
            found = engine.reconcile(engagement, sandbox_server(databases=(DATABASE,)), name(procedure),
                                     tmp_path_factory.mktemp(procedure) / "out", helpers.sandbox(),
                                     dependencies=dependencies)
        if not dependencies:
            kept[procedure] = found, subjects[first]
        return found, subjects[first]

    return run


def told_reconciled(reconcile, procedure):
    """A verdict of "Reconciled" for each thing `procedure` runs, made from a real one on the same snapshot."""
    template = reconcile("uspPick")[0].verdict
    return tuple(dataclasses.replace(template, artefact=name(d), outcome="Reconciled") for d in RUNS[procedure])


@pytest.fixture(scope="module")
def unblocked(reconcile):
    """`unblocked(procedure)`: reconciled once, every callee told to be "Reconciled"."""
    kept = {}

    def run(procedure):
        if procedure not in kept:
            kept[procedure] = reconcile(procedure, told_reconciled(reconcile, procedure))
        return kept[procedure]

    return run


@pytest.fixture(scope="module")
def informed(reconcile):
    """uspDaily reconciled with the real verdicts of its callees."""
    return reconcile("uspDaily", (reconcile("uspPick")[0].verdict, reconcile("uspRecord")[0].verdict))


def same_when_run_again(found, engagement, tmp_path):
    from migrt import engine

    again = engine.rerun(engagement, found.verdict_path, tmp_path / "again", helpers.sandbox())
    assert again.verdict.to_json() == found.verdict.to_json()
    assert again.verdict.information == found.verdict.information
    assert again.rerun is not None and not again.rerun.outcome_changed


# ---------------------------------------------------------------- 1: a caller is run and compared

@slow
def test_c1_a_caller_with_reconciled_callees_passes_the_layers_that_are_built(unblocked):
    found, _ = unblocked("uspDaily")
    v = found.verdict
    assert statuses(v) == PASSING, v.to_json()
    assert v.outcome == "Not reconciled" and not v.manual_items and v.information is None, v.to_json()
    assert v.dependencies == {name("uspPick"): "Reconciled", name("uspRecord"): "Reconciled"}
    assert not any(n.get("waits_for") == ["#52"] for n in v.notes), v.notes
    assert {t.identity for t in found.target_tables} == {name("Stock"), name("Journal")}


@slow
def test_c1_the_callers_verdict_runs_again_and_is_the_same(unblocked, engagement, tmp_path):
    found, _ = unblocked("uspDaily")
    assert statuses(found.verdict) == PASSING, found.verdict.to_json()
    same_when_run_again(found, engagement, tmp_path)


@slow
@pytest.mark.parametrize("callee, old, new, where", [
    ("uspRecord", "'Amount': amount}", "'Amount': None}", name("Journal")),
    ("uspPick", "return_code = 6", "return_code = 7", name("Journal")),
    ("uspPick", 'F.col("Stock.Qty").alias("Qty")', '(F.col("Stock.Qty") + F.lit(1)).alias("Qty")', "result set 1"),
], ids=["a-written-column", "return-code", "result-set"])
def test_c1_what_a_callee_does_is_compared_in_its_caller(unblocked, engagement, tmp_path, callee, old, new, where):
    found, recorded = unblocked("uspDaily")
    v = verify_broken(found, engagement, tmp_path, name("uspDaily"), generated_file(callee), old, new, recorded)
    assert statuses(v)[:4] == [(1, "passed"), (2, "passed"), (3, "not built"), (4, "failed")], v.to_json()
    assert v.outcome == "Failed" and v.evidence is not None
    assert {d["where"] for d in v.evidence["differences"]} == {where}, v.evidence["differences"]


# ---------------------------------------------------------------- 2: run for information

@slow
def test_c2_a_caller_whose_callees_pass_every_built_layer_is_run_for_information(reconcile, informed):
    for callee in ("uspPick", "uspRecord"):
        real = reconcile(callee)[0].verdict
        assert statuses(real) == PASSING and real.outcome == "Not reconciled", real.to_json()
    v = informed[0].verdict
    assert_run_for_information(v, {name("uspPick"): "Not reconciled", name("uspRecord"): "Not reconciled"})
    assert run_of(v)["outcome"] == "Not reconciled", v.information
    assert information_statuses(run_of(v)) == PASSING, v.information
    assert run_of(v)["evidence"] is None and len(run_of(v)["inputs"]) == 8
    assert informed[1].layers_passed == frozenset({name("uspPick"), name("uspRecord")})


@slow
def test_c2_the_verdict_run_for_information_runs_again_and_is_the_same(informed, engagement, tmp_path):
    found, _ = informed
    assert found.verdict.information is not None, found.verdict.to_json()
    same_when_run_again(found, engagement, tmp_path)


@slow
def test_c2_a_caller_of_that_caller_is_run_for_information_too(reconcile, informed):
    blocked = informed[0].verdict
    assert blocked.information is not None, blocked.to_json()
    v = reconcile("uspWeekly", (blocked,))[0].verdict
    assert_run_for_information(v, {name("uspDaily"): BLOCKED})
    assert run_of(v)["outcome"] == "Not reconciled", v.information
    assert information_statuses(run_of(v)) == PASSING, v.information


# ---------------------------------------------------------------- 3: nothing runs

def with_layer(found, number, status):
    return dataclasses.replace(found, layers=tuple(dataclasses.replace(layer, status=status)
                                                   if layer.number == number else layer for layer in found.layers))


INFORMATION_PASSING = {"outcome": "Not reconciled", "reason": "r", "notes": [], "evidence": None, "inputs": []}


def information_of(found, outcome="Not reconciled", failed=None):
    return {**INFORMATION_PASSING, "outcome": outcome,
            "layers": [layer.to_json() | ({"status": "not run"} if layer.number == failed else {})
                       for layer in found.layers]}


def blocked_of(found, information):
    changed = dataclasses.replace(with_layer(with_layer(found, 2, "not run"), 4, "not run"), outcome=BLOCKED)
    return dataclasses.replace(changed, information=information)


# What is told of uspRecord beside uspPick's passing verdict, made from uspRecord's own real, passing verdict.
NOT_PASSING = {
    "no-verdict": lambda real: (),
    "another-snapshot": lambda real: (dataclasses.replace(real, snapshot="another"),),
    "another-definition": lambda real: (dataclasses.replace(real, fingerprint="0" * 64),),
    "failed": lambda real: (dataclasses.replace(real, outcome="Failed"),),
    "not-testable": lambda real: (dataclasses.replace(real, outcome="Not testable: contains manual work"),),
    "not-local": lambda real: (dataclasses.replace(real, outcome="Not reconcilable locally"),),
    "layer-1-not-passed": lambda real: (with_layer(real, 1, "failed"),),
    "layer-4-not-run": lambda real: (with_layer(real, 4, "not run"),),
    "layer-5-failed": lambda real: (with_layer(real, 5, "failed"),),
    "blocked": lambda real: (blocked_of(real, None),),
    "blocked-information-failed": lambda real: (blocked_of(real, information_of(real, "Failed")),),
    "blocked-information-short": lambda real: (blocked_of(real, information_of(real, failed=5)),),
    "passing-then-not": lambda real: (real, with_layer(real, 4, "not run")),
    "not-then-passing": lambda real: (with_layer(real, 2, "not run"), real),
}


@slow
@pytest.mark.parametrize("case", list(NOT_PASSING))
def test_c3_nothing_runs_when_a_blocking_dependency_does_not_pass(reconcile, case):
    pick, record = (reconcile(n)[0].verdict for n in ("uspPick", "uspRecord"))
    assert statuses(record) == PASSING, record.to_json()
    v = reconcile("uspDaily", (pick, *NOT_PASSING[case](record)))[0].verdict
    assert v.outcome == BLOCKED, v.to_json()
    assert_nothing_ran(v)


@slow
def test_c3_a_verdict_that_was_not_run_for_information_is_not_run_when_run_again(reconcile, engagement, tmp_path):
    """The record says "Not reconciled" for both, which alone would not tell them from two that pass."""
    pick, record = (reconcile(n)[0].verdict for n in ("uspPick", "uspRecord"))
    found, _ = reconcile("uspDaily", (pick, with_layer(record, 4, "not run")))
    assert_nothing_ran(found.verdict)
    same_when_run_again(found, engagement, tmp_path)


@slow
def test_c3_a_caller_with_manual_work_is_not_run_though_its_callees_pass(reconcile):
    record = reconcile("uspRecord")[0].verdict
    v = reconcile("uspByHand", (record,))[0].verdict
    assert v.outcome == "Not testable: contains manual work" and v.manual_items, v.to_json()
    assert_nothing_ran(v)


# ---------------------------------------------------------------- 4: broken copies

@slow
def test_c4_a_broken_callee_fails_and_its_caller_told_so_is_not_run(reconcile, engagement, tmp_path):
    found, recorded = reconcile("uspPick")
    broken = verify_broken(found, engagement, tmp_path, name("uspPick"), generated_file("uspPick"), "label = 'plain'",
                           "label = 'other'", recorded)
    assert broken.outcome == "Failed" and broken.evidence is not None, broken.to_json()
    assert {d["where"] for d in broken.evidence["differences"]} == {"result set 2"}, broken.evidence["differences"]
    v = reconcile("uspDaily", (broken, reconcile("uspRecord")[0].verdict))[0].verdict
    assert v.outcome == BLOCKED and v.dependencies[name("uspPick")] == "Failed", v.to_json()
    assert f'{name("uspPick")} has the verdict "Failed"' in v.reason, v.reason
    assert_nothing_ran(v)


@slow
def test_c4_a_broken_caller_is_caught_in_the_information(informed, engagement, tmp_path):
    found, recorded = informed
    assert found.verdict.information is not None, found.verdict.to_json()
    v = verify_broken(found, engagement, tmp_path, name("uspDaily"), generated_file("uspDaily"), "'picked'", "'Picked'",
                      recorded)
    assert_run_for_information(v, {name("uspPick"): "Not reconciled", name("uspRecord"): "Not reconciled"})
    information = run_of(v)
    assert information["outcome"] == "Failed", information
    assert information_statuses(information)[3] == (4, "failed"), information
    assert {d["where"] for d in information["evidence"]["differences"]} == {name("Journal")}, information["evidence"]
    assert "Layer 4" in information["reason"] and "Layer 4" in v.reason, v.to_json()


# ---------------------------------------------------------------- 5: calls that form a ring

@slow
@pytest.mark.parametrize("procedure", ["uspPing", "uspAgain"])
def test_c5_a_call_that_closes_a_ring_is_still_manual_work_and_members_do_not_block(reconcile, procedure):
    v = reconcile(procedure)[0].verdict
    assert v.outcome == "Not testable: contains manual work" and v.manual_items, v.to_json()
    assert v.dependencies == {}, v.to_json()
    assert_nothing_ran(v)


# Working files written by hand: each imports its callee inside the function. {cut} is the bound a broken copy changes.
PING = """
from pyspark.sql import functions as F


def uspPing(ss):
    from {package}.uspPong import uspPong

    with ss.scope("s.uspPing", procedure_call=True):
        stock = ss.spark.read.table("`{database}`.`s`.`Stock`")
        results = [stock.where(F.col("Qty") > F.lit(3)).select("Id")]
        with ss.scope("s.uspPong", procedure_call=True):
            called = uspPong(ss, back=1)
        results.extend(called.result_sets)
        return ss.result(0, {{}}, results, implicit=True)
"""
PONG = """
from pyspark.sql import functions as F


def uspPong(ss, *, back=...):
    with ss.scope("s.uspPong", procedure_call=True):
        stock = ss.spark.read.table("`{database}`.`s`.`Stock`")
        results = [stock.where(F.col("Qty") <= F.lit({cut})).select("Qty")]
        return ss.result(0, {{}}, results, implicit=True)
"""
AGAIN = """
from pyspark.sql import functions as F


def uspAgain(ss, *, level=...):
    if level is ...:
        level = 1
    with ss.scope("s.uspAgain", procedure_call=True):
        stock = ss.spark.read.table("`{database}`.`s`.`Stock`")
        if level is None or level != 0:
            from {package}.uspAgain import uspAgain as again

            results = [stock.where(F.col("Qty") > F.lit(5)).select("Id")]
            with ss.scope("s.uspAgain", procedure_call=True):
                called = again(ss, level=0)
            results.extend(called.result_sets)
        else:
            results = [stock.where(F.col("Qty") <= F.lit({cut})).select("Id")]
        return ss.result(0, {{}}, results, implicit=True)
"""


def by_hand(found, engagement, tmp_path, procedure, cut):
    project = tmp_path / "project"
    shutil.copytree(found.project, project)
    package = found.module.rsplit(".", 1)[0]
    files = {"uspPing": {"uspPing": PING, "uspPong": PONG}, "uspAgain": {"uspAgain": AGAIN}}[procedure]
    for stem, text in files.items():
        (project / generated_file(stem)).write_text(
            text.format(package=package, database=DATABASE, cut=cut),
            encoding="utf-8")
    return verify_project(found, engagement, project, name(procedure))


@slow
@pytest.mark.parametrize("procedure, cut", [("uspPing", 3), ("uspAgain", 5)])
def test_c5_working_files_written_by_hand_pass_the_built_layers(reconcile, engagement, tmp_path, procedure, cut):
    v = by_hand(reconcile(procedure)[0], engagement, tmp_path, procedure, cut)
    assert statuses(v) == PASSING, v.to_json()


@slow
@pytest.mark.parametrize("procedure, cut", [("uspPing", -100), ("uspAgain", -100)])
def test_c5_a_broken_file_written_by_hand_fails_layer_4_naming_the_difference(reconcile, engagement, tmp_path,
                                                                              procedure, cut):
    v = by_hand(reconcile(procedure)[0], engagement, tmp_path, procedure, cut)
    assert statuses(v)[:4] == [(1, "passed"), (2, "passed"), (3, "not built"), (4, "failed")], v.to_json()
    assert v.outcome == "Failed" and v.evidence is not None
    assert {(d["where"], d["what"]) for d in v.evidence["differences"]} == {("result set 2", "missing row")}, v.evidence


# ---------------------------------------------------------------- 6: an error inside a callee

@slow
def test_c6_an_error_in_a_callee_that_the_original_carries_on_after_is_compared_alone(unblocked):
    found, recorded = unblocked("uspOuter")
    v = found.verdict
    assert statuses(v) == PASSING, v.to_json()
    assert 2627 in recorded.carries_on, recorded.carries_on
    assert any(ONLY_THE_ERROR in n["text"] for n in v.notes), v.notes
    assert CARRIED_ON in v.reason[v.reason.index("Not checked"):], v.reason


@slow
def test_c6_where_the_caller_catches_the_error_everything_is_compared(unblocked, engagement, tmp_path):
    found, recorded = unblocked("uspTried")
    v = found.verdict
    assert statuses(v) == PASSING, v.to_json()
    assert not any(ONLY_THE_ERROR in n["text"] for n in v.notes), v.notes
    assert CARRIED_ON not in v.reason and recorded.carries_on == frozenset(), recorded.carries_on
    broken = verify_broken(found, engagement, tmp_path, name("uspTried"), generated_file("uspTried"), "F.lit(333)",
                           "F.lit(334)", recorded)
    assert broken.outcome == "Failed" and broken.evidence is not None, broken.to_json()
    assert {name("Tag"), "result set 1"} == {d["where"] for d in broken.evidence["differences"]}, broken.evidence


@slow
def test_c6_a_handler_in_any_procedure_of_the_call_tree_has_everything_compared(unblocked):
    """uspGuard sets XACT_ABORT ON and uspClash, called beside it, does not: the original goes on after uspClash's
    error, the conversion stops, and nothing is left out of the comparison."""
    found, recorded = unblocked("uspBeside")
    v = found.verdict
    assert recorded.carries_on == frozenset(), recorded.carries_on
    assert not any(ONLY_THE_ERROR in n["text"] for n in v.notes), v.notes
    assert statuses(v)[3] == (4, "failed") and v.evidence is not None, v.to_json()
    assert name("Tag") in {d["where"] for d in v.evidence["differences"]}, v.evidence
