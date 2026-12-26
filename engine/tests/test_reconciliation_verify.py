"""The testing module's order of layers and its verdict (spec "The testing module"): layers run cheapest first and stop at
the first failure; layers 3 and 6 are not built, so no verdict is "Reconciled" yet; every verdict records the test
definition's fingerprint. The runners here are stand-ins at the system boundary. Needs no server."""
import json

import pytest

from migrt.core.ir import VType
from migrt.core.testing import layers, verdict
from migrt.core.testing.inputs import CatalogSlice, Check, ColumnSpec, TableSpec
from migrt.core.testing.observation import Column, Failure, Observation, ResultSet

INT = VType.of("integer", bits=32, signed=True)
TABLE = TableSpec("Db.s.T", columns=(ColumnSpec("Id", INT, nullable=False), ColumnSpec("Qty", INT, nullable=False)),
                  keys=(("Id",),), checks=(Check("CK_Qty", ("Qty",)),))
SLICE = CatalogSlice((TABLE,))
SOURCE_TYPE = {"vocabulary": INT.to_json()}
TARGET_TYPE = {"spark": "int"}
SHAPE = (Column("Id", SOURCE_TYPE), Column("Qty", SOURCE_TYPE))
VERSIONS = {"differences_source": "s1", "differences_target": "t1"}


def same_type(expected, actual):
    return expected["vocabulary"]["name"] == "integer" and actual["spark"] == "int"


def rows_of(test_input):
    return next(iter(test_input.tables.values())).rows


SOURCE_ENVIRONMENT = {"sql_server_image": "stand-in:1", "sql_server_version": "16.0.1"}
TARGET_ENVIRONMENT = {"spark": "4.0.0", "delta": "4.0.0", "python": "3.12.3", "support_library": "0.1.0"}


class Source:
    where = "stand-in SQL Server"
    environment = SOURCE_ENVIRONMENT

    def __init__(self, *, disagree=False):
        self.observed, self.disagree, self.closed = [], disagree, False

    def accept(self, table, rows):
        return [{"CK_Qty"} if int(r["Qty"]) < 0 else set() for r in rows]

    def observe(self, test_input):
        self.observed.append(test_input)
        if self.disagree:
            raise layers.ClientDisagrees("the client read 50 rows; Extended Events counted 49")
        return Observation(result_sets=(ResultSet(SHAPE, rows_of(test_input)),))

    def close(self):
        self.closed = True


class Target:
    where = "stand-in Spark"
    environment = TARGET_ENVIRONMENT

    def __init__(self, *, wrong_on=None, static_error=False, columns=("Id", "Qty")):
        self.observed, self.wrong_on, self.static_error, self.columns, self.closed = [], wrong_on, static_error, columns, False

    def observe(self, test_input):
        self.observed.append(test_input)
        if self.static_error and not rows_of(test_input):
            return Observation(error=Failure(None, None, None, "AnalysisException: [UNRESOLVED_COLUMN.WITH_SUGGESTION]"))
        rows = rows_of(test_input)
        if test_input.seed == self.wrong_on:
            rows = rows[1:]
        return Observation(result_sets=(ResultSet(tuple(Column(c, TARGET_TYPE) for c in self.columns), rows),))

    def close(self):
        self.closed = True


def never_opened():
    raise AssertionError("a runner was opened")


def subject(**kw):
    defaults = dict(artefact="Db.s.vT", snapshot="snapshot-1", layer1_passed=True, layer1_failures=(), manual_items=(),
                    shape=SHAPE, tables=SLICE)
    return layers.Subject(**{**defaults, **kw})


def run(subj=None, source=None, target=None, seeds=None):
    source, target = source or Source(), target or Target()
    seeds = seeds or layers.seeds_for("snapshot-1:Db.s.vT")
    found = layers.verify(subj or subject(), open_source=lambda: source, open_target=lambda: target, same_type=same_type,
                          seeds=seeds, catalogue_versions=VERSIONS)
    return found, source, target


def statuses(v):
    return [(layer.number, layer.status) for layer in v.layers]


def test_a_conversion_that_agrees_passes_every_layer_that_is_built_and_is_still_not_reconciled():
    v, source, target = run()
    assert statuses(v) == [(1, "passed"), (2, "passed"), (3, "not built"), (4, "passed"), (5, "passed"), (6, "not built")]
    assert v.outcome == verdict.NOT_RECONCILED
    assert "expression checks" in v.reason and "mutation testing" in v.reason
    assert {layer.number: layer.waits_for for layer in v.layers if layer.status == "not built"} == {3: ("#56",), 6: ("#57",)}
    assert len(v.seeds["visible"]) == 5 and len(v.seeds["holdout"]) == 3
    assert [i.seed for i in source.observed] == list(v.seeds["visible"]) + list(v.seeds["holdout"])
    assert len(target.observed) == 1 + 8 and not target.observed[0].tables["Db.s.T"].rows   # the static check first
    assert all(int(q) >= 0 for i in source.observed for _, q in rows_of(i))                  # checks met
    assert source.closed and target.closed
    assert v.ran_on == {"source": "stand-in SQL Server", "target": "stand-in Spark"}


def test_the_verdict_records_the_fingerprint_of_the_test_definition():
    v, _, _ = run()
    assert v.fingerprint == verdict.pinned_fingerprint(VERSIONS)
    assert v.definition["tolerance_catalogue"] == VERSIONS
    assert v.definition["seed_counts"] == {"visible": 5, "holdout": 3}
    assert verdict.is_valid(v, VERSIONS)
    assert not verdict.is_valid(v, {**VERSIONS, "differences_target": "t2"})   # a catalogue changed: invalid


def test_the_same_inputs_give_the_same_verdict():
    assert run()[0].to_json() == run()[0].to_json()
    json.loads(run()[0].to_json())


def test_a_difference_on_a_hold_out_seed_fails_layer_5_with_its_evidence_and_stops():
    seeds = layers.seeds_for("snapshot-1:Db.s.vT")
    v, _, target = run(target=Target(wrong_on=seeds.holdout[1]))
    assert statuses(v) == [(1, "passed"), (2, "passed"), (3, "not built"), (4, "passed"), (5, "failed"), (6, "not run")]
    assert v.outcome == verdict.FAILED and v.evidence is not None
    assert v.evidence["layer"] == 5 and v.evidence["seed"] == seeds.holdout[1]
    assert v.evidence["dimension"] == "Completeness"
    assert v.evidence["differences"][0]["what"] == "missing row"
    assert [i.seed for i in target.observed[1:]] == list(seeds.visible) + list(seeds.holdout[:2])


def test_a_layer_1_failure_fails_the_verdict_before_anything_runs():
    v = layers.verify(subject(layer1_passed=False, layer1_failures=("imports os",)), open_source=never_opened,
                      open_target=never_opened, same_type=same_type, seeds=layers.seeds_for("x"),
                      catalogue_versions=VERSIONS)
    assert statuses(v) == [(1, "failed"), (2, "not run"), (3, "not run"), (4, "not run"), (5, "not run"), (6, "not run")]
    assert v.outcome == verdict.FAILED and v.evidence is not None and v.evidence["layer"] == 1


def test_a_failed_code_check_is_the_artefacts_own_failure_even_where_a_dependency_blocks_it():
    """So that its own defect goes to repair now, not when what it runs is done."""
    v = layers.verify(subject(layer1_passed=False, layer1_failures=("imports os",), dependencies={"Db.s.p": None}),
                      open_source=never_opened, open_target=never_opened, same_type=same_type,
                      seeds=layers.seeds_for("x"), catalogue_versions=VERSIONS)
    assert v.outcome == verdict.FAILED and v.evidence is not None and v.evidence["layer"] == 1, v.to_json()
    assert v.dependencies == {"Db.s.p": None}                        # what it also waits for stays recorded


def test_manual_work_makes_it_not_testable_and_nothing_runs():
    v = layers.verify(subject(manual_items=("M1: money arithmetic",)), open_source=never_opened,
                      open_target=never_opened, same_type=same_type, seeds=layers.seeds_for("x"),
                      catalogue_versions=VERSIONS)
    assert v.outcome == verdict.NOT_TESTABLE and v.manual_items == ("M1: money arithmetic",)
    assert statuses(v)[0] == (1, "passed")


def test_the_static_check_fails_on_an_error_on_empty_tables_or_a_shape_that_differs():
    v, source, _ = run(target=Target(static_error=True))
    assert statuses(v)[:2] == [(1, "passed"), (2, "failed")] and v.outcome == verdict.FAILED
    assert v.evidence is not None
    assert "UNRESOLVED_COLUMN" in v.evidence["text"] and source.observed == []

    v, _, _ = run(target=Target(columns=("Id", "Quantity")))
    assert statuses(v)[1] == (2, "failed") and v.evidence is not None and v.evidence["differences"][0]["what"] == "column name"


def test_the_static_check_says_so_when_the_original_shape_is_unknown():
    v, _, _ = run(subject(shape=None))
    assert statuses(v)[1] == (2, "passed")
    assert any("shape" in n["text"] for n in v.layers[1].notes)


def test_a_client_that_disagrees_with_the_server_blocks_the_verdict_as_a_testing_module_defect():
    v, _, _ = run(source=Source(disagree=True))
    assert v.outcome == verdict.BLOCKED_BY_DEFECT and "Extended Events" in v.reason
    assert statuses(v)[3] == (4, "not run")


def test_an_artefact_the_sandbox_cannot_build_is_not_reconcilable_locally():
    def refuse():
        raise layers.NotReconcilableLocally("Db.s.T is memory-optimized, which the sandbox cannot recreate yet")

    v = layers.verify(subject(), open_source=refuse, open_target=lambda: Target(), same_type=same_type,
                      seeds=layers.seeds_for("x"), catalogue_versions=VERSIONS)
    assert v.outcome == verdict.NOT_RECONCILABLE_LOCALLY and "memory-optimized" in v.reason


def test_slice_the_generator_cannot_fill_leaves_it_not_reconciled_with_the_reason():
    xml = TableSpec("Db.s.X", columns=(ColumnSpec("Doc", VType.of("xml"), nullable=False),))
    v, _, _ = run(subject(tables=CatalogSlice((xml,))))
    assert v.outcome == verdict.NOT_RECONCILED and "Db.s.X.Doc" in v.reason
    assert statuses(v)[3] == (4, "not run")


def test_seeds_are_drawn_once_per_key_and_held_out_ones_differ_from_visible_ones():
    a, b = layers.seeds_for("k"), layers.seeds_for("k")
    assert a == b and not set(a.visible) & set(a.holdout)
    assert layers.seeds_for("other").visible != a.visible


@pytest.mark.parametrize("module", ["generator", "comparison", "layers", "verdict", "inputs", "observation"])
def test_the_testing_module_imports_nothing_but_the_core_and_the_standard_library(module):
    """No LLM, no source, no target, no support library takes part in a verdict (independence rules 1 and 5)."""
    import ast
    import pathlib
    import sys

    from migrt.core import testing

    path = pathlib.Path(testing.__file__).parent / f"{module}.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and not n.level}
    outside = {i for i in imported if i.split(".")[0] not in sys.stdlib_module_names}
    assert outside == set(), f"{module} imports {outside}"


def test_something_the_testing_module_does_not_build_yet_leaves_it_not_reconciled_with_what_it_waits_for():
    def unbuilt():
        raise layers.NotBuilt("Db.s.T.Total is a computed column, which the target's sandbox tables do not reproduce",
                              ("#52",))

    v = layers.verify(subject(), open_source=lambda: Source(), open_target=unbuilt, same_type=same_type,
                      seeds=layers.seeds_for("x"), catalogue_versions=VERSIONS)
    assert v.outcome == verdict.NOT_RECONCILED and "computed column" in v.reason
    assert {"text": v.reason, "waits_for": ["#52"]} in v.notes


def test_the_verdict_lists_what_the_comparison_and_the_static_check_do_not_cover_yet():
    v, _, _ = run()
    texts = " ".join(n["text"] for n in v.notes)
    for gap in ("messages", "return value", "statements were reached", "hold-out seeds"):
        assert gap in texts, gap
    assert "output parameters" not in texts                        # they are compared
    assert "#" not in texts                                        # ticket numbers only in waits_for


# ---------------------------------------------------------------- re-running a verdict from its own record

def test_the_verdict_records_its_snapshot_and_each_inputs_seed_role_and_digest():
    import hashlib

    v, source, _ = run()
    assert v.snapshot == "snapshot-1"
    assert [(i["seed"], i["role"]) for i in v.inputs] == (
        [(s, "visible") for s in v.seeds["visible"]] + [(s, "holdout") for s in v.seeds["holdout"]])
    assert [i["sha256"] for i in v.inputs] == [hashlib.sha256(t.to_json().encode("utf-8")).hexdigest()
                                               for t in source.observed]
    assert "seeds" not in json.dumps(v.definition)                # recorded with the verdict, not fingerprinted
    assert v.definition["seed_counts"] == {"visible": 5, "holdout": 3}


def test_a_verdict_reads_back_from_its_record():
    for found in (run()[0], run(target=Target(wrong_on=layers.seeds_for("snapshot-1:Db.s.vT").visible[2]))[0]):
        assert verdict.Verdict.from_json(found.to_json()) == found


def test_a_verdict_rerun_from_its_own_record_draws_the_same_inputs_and_reaches_the_same_verdict():
    """The record alone gives the seeds back: nothing is derived again from the snapshot or the artefact."""
    wrong = layers.seeds_for("snapshot-1:Db.s.vT").holdout[0]
    first, _, _ = run(target=Target(wrong_on=wrong))
    record = verdict.Verdict.from_json(first.to_json())
    seeds = layers.Seeds.recorded(record)
    assert seeds == layers.Seeds(tuple(record.seeds["visible"]), tuple(record.seeds["holdout"]))

    again, source, _ = run(target=Target(wrong_on=wrong), seeds=seeds)
    assert again.to_json() == first.to_json()
    assert again.evidence is not None and again.evidence["seed"] == wrong and again.outcome == verdict.FAILED

    other, _, _ = run(target=Target(wrong_on=wrong), seeds=layers.seeds_for("another snapshot:Db.s.vT"))
    assert other.inputs != first.inputs                           # other seeds, other inputs: the record is what decides


# ---------------------------------------------------------------- the environment a verdict ran in

def test_the_verdict_records_the_environment_each_runner_ran_in():
    v, _, _ = run()
    assert v.environment == {**SOURCE_ENVIRONMENT, **TARGET_ENVIRONMENT}
    assert "environment" not in v.definition                      # where it ran is not the test definition


def again_with(record, **changes):
    import dataclasses

    return dataclasses.replace(record, **changes)


def test_a_rerun_in_the_same_environment_with_the_same_result_says_so():
    record = run()[0]
    found = verdict.compare_rerun(record, again_with(record))
    assert found.differences == () and not found.outcome_changed and found.identical_environment


def test_a_rerun_names_every_version_that_differs_from_the_record():
    record = run()[0]
    current = {**record.environment, "spark": "4.0.1", "sql_server_version": "16.0.2"}
    found = verdict.compare_rerun(record, again_with(record, environment=current))
    assert found.differences == ({"component": "spark", "recorded": "4.0.0", "current": "4.0.1"},
                                 {"component": "sql_server_version", "recorded": "16.0.1", "current": "16.0.2"})
    assert not found.outcome_changed and "spark 4.0.0 -> 4.0.1" in found.statement


def test_a_different_outcome_says_whether_the_environment_differed():
    record = run()[0]
    failed = run(target=Target(wrong_on=layers.seeds_for("snapshot-1:Db.s.vT").visible[0]))[0]
    found = verdict.compare_rerun(record, again_with(failed, environment={**record.environment, "delta": "4.0.1"}))
    assert found.outcome_changed and not found.identical_environment
    assert "the environment differed" in found.statement and "delta 4.0.0 -> 4.0.1" in found.statement


def test_a_different_outcome_in_an_identical_environment_is_a_defect_raised_loudly():
    record = run()[0]
    failed = run(target=Target(wrong_on=layers.seeds_for("snapshot-1:Db.s.vT").visible[0]))[0]
    with pytest.raises(verdict.RerunDefect, match="identical environment"):
        verdict.compare_rerun(record, failed)


def test_an_environment_with_a_version_unknown_is_never_called_identical():
    record = again_with(run()[0], environment={**SOURCE_ENVIRONMENT, **TARGET_ENVIRONMENT, "sql_server_image": None})
    failed = run(target=Target(wrong_on=layers.seeds_for("snapshot-1:Db.s.vT").visible[0]))[0]
    found = verdict.compare_rerun(record, again_with(failed, environment=record.environment))
    assert found.outcome_changed and not found.identical_environment and found.unknown == ("sql_server_image",)
    assert "not known" in found.statement


def test_a_run_for_information_that_opened_nothing_is_not_said_to_have_run():
    def unbuilt():
        raise layers.NotBuilt("This is not built.", ("#999",))

    made = subject(procedure=True, dependencies={"Db.s.uspCallee": "Not reconciled"},
                   layers_passed=frozenset({"Db.s.uspCallee"}))
    v = layers.verify(made, open_source=never_opened, open_target=unbuilt, same_type=same_type,
                      seeds=layers.seeds_for("nothing"), catalogue_versions=VERSIONS)
    assert v.outcome == "Blocked by a dependency" and v.ran_on == {}, v.to_json()
    assert "was run" not in v.reason and "This is not built." in v.reason, v.reason
    assert "information only" in v.reason and "counts for nothing" in v.reason, v.reason
