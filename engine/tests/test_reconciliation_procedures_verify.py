"""The static check for a procedure compares the first result set only, the one the original's description covers.
The runners are stand-ins at the system boundary. Needs no server."""
import pytest

from migrt.core.testing import layers, verdict
from migrt.core.testing.observation import Column, Failure, Observation, ResultSet

from test_reconciliation_verify import (SHAPE, SOURCE_TYPE, TARGET_TYPE, VERSIONS, Source, Target, rows_of,
                                        same_type, subject)

FIRST = ("Id", "Qty")


def sets(columns_of_each, type_, rows):
    return tuple(ResultSet(tuple(Column(c, type_) for c in columns), tuple(tuple(r[:len(columns)]) for r in rows))
                 for columns in columns_of_each)


class SourceSets(Source):
    def __init__(self, full):
        super().__init__()
        self.full = full

    def observe(self, test_input):
        self.observed.append(test_input)
        return Observation(result_sets=sets(self.full, SOURCE_TYPE, rows_of(test_input)))


class TargetSets(Target):
    def __init__(self, full, empty=None):
        super().__init__()
        self.full, self.empty = full, full if empty is None else empty

    def observe(self, test_input):
        self.observed.append(test_input)
        rows = rows_of(test_input)
        return Observation(result_sets=sets(self.full if rows else self.empty, TARGET_TYPE, rows))


def run(source, target, **subject_changes):
    return layers.verify(subject(**subject_changes), open_source=lambda: source, open_target=lambda: target,
                         same_type=same_type, seeds=layers.seeds_for("procedure"), catalogue_versions=VERSIONS)


def statuses(v):
    return [layer.status for layer in v.layers]


PASSING = ["passed", "passed", "not built", "passed", "passed", "not built"]


@pytest.mark.parametrize("full", [[FIRST, ("Qty",)], [FIRST, ("Qty",), FIRST]], ids=["two", "three"])
def test_c7_further_result_sets_of_a_procedure_do_not_fail_the_static_check(full):
    v = run(SourceSets(full), TargetSets(full), procedure=True)
    assert statuses(v) == PASSING, v.to_json()
    assert v.outcome == verdict.NOT_RECONCILED


@pytest.mark.parametrize("first", [("Id", "Quantity"), ("Id",), ("Qty", "Id")], ids=["renamed", "one-fewer", "swapped"])
def test_c7_the_first_result_set_of_a_procedure_is_still_compared(first):
    v = run(SourceSets([FIRST]), TargetSets([first, FIRST]), procedure=True)
    assert statuses(v)[:2] == ["passed", "failed"] and v.outcome == verdict.FAILED
    assert v.evidence is not None and v.evidence["layer"] == 2


@pytest.mark.parametrize("shape, full, empty", [
    (SHAPE, [FIRST], []),            # the generated code gives no result set on empty tables
    ((), [FIRST], [FIRST]),          # the original's description has no columns
    ((), [FIRST], []),
], ids=["none-on-empty-tables", "no-described-columns", "neither"])
def test_c7_with_nothing_to_compare_the_static_check_passes_and_says_so(shape, full, empty):
    v = run(SourceSets(full), TargetSets(full, empty), procedure=True, shape=shape)
    assert statuses(v) == PASSING, v.to_json()
    notes = " ".join(n["text"] for n in v.layers[1].notes)
    assert "compar" in notes and "#" not in notes


def test_c7_the_later_result_sets_are_still_compared_by_reconciliation():
    v = run(SourceSets([FIRST, FIRST]), TargetSets([FIRST, ("Id",)], empty=[FIRST]), procedure=True)
    assert statuses(v)[:4] == ["passed", "passed", "not built", "failed"]
    assert v.evidence is not None and {d["where"] for d in v.evidence["differences"]} == {"result set 2"}


def test_c7_an_artefact_that_is_no_procedure_still_has_every_result_set_compared():
    v = run(SourceSets([FIRST]), TargetSets([FIRST, FIRST]))
    assert statuses(v)[:2] == ["passed", "failed"]


def notes_of(v):
    return [n["text"] for n in v.notes]


def test_c7_later_result_sets_whose_shape_nothing_describes_are_noted():
    full = [FIRST, ("Qty",)]
    v = run(SourceSets(full), TargetSets(full), procedure=True)
    assert any("first result set" in n["text"] for n in v.layers[1].notes), v.layers[1].notes
    assert run(SourceSets([FIRST]), TargetSets([FIRST]), procedure=True).layers[1].notes == ()


class Failing:
    """Each side raises the same error on every input with rows."""

    def __init__(self, wrapped, type_):
        self.wrapped, self.type_ = wrapped, type_
        self.where, self.environment = wrapped.where, wrapped.environment

    def accept(self, table, rows):
        return self.wrapped.accept(table, rows)

    def observe(self, test_input):
        if not rows_of(test_input):
            return Observation()
        return Observation(error=Failure(8134, 16, 1, "Divide by zero error encountered."))

    def close(self):
        pass


def test_an_error_of_the_original_leaves_the_failed_statements_row_count_noted_as_unchecked():
    v = run(Failing(SourceSets([FIRST]), SOURCE_TYPE), Failing(TargetSets([FIRST]), TARGET_TYPE), procedure=True)
    assert statuses(v) == PASSING, v.to_json()
    assert any("failed statement" in text for text in notes_of(v)), notes_of(v)
    clean = run(SourceSets([FIRST]), TargetSets([FIRST]), procedure=True)
    assert not any("failed statement" in text for text in notes_of(clean))


def test_the_errors_after_the_first_and_an_errors_state_are_named_as_not_checked():
    v = run(SourceSets([FIRST]), TargetSets([FIRST]), procedure=True)
    assert "errors after the first" in v.reason[v.reason.index("Not checked"):], v.reason
    assert any("errors after the first" in text and "state" in text for text in notes_of(v)), notes_of(v)
