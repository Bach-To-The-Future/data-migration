"""Fixtures for the engine's tests. They run in the sandbox tools container, against the
sandbox SQL Server (with the corpus built and the extractor login granted) and Postgres."""
import contextlib
import importlib.util
import os
import pathlib
import re
import sys
import uuid

import pytest

import membership_helpers

pytest_plugins = ["gate_plugin"]

# Sessions working in parallel share one sandbox SQL Server and one Postgres server
# (docs/agents/worktrees.md). Every scratch database, schema and engagement the tests create
# carries this run's suffix, so no run drops or reads another's. MIGRT_TEST_RUN fixes it, for
# a test that starts runs of its own. Each pytest-xdist worker is a process of its own with a
# suffix of its own; a fixed one would be shared by every worker, so a worker refuses it.
if os.environ.get("MIGRT_TEST_RUN") and os.environ.get("PYTEST_XDIST_WORKER"):
    raise RuntimeError("MIGRT_TEST_RUN fixes one run's suffix, and every pytest-xdist worker would share it: "
                       "unset it, or run without workers (-n 0)")
RUN = os.environ.get("MIGRT_TEST_RUN") or uuid.uuid4().hex[:8]
assert re.fullmatch(r"[0-9a-f]{1,16}", RUN), "MIGRT_TEST_RUN is hexadecimal"


@pytest.fixture
def engagement():
    """A fresh engagement with its own control database, dropped afterwards."""
    from migrt import engine

    eng = engine.Engagement(name=f"test_{RUN}_{uuid.uuid4().hex[:6]}", control_server_dsn=os.environ["MIGRT_CONTROL_DSN"])
    yield eng
    engine.delete_engagement_data(eng)


def sandbox_server(login="migration_extractor", password=None, databases=("RetailSample",)):
    from migrt import engine

    return engine.SqlServerSource(
        host=os.environ.get("MSSQL_HOST", "sqlserver"),
        port=1433,
        login=login,
        password=password if password is not None else os.environ["MIGRT_EXTRACTOR_PASSWORD"],
        databases=list(databases),
    )


@pytest.fixture
def extractor_server():
    return sandbox_server()


SCRATCH = f"MigrtExtractTest_{RUN}"
# A case-sensitive scratch database with what the corpus lacks: a synonym, a sequence, user
# types, an encrypted procedure, a disabled and an ordered trigger, a database trigger,
# likely secrets, a name Unity Catalog refuses and names differing only by case.
SCRATCH_BATCHES = [
    "CREATE SCHEMA s",
    "CREATE TYPE dbo.Code FROM nvarchar(10) NOT NULL",
    "CREATE TYPE s.Lines AS TABLE (Id int PRIMARY KEY, Qty int NOT NULL CHECK (Qty > 0))",
    "CREATE SEQUENCE s.Seq AS bigint START WITH 100 INCREMENT BY 5",
    """CREATE TABLE s.Parent (
        Id int IDENTITY(10, 2) CONSTRAINT PK_Parent PRIMARY KEY,
        Code dbo.Code NOT NULL CONSTRAINT UQ_Parent_Code UNIQUE,
        Note varchar(20) COLLATE Latin1_General_CI_AS NULL CONSTRAINT DF_Parent_Note DEFAULT ('none'),
        Twice AS (Id * 2) PERSISTED,
        CONSTRAINT CK_Parent_Note CHECK (Note <> 'bad'))""",
    """CREATE TABLE s.Child (
        Id int NOT NULL,
        ParentId int NOT NULL CONSTRAINT FK_Child_Parent REFERENCES s.Parent (Id) ON DELETE CASCADE,
        Email varchar(50) NULL)""",
    "CREATE UNIQUE INDEX UX_Child_Email ON s.Child (Email) INCLUDE (ParentId) WHERE Email IS NOT NULL",
    "CREATE TABLE s.[Order Lines] (Id int NOT NULL, Qty int NOT NULL)",
    "CREATE TABLE s.Totals (Id int NOT NULL)",
    "CREATE TABLE s.TOTALS (Id int NOT NULL)",
    "CREATE SYNONYM dbo.Parents FOR s.Parent",
    "CREATE SYNONYM dbo.Remote FOR OtherDb.dbo.Thing",
    "CREATE VIEW s.vParents AS SELECT p.Id, p.Twice FROM dbo.Parents AS p",
    "CREATE VIEW s.[v Order Lines] AS SELECT l.Id, l.Qty FROM [Order Lines] AS l",
    "CREATE VIEW s.vSecret AS\n-- Server=hq;User ID=loader;Password=Hunter2!;\nSELECT p.Id FROM s.Parent AS p",
    "CREATE FUNCTION s.fnDouble (@x int = 4) RETURNS int AS BEGIN RETURN @x * 2 END",
    "CREATE FUNCTION s.fnChildren (@parent int) RETURNS TABLE AS RETURN SELECT c.Id FROM s.Child AS c WHERE c.ParentId = @parent",
    """CREATE PROCEDURE s.uspAdd @code dbo.Code, @note varchar(20) = 'n/a', @id int OUTPUT AS
    BEGIN
        INSERT INTO s.Parent (Code, Note) VALUES (@code, @note);
        SET @id = SCOPE_IDENTITY();
        SELECT NEXT VALUE FOR s.Seq;
        EXEC s.uspLog;
    END""",
    "CREATE PROCEDURE s.uspCaller AS SELECT s.fnDouble(1) AS d, f.Id FROM s.fnChildren(1) AS f",
    "CREATE PROCEDURE s.uspLink AS EXEC sp_addlinkedsrvlogin 'hq', 'false', NULL, 'loader', 'Hunter2!'",
    "CREATE PROCEDURE s.uspHidden @p int = 1 WITH ENCRYPTION AS SELECT @p AS one",
    "CREATE TRIGGER s.trParentA ON s.Parent AFTER INSERT, UPDATE AS SET NOCOUNT ON",
    "CREATE TRIGGER s.trParentB ON s.Parent AFTER INSERT AS SET NOCOUNT ON",
    "EXEC sp_settriggerorder 's.trParentB', 'First', 'INSERT'",
    "CREATE TRIGGER s.trChild ON s.Child INSTEAD OF INSERT AS SELECT i.Id FROM inserted AS i",
    "DISABLE TRIGGER s.trChild ON s.Child",
    "CREATE TRIGGER trDdl ON DATABASE FOR CREATE_TABLE AS SET NOCOUNT ON",
    # Annex F's grant set, as the client's DBA would run it.
    "CREATE USER [migration_extractor] FOR LOGIN [migration_extractor]",
    "GRANT VIEW DEFINITION TO [migration_extractor]",
    "GRANT SELECT ON sys.sql_expression_dependencies TO [migration_extractor]",
]


def sa_connection(database="master"):
    from migrt.sources.sqlserver.connection import Connection

    return Connection(os.environ.get("MSSQL_HOST", "sqlserver"), 1433, "sa", os.environ["MSSQL_SA_PASSWORD"], database)


def _drop_scratch(conn):
    conn.query(f"IF DB_ID(N'{SCRATCH}') IS NOT NULL BEGIN ALTER DATABASE [{SCRATCH}] SET SINGLE_USER WITH ROLLBACK "
               f"IMMEDIATE; DROP DATABASE [{SCRATCH}]; END")


@pytest.fixture(scope="session")
def scratch_database():
    """The scratch database's name; created for the test session and dropped after it."""
    with sa_connection() as master:
        _drop_scratch(master)
        master.query(f"CREATE DATABASE [{SCRATCH}] COLLATE Latin1_General_CS_AS")
    with sa_connection(SCRATCH) as conn:
        for batch in SCRATCH_BATCHES:
            conn.query(batch)
    yield SCRATCH
    with sa_connection() as master:
        _drop_scratch(master)


CORPUS_DATABASES = ("RetailSample", "AdventureWorks2022", "WideWorldImporters")


@pytest.fixture(scope="session")
def corpus_snapshot():
    """The three corpus databases extracted live once for the session, with no control database."""
    from migrt.sources.sqlserver import extractor

    address = extractor.ServerAddress(os.environ.get("MSSQL_HOST", "sqlserver"), 1433, "migration_extractor",
                                      os.environ["MIGRT_EXTRACTOR_PASSWORD"])
    return extractor.extract(address, list(CORPUS_DATABASES))


# ---------------------------------------------------------------------- the support library's differential tests

SUPPORT_DATABASE = f"MigrtSupportTest_{RUN}"


@pytest.fixture(scope="session")
def spark(tmp_path_factory):
    """Local Spark with Delta, pinned by the toolbox image to Databricks Runtime 17.3 LTS."""
    from delta import configure_spark_with_delta_pip
    from pyspark import SparkContext
    from pyspark.sql import SparkSession

    # A session another test started has no Delta (the jars are chosen when the JVM starts), and getOrCreate would hand it
    # back: stop it and its JVM, and start this one afresh.
    if SparkContext._active_spark_context is not None:
        SparkContext._active_spark_context.stop()
    if SparkContext._gateway is not None:
        SparkContext._gateway.shutdown()
        SparkContext._gateway, SparkContext._jvm = None, None
    warehouse = tmp_path_factory.mktemp("warehouse")
    builder = (SparkSession.builder.master("local[2]").appName("migrt-support-tests")
               .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
               .config("spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog")
               .config("spark.sql.warehouse.dir", str(warehouse)).config("spark.driver.memory", "4g").config("spark.ui.enabled", "false").config("spark.ui.showConsoleProgress", "false")
               .config("spark.sql.shuffle.partitions", "2").config("spark.sql.ansi.enabled", "true")
               .config("spark.databricks.delta.retentionDurationCheck.enabled", "false"))
    session = configure_spark_with_delta_pip(builder).getOrCreate()
    session.sparkContext.setLogLevel("ERROR")
    yield session
    session.stop()


@contextlib.contextmanager
def _scratch_database(name):
    drop = (f"IF DB_ID(N'{name}') IS NOT NULL BEGIN ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
            f"DROP DATABASE [{name}]; END")
    with sa_connection() as master:
        master.query(drop)
        master.query(f"CREATE DATABASE [{name}] COLLATE SQL_Latin1_General_CP1_CI_AS")
    yield name
    with sa_connection() as master:
        master.query(drop)


@contextlib.contextmanager
def _duo_on(spark, database):
    from support_harness import Duo, Oracle

    oracle = Oracle(os.environ.get("MSSQL_HOST", "sqlserver"), 1433, "sa", os.environ["MSSQL_SA_PASSWORD"], database)
    d = Duo(spark, oracle, database)
    yield d
    d.close()
    oracle.close()


@pytest.fixture(scope="session")
def support_database():
    """A scratch SQL Server database for the support library's tests; created for the session and dropped after it."""
    with _scratch_database(SUPPORT_DATABASE) as name:
        yield name


@pytest.fixture
def duo(spark, support_database):
    """One scratch schema on SQL Server and in Spark, and a SQL Server session that stays open for the test."""
    with _duo_on(spark, support_database) as d:
        yield d


@pytest.fixture
def duo_in_a_new_database(spark):
    """`duo` in a database of its own, for a test that compares a database-wide counter with SQL Server's. `@@DBTS` is not
    consecutive: SQL Server skips some values (2048, for one), so how far it moves depends on how far the tests before
    have taken it. A new database starts at the same value every time, well short of one."""
    with _scratch_database(f"{SUPPORT_DATABASE}_new") as name, _duo_on(spark, name) as d:
        yield d


# No failing test prints anything about the release hold-out: a report that names a held-out artefact is withheld.
pytest_runtest_makereport = membership_helpers.pytest_runtest_makereport


# A test that reads a docs-only (fast-pathed) file would pass on a pull request that skips the full suite while the file
# changes under it: record every file the pytest process opens (it cannot see files other processes read), and fail the session if any is fast-pathed (tools/ci_paths.py).
_ROOT = pathlib.Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("ci_paths", _ROOT / "tools" / "ci_paths.py")
assert _spec is not None and _spec.loader is not None
ci_paths = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci_paths)
_OPENED: set[str] = set()


def _record_open(event, args):
    if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
        _OPENED.add(os.path.abspath(os.fsdecode(args[0])))


sys.addaudithook(_record_open)


_WORKER_READS: set[str] = set()


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    """On the pytest-xdist controller: a worker's fast-pathed reads, which its own session cannot fail the run for."""
    _WORKER_READS.update(getattr(node, "workeroutput", {}).get("fast_pathed_reads", []))


def pytest_sessionfinish(session, exitstatus):
    reads = ci_paths.fast_pathed_reads(_OPENED, _ROOT)
    workeroutput = getattr(session.config, "workeroutput", None)
    if workeroutput is not None:  # a pytest-xdist worker: the controller reports them
        workeroutput["fast_pathed_reads"] = reads
        return
    reads = sorted(set(reads) | _WORKER_READS)
    if reads:
        print("\nTests read fast-pathed files (docs a docs-only pull request skips the suite for):\n  " + "\n  ".join(reads))
        session.exitstatus = 1
