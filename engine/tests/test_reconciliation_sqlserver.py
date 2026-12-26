"""The SQL Server source's runner for reconciliation (spec "Reconciliation", Running both sides): each verification gets
its own scratch database built from the catalog, reverted to a database snapshot before each input; the runner uses
SqlClient with errors delivered as messages, and cross-checks the rows it read against Extended Events' per-statement row
counts. It observes and compares nothing."""
import dataclasses
import os

import pytest

from conftest import RUN, sa_connection
from migrt.core.catalog import Fact, Snapshot
from lowering_helpers import synthetic_module
from migrt.core.testing import generator, layers
from migrt.sources.sqlserver import reconciliation, shapes

pytestmark = pytest.mark.slow

VIEW = "AdventureWorks2022.Production.vProductAndDescription"
TABLES = {f"AdventureWorks2022.Production.{t}" for t in (
    "Product", "ProductModel", "ProductModelProductDescriptionCulture", "ProductDescription", "Culture",
    "ProductSubcategory", "ProductCategory", "UnitMeasure")}


def sandbox() -> shapes.SandboxAddress:
    return shapes.SandboxAddress(os.environ.get("MSSQL_HOST", "sqlserver"), 1433, "sa", os.environ["MSSQL_SA_PASSWORD"],
                                 label=RUN)


def databases_of_this_run() -> set[str]:
    with sa_connection() as master:
        return {r["name"] for r in master.query("SELECT name FROM sys.databases WHERE name LIKE @p",
                                                {"p": f"{reconciliation.SCRATCH_PREFIX}{RUN}[_]%"})}


@pytest.fixture(scope="module")
def runner(corpus_snapshot):
    made = reconciliation.Runner(sandbox(), corpus_snapshot, VIEW)
    yield made
    made.close()


def test_the_slice_is_the_tables_the_view_reads_closed_over_foreign_keys(corpus_snapshot):
    found = reconciliation.slice_of(corpus_snapshot, VIEW)
    assert {t.identity for t in found.tables} == TABLES
    product = found.table("AdventureWorks2022.Production.Product")
    assert product is not None
    assert product.column("ProductID").identity == (1, 1)
    assert product.column("ListPrice").type.name == "money"
    assert ("ProductNumber",) in product.keys and ("ProductID",) in product.keys
    checks = {c.name: set(c.columns) for c in product.checks}
    assert checks["CK_Product_SellEndDate"] == {"SellEndDate", "SellStartDate"}
    assert checks["CK_Product_ListPrice"] == {"ListPrice"}
    culture = found.table("AdventureWorks2022.Production.ProductModelProductDescriptionCulture")
    assert culture is not None and {fk.references for fk in culture.foreign_keys} == {
        "AdventureWorks2022.Production.ProductModel", "AdventureWorks2022.Production.ProductDescription",
        "AdventureWorks2022.Production.Culture"}


def test_the_shape_is_the_views_described_columns_as_vocabulary_types(corpus_snapshot):
    shape = reconciliation.shape_of(corpus_snapshot, VIEW)
    assert shape is not None
    assert [c.name for c in shape] == ["ProductID", "Name", "ProductModel", "CultureID", "Description"]
    assert shape[0].type["vocabulary"]["name"] == "integer"
    assert shape[3].type["vocabulary"] == {**shape[3].type["vocabulary"], "name": "string", "fixed": True, "length": 6}


def test_each_verification_has_its_own_scratch_database_dropped_with_it(corpus_snapshot, runner):
    other = reconciliation.Runner(sandbox(), corpus_snapshot, VIEW)
    try:
        assert runner.database != other.database
        assert {runner.database, other.database} <= databases_of_this_run()
    finally:
        other.close()
    assert other.database not in databases_of_this_run()
    with sa_connection() as master:
        left = master.query("SELECT name FROM sys.databases WHERE source_database_id IS NOT NULL AND name LIKE @p",
                            {"p": f"%{other.database}%"})
    assert left == []                                      # its database snapshot is gone too


def test_the_scratch_database_enforces_the_catalogs_check_constraints_for_the_generator(runner):
    made = generator.generate(runner.tables, seed=1, role="visible", accept=runner.accept)
    [product] = [dict(zip(t.columns, r)) for name, t in made.input.tables.items() if name.endswith(".Product")
                 for r in t.rows[:1]]
    bad = {**product, "ListPrice": "-1.0000", "SafetyStockLevel": "0"}
    verdicts = runner.accept("AdventureWorks2022.Production.Product", [product, bad])
    assert verdicts[0] == set()
    assert verdicts[1] == {"CK_Product_ListPrice", "CK_Product_SafetyStockLevel"}


def test_an_input_is_loaded_into_a_reverted_database_and_the_view_observed(runner):
    first = generator.generate(runner.tables, seed=1, role="visible", accept=runner.accept).input
    second = generator.generate(runner.tables, seed=2, role="visible", accept=runner.accept).input

    seen = runner.observe(first)
    [result] = seen.result_sets
    assert [c.name for c in result.columns] == ["ProductID", "Name", "ProductModel", "CultureID", "Description"]
    assert result.columns[0].type["vocabulary"]["name"] == "integer"
    assert result.rows and seen.error is None
    assert seen.row_counts == (len(result.rows),)          # Extended Events counted what the client read
    culture_ids = {r[3] for r in result.rows}
    assert all(c is not None and len(c) == 6 for c in culture_ids)   # nchar(6), padded by SQL Server

    assert runner.observe(second) != seen                  # only the second input's rows: the database was reverted
    assert runner.observe(first) == seen                   # and the first again, loading into a clean database


def test_the_client_and_extended_events_must_agree_on_row_counts():
    reconciliation.check_row_counts([3, 0], [3, 0])
    with pytest.raises(layers.ClientDisagrees, match="Extended Events"):
        reconciliation.check_row_counts([3], [2])
    with pytest.raises(layers.ClientDisagrees, match="Extended Events"):
        reconciliation.check_row_counts([3], [])


def test_sqlclient_delivers_errors_as_messages_and_keeps_the_results_around_them():
    with sa_connection() as conn:
        found = conn.execute("SELECT 1 AS a; SELECT 1/0 AS b; PRINT 'hello'; SELECT 2 AS c;")
    assert [names for names, _ in found.result_sets] == [["a"], ["b"], ["c"]]
    assert found.result_sets[2][1] == [(2,)]                # positional: a result set may repeat a name
    assert [(e.number, e.severity) for e in found.errors] == [(8134, 16)]
    assert found.messages == ["hello"]


def with_writer(snapshot, table) -> tuple[Snapshot, str]:
    """The snapshot with a procedure that deletes from `table`, and that procedure."""
    database, schema, name = table.split(".")
    reader, identity = synthetic_module(snapshot, f"CREATE PROCEDURE {schema}.uspWrite AS DELETE FROM {schema}.{name};",
                                        kind="procedure", database=database, schema=schema, name="uspWrite")
    made = reader.snapshot.get(identity)
    wrote = Fact("skeleton", "references", [{"name": [schema, name], "resolved": table, "write": True}],
                 made.facts[0].provenance)
    return Snapshot.of(snapshot.source, [dataclasses.replace(o, facts=o.facts + (wrote,)) if o.identity == identity else o
                                         for o in reader.snapshot.objects]), identity


def assert_refused_to_the_writer_only(snapshot, table, why):
    changed, writer = with_writer(snapshot, table)
    before = databases_of_this_run()
    with pytest.raises(layers.NotReconcilableLocally, match=why):
        reconciliation.Runner(sandbox(), changed, writer)
    assert databases_of_this_run() == before                # it refused before building anything
    reconciliation.Runner(sandbox(), changed, VIEW).close()         # what only reads the table runs


def test_a_table_whose_foreign_key_leaves_the_extraction_is_not_reconcilable_locally_for_a_writer(corpus_snapshot):
    product = corpus_snapshot.get("AdventureWorks2022.Production.Product")
    fks = [{**fk, "references": "AdventureWorks2022.Elsewhere.Missing"} if fk["name"].endswith("ProductModelID") else fk
           for fk in product.fact("foreign_keys").value]
    changed = dataclasses.replace(product, facts=tuple(
        Fact(f.area, f.name, fks, f.provenance) if f.name == "foreign_keys" else f for f in product.facts))
    snapshot = Snapshot.of(corpus_snapshot.source, [changed if o.identity == product.identity else o
                                                    for o in corpus_snapshot.objects])
    assert_refused_to_the_writer_only(snapshot, product.identity, "AdventureWorks2022.Elsewhere.Missing")


def test_a_table_folder_extraction_could_not_recreate_faithfully_is_not_reconcilable_locally_for_a_writer(
        corpus_snapshot):
    culture = corpus_snapshot.get("AdventureWorks2022.Production.Culture")
    marked = dataclasses.replace(culture, facts=culture.facts + (
        Fact("skeleton", "recreatable", False, culture.fact("columns").provenance),))
    snapshot = Snapshot.of(corpus_snapshot.source, [marked if o.identity == culture.identity else o
                                                    for o in corpus_snapshot.objects])
    assert_refused_to_the_writer_only(snapshot, culture.identity, "Culture cannot be recreated faithfully")
