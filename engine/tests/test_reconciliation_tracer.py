"""The reconciliation tracer (issue #51): one corpus view runs on SQL Server and on Spark over the same blind synthetic
data, and gets a verdict, through the engine's library interface. A conversion broken on purpose fails layer 4."""
import json
import os
import re
import shutil

import pytest

from conftest import RUN, sa_connection, sandbox_server

VIEW = "AdventureWorks2022.Production.vProductAndDescription"
GENERATED = "generated/AdventureWorks2022/Production/views/vProductAndDescription.py"


def sandbox():
    from migrt import engine

    return engine.Sandbox(os.environ.get("MSSQL_HOST", "sqlserver"), 1433, "sa", os.environ["MSSQL_SA_PASSWORD"],
                          label=RUN)


@pytest.fixture(scope="module")
def tracer_engagement():
    from migrt import engine

    engagement = engine.Engagement(name=f"test_{RUN}_tracer", control_server_dsn=os.environ["MIGRT_CONTROL_DSN"])
    try:
        yield engagement
    finally:
        engine.delete_engagement_data(engagement)


@pytest.fixture(scope="module")
def reconciled(tracer_engagement, tmp_path_factory):
    from migrt import engine

    return engine.reconcile(tracer_engagement, sandbox_server(databases=("AdventureWorks2022",)), VIEW,
                            tmp_path_factory.mktemp("tracer") / "out", sandbox())


def statuses(verdict):
    return [(layer.number, layer.status) for layer in verdict.layers]


def test_one_view_runs_on_both_sides_over_the_same_blind_data_and_gets_a_verdict(reconciled):
    from migrt.core.testing import verdict as verdicts
    from migrt.sources.sqlserver import differences as source
    from migrt.targets.pyspark import differences as target

    v = reconciled.verdict
    assert statuses(v) == [(1, "passed"), (2, "passed"), (3, "not built"), (4, "passed"), (5, "passed"),
                           (6, "not built")], v.to_json()
    assert v.outcome == verdicts.NOT_RECONCILED            # layers 3 and 6 are not built: nothing is Reconciled yet
    assert v.artefact == VIEW
    versions = {"differences_source": source.half().version, "differences_target": target.half().version}
    assert v.definition["tolerance_catalogue"] == versions
    assert v.fingerprint == verdicts.pinned_fingerprint(versions) and verdicts.is_valid(v, versions)
    assert len(v.seeds["visible"]) == 5 and len(v.seeds["holdout"]) == 3
    assert re.fullmatch(r"sandbox SQL Server 16\.0\.\d+\.\d+, a scratch database of its own: collation "
                        r"SQL_Latin1_General_CP1_CI_AS, compatibility level \d+", v.ran_on["source"]), v.ran_on
    assert v.ran_on["target"] == "local Spark 4.0.0 with Delta 4.0.0, a session and warehouse of its own"
    assert any("CatalogDescription" in n["text"] for n in v.notes)    # xml is NULL only, and the verdict says so
    assert json.loads(reconciled.verdict_path.read_text(encoding="utf-8")) == json.loads(v.to_json())
    assert v.snapshot == reconciled.snapshot_id and len(v.inputs) == 8


def test_the_verdict_leaves_no_scratch_database_behind(reconciled):
    from migrt.sources.sqlserver import reconciliation

    with sa_connection() as master:
        left = master.query("SELECT name FROM sys.databases WHERE name LIKE @p",
                            {"p": f"{reconciliation.SCRATCH_PREFIX}{RUN}[_]%"})
    assert left == []


def test_a_conversion_broken_on_purpose_fails_layer_4_and_says_where(reconciled, tmp_path, corpus_snapshot):
    """The product model's name swapped for the product's, a column of the same type, passes the code checks and the
    static check (same columns, same types), and is caught on the visible seeds. (An inner join made a left join is
    not: the next inner join drops the rows it adds, so that change is equivalent here.)"""
    from migrt.core.testing import layers, verdict as verdicts
    from migrt.sources.sqlserver import reconciliation as source_runner, shapes
    from migrt.targets.pyspark import reconciliation as target_runner

    project = tmp_path / "project"
    shutil.copytree(reconciled.project, project)
    generated = project / GENERATED
    text = generated.read_text(encoding="utf-8")
    model = 'F.col("pm.Name").alias("ProductModel")'
    assert text.count(model) == 1
    generated.write_text(text.replace(model, 'F.col("p.Name").alias("ProductModel")'), encoding="utf-8")

    tables = source_runner.slice_of(corpus_snapshot, VIEW)
    subject = layers.Subject(VIEW, corpus_snapshot.id, True, (), (), source_runner.shape_of(corpus_snapshot, VIEW),
                             tables)
    address = shapes.SandboxAddress(os.environ.get("MSSQL_HOST", "sqlserver"), 1433, "sa",
                                    os.environ["MSSQL_SA_PASSWORD"], label=RUN)
    v = layers.verify(
        subject, open_source=lambda: source_runner.Runner(address, corpus_snapshot, VIEW),
        open_target=lambda: target_runner.Runner(project, reconciled.module, reconciled.function, reconciled.target_tables,
                                                 settings=project / "settings.json",
                                                 errors=project / "error-mapping.json", label=RUN),
        same_type=target_runner.same_type, seeds=reconciled.seeds, catalogue_versions=reconciled.verdict.definition[
            "tolerance_catalogue"])
    assert statuses(v)[:4] == [(1, "passed"), (2, "passed"), (3, "not built"), (4, "failed")]
    assert v.outcome == verdicts.FAILED and v.evidence is not None
    assert v.evidence["dimension"] == "Completeness" and v.evidence["seed"] in reconciled.seeds.visible
    assert [d["what"] for d in v.evidence["differences"]] == ["missing row", "extra row"]


def test_a_verdict_is_run_again_from_its_own_record_and_gives_the_same_verdict(reconciled, tracer_engagement, tmp_path):
    """Its snapshot from the control database, its seeds from the record: the same eight inputs (by digest), the same
    observations compared, the same verdict."""
    from migrt import engine

    again = engine.rerun(tracer_engagement, reconciled.verdict_path, tmp_path / "again", sandbox())
    assert again.verdict.to_json() == reconciled.verdict.to_json()
    assert again.seeds == reconciled.seeds and again.snapshot_id == reconciled.snapshot_id


def test_a_record_reached_under_another_test_definition_is_not_run_again(reconciled, tracer_engagement, tmp_path):
    from migrt import engine

    record = json.loads(reconciled.verdict_path.read_text(encoding="utf-8"))
    record["fingerprint"] = "0" * 64
    stale = tmp_path / "stale.json"
    stale.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(engine.StaleVerdict, match="test definition"):
        engine.rerun(tracer_engagement, stale, tmp_path / "again", sandbox())
