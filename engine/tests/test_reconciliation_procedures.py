"""Reconciliation of a procedure that only reads: the corpus procedure and a small one of the tests' own run on both sides
and get a verdict; broken copies fail; what is not built yet is said to be waited for."""
import dataclasses
import os
import shutil

import pytest

import procedure_reconciliation_helpers as helpers
from conftest import RUN, sandbox_server

pytestmark = pytest.mark.slow

PROCEDURE = "WideWorldImporters.Integration.GetStockHoldingUpdates"
HOLDINGS = "WideWorldImporters.Warehouse.StockItemHoldings"
TABLE = "`WideWorldImporters`.`Warehouse`.`StockItemHoldings`"
READ = f'spark.read.table("{TABLE}").alias("sih")'
PASSING = [(1, "passed"), (2, "passed"), (3, "not built"), (4, "passed"), (5, "passed"), (6, "not built")]


def statuses(verdict):
    return [(layer.number, layer.status) for layer in verdict.layers]


@pytest.fixture(scope="module")
def engagement():
    from migrt import engine

    made = engine.Engagement(name=f"test_{RUN}_procedures", control_server_dsn=os.environ["MIGRT_CONTROL_DSN"])
    try:
        yield made
    finally:
        engine.delete_engagement_data(made)


@pytest.fixture(scope="module")
def database():
    with helpers.scratch():
        yield


@pytest.fixture(scope="module")
def corpus(engagement, tmp_path_factory):
    from migrt import engine

    return engine.reconcile(engagement, sandbox_server(databases=("WideWorldImporters",)), PROCEDURE,
                            tmp_path_factory.mktemp("holdings") / "out", helpers.sandbox())


@pytest.fixture(scope="module")
def own(engagement, database, tmp_path_factory):
    from migrt import engine

    return engine.reconcile(engagement, helpers.source(), helpers.name("uspOverview"),
                            tmp_path_factory.mktemp("overview") / "out", helpers.sandbox())


def test_c3_the_corpus_procedure_runs_on_both_sides_and_is_not_reconciled_only_for_the_layers_not_built(corpus):
    from migrt.core.testing import verdict as verdicts

    v = corpus.verdict
    assert statuses(v) == PASSING, v.to_json()
    assert v.outcome == verdicts.NOT_RECONCILED and v.artefact == PROCEDURE and v.manual_items == ()
    assert [t.identity for t in corpus.target_tables] == [HOLDINGS]
    assert len(v.inputs) == 8


def test_c3_the_verdict_names_what_was_not_checked(corpus):
    v = corpus.verdict
    gaps = [n["text"] for n in v.notes if n.get("waits_for") == ["#54"]]
    assert any(all(word in text for word in ("return value", "row counts", "row order", "messages"))
               for text in gaps), v.notes
    assert not any("output parameter" in text for text in gaps), v.notes
    assert "Not checked: return value, row counts, row order, messages, errors after the first." in v.reason
    assert "Not checked" in v.reason, v.reason
    unchecked = v.reason[v.reason.index("Not checked"):]
    for word in ("return value", "row counts", "row order"):
        assert word in unchecked, v.reason
    assert "#" not in v.reason and not any("#" in n["text"] for n in v.notes)


def test_c3_the_written_verdict_runs_again_and_is_the_same(corpus, engagement, tmp_path):
    from migrt import engine

    again = engine.rerun(engagement, corpus.verdict_path, tmp_path / "again", helpers.sandbox())
    assert again.verdict.to_json() == corpus.verdict.to_json()
    assert again.rerun is not None and again.rerun.identical_environment and not again.rerun.outcome_changed


def test_c3_a_procedure_of_other_tables_and_two_result_sets_passes_the_same_way(own):
    """It reads one table, whose foreign keys lead to a table with a required reference to itself: SQL Server takes the
    generated rows with every constraint in place."""
    v = own.verdict
    assert statuses(v) == PASSING, v.to_json()
    assert v.outcome == "Not reconciled" and "Not checked" in v.reason
    assert [t.identity for t in own.target_tables] == [helpers.name("Item")]


def verify_broken(found, engagement, tmp_path, identity, generated, old, new, subject=None):
    """Run the testing module on a copy of the delivered project with `old` replaced by `new` in the generated file."""
    project = tmp_path / "project"
    shutil.copytree(found.project, project)
    path = project / generated
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, text
    path.write_text(text.replace(old, new), encoding="utf-8")
    return verify_project(found, engagement, project, identity, subject)


def verify_project(found, engagement, project, identity, subject=None, wrap=lambda runner: runner):
    """Run the testing module on `project`, each runner wrapped by `wrap`."""
    from migrt import engine
    from migrt.core.testing import layers
    from migrt.sources.sqlserver import reconciliation as source_runner
    from migrt.targets.pyspark import reconciliation as target_runner

    snapshot = engine.read_snapshot(engagement, found.snapshot_id)
    subject = subject or layers.Subject(identity, snapshot.id, True, (), (), source_runner.shape_of(snapshot, identity),
                             source_runner.slice_of(snapshot, identity), procedure=True,
                             parameters=source_runner.parameters_of(snapshot, identity))
    return layers.verify(
        subject, open_source=lambda: wrap(source_runner.Runner(helpers.address(), snapshot, identity)),
        open_target=lambda: wrap(target_runner.Runner(project, found.module, found.function, found.target_tables,
                                                      settings=project / "settings.json",
                                                      parameters=found.target_parameters,
                                                      errors=project / "error-mapping.json", label=RUN)),
        same_type=target_runner.same_type, seeds=found.seeds,
        catalogue_versions=found.verdict.definition["tolerance_catalogue"])


def broken_corpus(corpus, engagement, tmp_path, old, new):
    v = verify_broken(corpus, engagement, tmp_path, PROCEDURE,
                      "generated/WideWorldImporters/Integration/procedures/GetStockHoldingUpdates.py", old, new)
    assert statuses(v)[:4] == [(1, "passed"), (2, "passed"), (3, "not built"), (4, "failed")], v.to_json()
    assert v.outcome == "Failed" and v.evidence is not None
    return v.evidence["differences"]


def rows_by_kind(differences, where="result set 1"):
    found = {"missing row": [], "extra row": []}
    for d in differences:
        assert d["where"] == where, differences
        found[d["what"]] += d["rows"]
    return found["missing row"], found["extra row"]


def test_c4_a_changed_value_fails_layer_4_naming_the_rows(corpus, engagement, tmp_path):
    column = 'F.col("sih.QuantityOnHand")'
    missing, extra = rows_by_kind(broken_corpus(corpus, engagement, tmp_path, column + '.alias',
                                                f'({column} - F.lit(1)).alias'))
    assert missing and sorted(extra) == sorted([[str(int(r[0]) - 1), *r[1:]] for r in missing])


def test_c4_a_changed_column_fails_layer_4_naming_the_rows(corpus, engagement, tmp_path):
    missing, extra = rows_by_kind(broken_corpus(
        corpus, engagement, tmp_path, 'F.col("sih.ReorderLevel")', 'F.col("sih.TargetStockLevel")'))
    assert missing and len(missing) == len(extra) and all(r[4] == r[5] for r in extra)


def test_c4_a_filter_the_original_does_not_have_fails_layer_4_naming_the_rows(corpus, engagement, tmp_path):
    missing, extra = rows_by_kind(broken_corpus(
        corpus, engagement, tmp_path, READ, READ + '.where(F.col("sih.QuantityOnHand") > 0)'))
    assert missing and extra == [] and all(int(r[0]) <= 0 for r in missing)


def test_c4_a_write_to_a_table_the_procedure_reads_fails_on_the_after_state(corpus, engagement, tmp_path):
    """The column written is not one the procedure returns: only the table itself can show the change."""
    differences = broken_corpus(
        corpus, engagement, tmp_path, "return_code = 0",
        f'spark.sql("UPDATE {TABLE} SET `LastEditedBy` = `LastEditedBy` - 1")\n        return_code = 0')
    assert differences and {d["where"] for d in differences} == {HOLDINGS}, differences


def test_c4_a_broken_second_result_set_fails_naming_it(own, engagement, tmp_path):
    identity = helpers.name("uspOverview")
    v = verify_broken(own, engagement, tmp_path, identity,
                      f"generated/{helpers.DATABASE}/s/procedures/uspOverview.py",
                      'F.col("i.Qty").alias("Amount")', '(F.col("i.Qty") - F.lit(1)).alias("Amount")')
    assert statuses(v)[3] == (4, "failed") and v.evidence is not None
    missing, extra = rows_by_kind(v.evidence["differences"], where="result set 2")
    assert missing and len(missing) == len(extra)


def reconciled_early(engagement, tmp_path, artefact, folders=()):
    from migrt import engine

    return engine.reconcile(engagement, helpers.source(), artefact, tmp_path / "out", helpers.sandbox(),
                            folders=folders)


@pytest.mark.parametrize("procedure, waits_for", [
    ("uspStamps", "#87"),            # reads a table with a datetimeoffset column
])
def test_c8_a_procedure_not_yet_reconcilable_says_what_it_waits_for(database, engagement, tmp_path, procedure, waits_for):
    found = reconciled_early(engagement, tmp_path, helpers.name(procedure))
    v = found.verdict
    assert v.outcome == "Not reconciled", v.to_json()
    assert [n for n in v.notes if n.get("waits_for") == [waits_for]], v.notes
    assert "#" not in v.reason and not any("#" in n["text"] for n in v.notes)
    assert not any(layer.status == "failed" for layer in v.layers) and found.verdict_path.exists()


@pytest.mark.parametrize("procedure", ["uspParameter", "uspOutput"])
def test_c1_a_procedure_with_a_parameter_passes_the_layers_that_are_built(database, engagement, tmp_path, procedure):
    v = reconciled_early(engagement, tmp_path, helpers.name(procedure)).verdict
    assert statuses(v) == PASSING, v.to_json()
    assert v.outcome == "Not reconciled"


def test_c1_a_caller_of_a_reconciled_procedure_is_run_and_compared(database, engagement, own, tmp_path):
    """Blocked until what it calls is "Reconciled"; then it runs as any procedure does."""
    from migrt import engine

    told = dataclasses.replace(own.verdict, outcome="Reconciled")
    v = engine.reconcile(engagement, helpers.source(), helpers.name("uspCaller"), tmp_path / "out", helpers.sandbox(),
                         dependencies=(told,)).verdict
    assert v.outcome == "Not reconciled", v.to_json()
    assert statuses(v) == PASSING, v.to_json()
    assert not [n for n in v.notes if n.get("waits_for") == ["#52"]], v.notes
    assert "#" not in v.reason and not any("#" in n["text"] for n in v.notes)


def test_c8_a_procedure_with_manual_work_stays_not_testable(database, engagement, tmp_path):
    v = reconciled_early(engagement, tmp_path, helpers.name("uspManual")).verdict
    assert v.outcome == "Not testable: contains manual work" and v.manual_items


def test_c8_a_trigger_and_a_batch_are_still_refused(database, engagement, tmp_path):
    from migrt import engine

    with pytest.raises(ValueError, match="trigger"):
        reconciled_early(engagement, tmp_path / "trigger", helpers.name("trAudit"))
    files = tmp_path / "files"
    files.mkdir()
    (files / "count.sql").write_text("SELECT COUNT(*) FROM s.Item;\n", encoding="utf-8")
    with pytest.raises(ValueError, match="batch"):
        reconciled_early(engagement, tmp_path / "batch", f"batch:{helpers.DATABASE}/count.sql",
                         folders=[engine.Folder(files, helpers.DATABASE)])


# Every kind of constraint a definition may leave unnamed; a server names each one, a folder cannot.
UNNAMED = [
    "CREATE SCHEMA s",
    """CREATE TABLE s.Keeper (Id int NOT NULL PRIMARY KEY, Code int NOT NULL UNIQUE,
        Qty int NOT NULL DEFAULT (0) CHECK (Qty > -2000000000))""",
    "CREATE TABLE s.Pet (Id int NOT NULL, KeeperId int NOT NULL REFERENCES s.Keeper (Id), PRIMARY KEY (Id, KeeperId))",
    "CREATE PROCEDURE s.uspPets AS SELECT p.Id, k.Code FROM s.Pet AS p JOIN s.Keeper AS k ON k.Id = p.KeeperId",
]


def test_constraints_a_folder_gives_no_name_are_recreated(engagement, tmp_path):
    from migrt import engine

    files = tmp_path / "files"
    files.mkdir()
    for i, batch in enumerate(UNNAMED):
        (files / f"{i:02d}.sql").write_text(batch + "\n", encoding="utf-8")
    settings = engine.FolderSettings({helpers.DATABASE: "SQL_Latin1_General_CP1_CI_AS"}, "UTC", "2022",
                                     {helpers.DATABASE: 160}, "us_english")
    v = engine.reconcile(engagement, None, helpers.name("uspPets"), tmp_path / "out", helpers.sandbox(),
                         folders=[engine.Folder(files, helpers.DATABASE)], settings=settings).verdict
    assert statuses(v) == PASSING, v.to_json()
