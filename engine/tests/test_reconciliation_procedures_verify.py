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


class FailingOnEmpty:
    """A side that raises error `number` on empty tables only, and gives its result sets on every other input."""

    def __init__(self, wrapped, number, severity=16):
        self.wrapped, self.number, self.severity = wrapped, number, severity
        self.where, self.environment, self.accept = wrapped.where, wrapped.environment, getattr(wrapped, "accept", None)

    def observe(self, test_input):
        if rows_of(test_input):
            return self.wrapped.observe(test_input)
        return Observation(error=Failure(self.number, self.severity, 1, f"raised on empty tables: {self.number}"))

    def close(self):
        self.wrapped.close()


@pytest.mark.parametrize("number", [515, 2627])
def test_c5_an_error_on_empty_tables_that_the_original_raises_too_passes_the_static_check(number):
    v = run(FailingOnEmpty(SourceSets([FIRST]), number), FailingOnEmpty(TargetSets([FIRST]), number), procedure=True)
    assert statuses(v) == PASSING, v.to_json()


@pytest.mark.parametrize("original, generated", [
    (None, 515),                    # the original raises nothing
    (2627, 515),
    (2627, None),                   # the generated code's error has no number in the mapping
], ids=["only-the-generated-code", "another-number", "no-number"])
def test_c5_an_error_on_empty_tables_that_the_original_does_not_raise_fails_the_static_check(original, generated):
    source = SourceSets([FIRST]) if original is None else FailingOnEmpty(SourceSets([FIRST]), original)
    v = run(source, FailingOnEmpty(TargetSets([FIRST]), generated), procedure=True)
    assert statuses(v)[:2] == ["passed", "failed"] and v.outcome == verdict.FAILED, v.to_json()
    assert v.evidence is not None and v.evidence["layer"] == 2


def test_c5_an_error_on_empty_tables_of_another_severity_fails_the_static_check():
    v = run(FailingOnEmpty(SourceSets([FIRST]), 515), FailingOnEmpty(TargetSets([FIRST]), 515, severity=14),
            procedure=True)
    assert statuses(v)[:2] == ["passed", "failed"] and v.outcome == verdict.FAILED, v.to_json()


CARRIED_ON = "after an error the original carried on from"
WRITTEN = "Db.s.T"


class Writing:
    """A side that writes `value` to the table, and raises error `number` on the inputs of `seeds` (None: on all)."""

    def __init__(self, wrapped, type_, value, number, seeds=None):
        self.wrapped, self.type_, self.value, self.number, self.seeds = wrapped, type_, value, number, seeds
        self.where, self.environment, self.accept = wrapped.where, wrapped.environment, getattr(wrapped, "accept", None)

    def observe(self, test_input):
        if not rows_of(test_input):
            return Observation()
        raises = self.number is not None and (self.seeds is None or test_input.seed in self.seeds)
        value = self.value if raises or self.number is None else "0"
        state = ResultSet(tuple(Column(c, self.type_) for c in FIRST), (("1", value),))
        error = Failure(self.number, 16, 1, f"error {self.number}") if raises else None
        return Observation(error=error, after_state={WRITTEN: state})

    def close(self):
        self.wrapped.close()


def run_writing(carries_on, original, generated, seeds=None):
    """`original` and `generated` are each (the value written, the error raised); the two sides write different values."""
    return run(Writing(SourceSets([FIRST]), SOURCE_TYPE, original[0], original[1], seeds),
               Writing(TargetSets([FIRST]), TARGET_TYPE, generated[0], generated[1], seeds),
               procedure=True, carries_on=frozenset(carries_on))


def test_c5_only_the_error_is_compared_where_the_original_carried_on_and_the_reason_says_so():
    v = run_writing({547, 2627}, ("7", 2627), ("8", 2627))
    assert statuses(v) == PASSING, v.to_json()
    assert any("only the error was compared" in text for text in notes_of(v)), notes_of(v)
    assert CARRIED_ON in v.reason[v.reason.index("Not checked"):], v.reason


def test_c5_one_hold_out_input_compared_by_its_error_alone_is_enough_for_the_reason_to_say_so():
    v = run_writing({8134}, ("7", 8134), ("8", 8134), seeds={layers.seeds_for("procedure").holdout[1]})
    assert statuses(v) == PASSING, v.to_json()
    assert CARRIED_ON in v.reason[v.reason.index("Not checked"):], v.reason


@pytest.mark.parametrize("carries_on, original, generated, differs", [
    ({547, 2627}, ("7", 245), ("8", 245), [WRITTEN]),       # an error that ended the original
    ((), ("7", 2627), ("8", 2627), [WRITTEN]),              # a procedure that handles errors
    ({2627}, ("7", None), ("8", None), [WRITTEN]),          # no error at all
], ids=["another-error", "none", "no-error"])
def test_c5_every_other_error_has_the_after_state_compared(carries_on, original, generated, differs):
    v = run_writing(carries_on, original, generated)
    assert statuses(v)[:4] == ["passed", "passed", "not built", "failed"], v.to_json()
    assert v.evidence is not None and sorted({d["where"] for d in v.evidence["differences"]}) == differs


def test_c5_where_the_original_carried_on_another_error_still_fails():
    v = run_writing({547, 2627}, ("7", 2627), ("8", 547))
    assert statuses(v)[3] == "failed" and v.evidence is not None, v.to_json()
    assert [d["what"] for d in v.evidence["differences"]] == ["error"]


def test_c5_the_reason_names_no_error_carried_on_from_when_every_input_was_compared_whole():
    v = run_writing({2627}, ("7", 245), ("7", 245))
    assert statuses(v) == PASSING, v.to_json()
    assert "Not checked" in v.reason and CARRIED_ON not in v.reason
