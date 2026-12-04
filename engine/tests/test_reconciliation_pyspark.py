"""The PySpark target's runner for reconciliation (spec "Reconciliation", Running both sides): each verification has its
own Spark session and warehouse directory, in a process of its own, with Delta tables named as Unity Catalog names them
(ADR 0028) and reloaded for each input, rows shuffled across several partitions by the seed. It calls the delivered entry
point and observes; it compares nothing."""
import os
import pathlib
import textwrap

import pytest

from conftest import RUN
from migrt.core.testing.inputs import TableRows, TestInput
from migrt.targets.pyspark import reconciliation

pytestmark = pytest.mark.slow

COLUMNS = (("Id", "int", False), ("Name", "string", True), ("Price", "decimal(19,4)", True),
           ("At", "timestamp_ntz", True), ("Flag", "boolean", True), ("Day", "date", True), ("Level", "smallint", True))
TABLE = reconciliation.TargetTable("Db.s.T", ("db", "s", "t odd"), COLUMNS)
ROWS = (("1", "Ann", "1.5000", "2020-01-01T10:00:00.010", "true", "2020-02-29", "255"),
        ("2", "Bo ", None, None, "false", None, "0"),
        ("3", None, "-7.0100", "1999-12-31T23:59:59.990", None, "1900-01-01", None))

MODULE = '''
from pyspark.sql import DataFrame
from pyspark.sql import functions as F


def vT(ss) -> DataFrame:
    spark = ss.spark
    spark.conf.set("spark.sql.ansi.enabled", "true")
    t = spark.read.table("`db`.`s`.`t odd`").alias("t")
    if t.filter(F.col("t.Id") < 0).count():
        raise RuntimeError("a negative id")
    return t.select(*[F.col(f"t.{c}").alias(c) for c in t.columns])


def vFiles(ss) -> DataFrame:
    return ss.spark.sql("DESCRIBE DETAIL `db`.`s`.`t odd`").select(F.col("numFiles").alias("files"))
'''


def project(tmp_path: pathlib.Path) -> pathlib.Path:
    root = tmp_path / "project"
    folder = root / "generated" / "Db" / "s" / "views"
    folder.mkdir(parents=True)
    for package in (root / "generated", root / "generated" / "Db", root / "generated" / "Db" / "s", folder):
        (package / "__init__.py").write_text("", encoding="utf-8")
    (folder / "vT.py").write_text(textwrap.dedent(MODULE), encoding="utf-8")
    return root


def an_input(seed: int, rows=ROWS) -> TestInput:
    return TestInput(seed, "visible", {"Db.s.T": TableRows(tuple(c for c, _, _ in COLUMNS), rows)})


@pytest.fixture(scope="module")
def runner(tmp_path_factory):
    made = reconciliation.Runner(project(tmp_path_factory.mktemp("one")), "generated.Db.s.views.vT", "vT", [TABLE],
                                 label=RUN)
    yield made
    made.close()


def test_the_entry_point_runs_on_the_input_and_its_result_is_observed_in_canonical_text(runner):
    seen = runner.observe(an_input(1))
    assert seen.error is None
    [result] = seen.result_sets
    assert [(c.name, c.type) for c in result.columns] == [(n, {"spark": t}) for n, t, _ in COLUMNS]
    assert sorted(result.rows) == sorted([
        ("1", "Ann", "1.5000", "2020-01-01T10:00:00.010000", "true", "2020-02-29", "255"),
        ("2", "Bo ", None, None, "false", None, "0"),
        ("3", None, "-7.0100", "1999-12-31T23:59:59.990000", None, "1900-01-01", None)])


def test_tables_are_reloaded_for_each_input(runner):
    runner.observe(an_input(1))
    [result] = runner.observe(an_input(2, ROWS[:1])).result_sets
    assert [r[0] for r in result.rows] == ["1"]
    [result] = runner.observe(an_input(3, ())).result_sets
    assert result.rows == ()


def test_an_error_the_entry_point_raises_is_part_of_the_observation(runner):
    seen = runner.observe(an_input(4, (("-1",) + (None,) * 6,)))
    assert seen.result_sets == () and seen.error is not None and "a negative id" in seen.error.text
    assert runner.observe(an_input(1)).error is None        # and the runner goes on


def test_each_verification_has_its_own_session_and_warehouse_and_rows_land_in_several_files(runner, tmp_path):
    other = reconciliation.Runner(project(tmp_path), "generated.Db.s.views.vT", "vFiles", [TABLE], label=RUN)
    try:
        assert other.warehouse != runner.warehouse
        many = tuple((str(i), f"n{i}", None, None, None, None, None) for i in range(1, 51))
        [files] = other.observe(an_input(9, many)).result_sets
        assert int(str(files.rows[0][0])) > 1
        [mine] = runner.observe(an_input(2, ROWS[:1])).result_sets          # the other's rows are not here
        assert [r[0] for r in mine.rows] == ["1"]
    finally:
        other.close()
    assert not os.path.exists(other.warehouse)


def test_a_result_the_runner_cannot_observe_is_a_runner_failure_not_an_error_of_the_code(tmp_path):
    root = project(tmp_path)
    module = root / "generated" / "Db" / "s" / "views" / "vT.py"
    module.write_text(module.read_text(encoding="utf-8") + "\n\ndef vCount(ss):\n    return 3\n", encoding="utf-8")
    other = reconciliation.Runner(root, "generated.Db.s.views.vT", "vCount", [TABLE], label=RUN)
    try:
        with pytest.raises(reconciliation.RunnerFailed, match="DataFrames only"):
            other.observe(an_input(1))
    finally:
        other.close()
