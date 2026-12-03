"""The testing module's comparison (spec "Reconciliation", Comparing): rows as multisets, column names exactly, types
through the type mapping (which the caller gives, since the core knows neither side), values in each column's canonical
text at the original's precision. Needs no server."""
from migrt.core.ir import VType
from migrt.core.testing import comparison
from migrt.core.testing.observation import Column, Failure, Observation, ResultSet

INT = {"vocabulary": VType.of("integer", bits=32, signed=True).to_json()}
NAME = {"vocabulary": VType.of("string", length=50, unit="utf16_units", fixed=False, collation="X", origin="column").to_json()}
STAMP = {"vocabulary": VType.of("local_timestamp", rounding="1/300 second").to_json()}
MONEY = {"vocabulary": VType.of("money", precision=19).to_json()}
SPARK = {"int": {"spark": "int"}, "name": {"spark": "string"}, "stamp": {"spark": "timestamp_ntz"},
         "money": {"spark": "decimal(19,4)"}}
EXPECTED_TYPES = {"Id": INT, "Name": NAME, "At": STAMP, "Price": MONEY}
ACTUAL_TYPES = {"Id": SPARK["int"], "Name": SPARK["name"], "At": SPARK["stamp"], "Price": SPARK["money"]}


def same_type(expected: dict, actual: dict) -> bool:
    """A stand-in for the type mapping the engine gives: vocabulary type name -> Spark type."""
    mapped = {"integer": "int", "string": "string", "local_timestamp": "timestamp_ntz", "money": "decimal(19,4)"}
    return mapped[expected["vocabulary"]["name"]] == actual["spark"]


def observation(rows, *, names=("Id", "Name", "At", "Price"), types=None, error=None) -> Observation:
    types = types or EXPECTED_TYPES
    columns = tuple(Column(n, t) for n, t in zip(names, types.values()))      # types in the order of the columns
    return Observation(result_sets=(ResultSet(columns, tuple(rows)),), error=error)


ROWS = [("1", "Ann", "2020-01-01T10:00:00.010", "1.5000"), ("2", "Bo", "2021-05-05T00:00:00.000", "2.0000"),
        ("3", None, None, None)]


def actual(rows, **kw) -> Observation:
    return observation(rows, types=ACTUAL_TYPES, **kw)


def test_the_same_rows_in_another_order_agree():
    assert comparison.compare(observation(ROWS), actual(list(reversed(ROWS))), same_type=same_type) == []


def test_a_missing_and_an_extra_row_are_differences_of_completeness():
    changed = ROWS[:2] + [("4", None, None, None)]
    found = comparison.compare(observation(ROWS), actual(changed), same_type=same_type)
    assert {d.what for d in found} == {"missing row", "extra row"}
    assert comparison.leading(found) == "Completeness"
    missing = next(d for d in found if d.what == "missing row")
    assert missing.rows == (("3", None, None, None),)


def test_a_row_given_too_often_is_a_difference_of_uniqueness():
    found = comparison.compare(observation(ROWS), actual(ROWS + [ROWS[0]]), same_type=same_type)
    assert [(d.dimension, d.what) for d in found] == [("Uniqueness", "duplicate row")]


def test_column_names_are_compared_exactly_and_types_through_the_mapping():
    renamed = actual(ROWS, names=("Id", "name", "At", "Price"), )
    found = comparison.compare(observation(ROWS), renamed, same_type=same_type)
    assert [(d.dimension, d.what) for d in found] == [("Validity", "column name")]

    retyped = observation(ROWS, types={**ACTUAL_TYPES, "Id": {"spark": "bigint"}})
    found = comparison.compare(observation(ROWS), retyped, same_type=same_type)
    assert [(d.dimension, d.what) for d in found] == [("Validity", "column type")]


def test_values_are_compared_at_the_originals_precision_and_scale_but_strings_exactly():
    sql_server = observation([("1", "Ann", "2020-01-01T10:00:00.0100000", "1.5")])
    spark = actual([("1", "Ann", "2020-01-01T10:00:00.010000", "1.5000")])
    assert comparison.compare(sql_server, spark, same_type=same_type) == []

    padded = actual([("1", "Ann ", "2020-01-01T10:00:00.010000", "1.5000")])
    assert [d.what for d in comparison.compare(sql_server, padded, same_type=same_type)] == ["missing row", "extra row"]


def test_an_error_on_one_side_only_is_a_difference_of_validity():
    failed = Observation(error=Failure(None, None, None, "AnalysisException: [UNRESOLVED_COLUMN]"))
    found = comparison.compare(observation(ROWS), failed, same_type=same_type)
    assert [(d.dimension, d.what) for d in found] == [("Validity", "error"), ("Completeness", "result sets")]
    assert comparison.leading(found) == "Completeness"          # the first dimension hit, in the spec's order

    same = Failure(8134, 16, 1, "Divide by zero error encountered.")
    other_text = Failure(8134, 16, 1, "a stand-in text")
    assert comparison.compare(Observation(error=same), Observation(error=other_text), same_type=same_type) == []


def test_a_different_number_of_result_sets_is_a_difference_of_completeness():
    found = comparison.compare(observation(ROWS), Observation(), same_type=same_type)
    assert [(d.dimension, d.what) for d in found] == [("Completeness", "result sets")]


def test_an_observation_round_trips_through_json():
    seen = Observation(result_sets=observation(ROWS).result_sets, error=Failure(547, 16, 0, "conflict"),
                       messages=("hello",), row_counts=(3,))
    assert Observation.from_json(seen.to_json()) == seen


def test_a_wide_decimal_is_compared_without_losing_digits():
    wide = {"vocabulary": VType.of("decimal", precision=38, scale=10).to_json()}
    value = "1234567890123456789012345678.1234567890"
    expected = Observation(result_sets=(ResultSet((Column("D", wide),), ((value,),)),))
    actual = Observation(result_sets=(ResultSet((Column("D", {"spark": "decimal(38,10)"}),), ((value,),)),))
    assert comparison.compare(expected, actual, same_type=lambda e, a: True) == []


def test_digits_the_generated_side_has_beyond_the_originals_precision_are_a_difference_never_cut_off():
    sql_server = observation([("1", "Ann", "2020-01-01T10:00:00.0100000", "1.5")])
    rounded_away = actual([("1", "Ann", "2020-01-01T10:00:00.010500", "1.5000")])
    assert [d.what for d in comparison.compare(sql_server, rounded_away, same_type=same_type)] == [
        "missing row", "extra row"]
    finer = actual([("1", "Ann", "2020-01-01T10:00:00.010000", "1.50001")])
    assert [d.what for d in comparison.compare(sql_server, finer, same_type=same_type)] == ["missing row", "extra row"]
