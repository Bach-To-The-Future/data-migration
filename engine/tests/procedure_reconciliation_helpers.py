"""A scratch database of small procedures for the reconciliation tests of procedures: what the corpus does not offer (a
required reference of a table to itself, several result sets, writes, nested calls, a failing statement)."""
import contextlib
import os

from conftest import RUN, sa_connection, sandbox_server

DATABASE = f"MigrtProcTest_{RUN}"

BATCHES = [
    "CREATE SCHEMA s",
    "CREATE SEQUENCE s.Seq AS int START WITH 5000 INCREMENT BY 7",
    """CREATE TABLE s.Category (
        Id int NOT NULL CONSTRAINT PK_Category PRIMARY KEY,
        ParentId int NOT NULL CONSTRAINT FK_Category_Parent REFERENCES s.Category (Id),
        Label nvarchar(20) NOT NULL)""",
    """CREATE TABLE s.Item (
        Id int NOT NULL CONSTRAINT DF_Item_Id DEFAULT (NEXT VALUE FOR s.Seq) CONSTRAINT PK_Item PRIMARY KEY,
        Name nvarchar(20) NOT NULL,
        Qty int NOT NULL,
        CategoryId int NOT NULL CONSTRAINT FK_Item_Category REFERENCES s.Category (Id))""",
    "CREATE TABLE s.Calc (Id int NOT NULL PRIMARY KEY, Qty int NOT NULL, Doubled AS (Qty * 2))",
    "CREATE TABLE s.Log (Id int IDENTITY(1, 1) NOT NULL PRIMARY KEY, Note nvarchar(50) NOT NULL)",
    "CREATE TABLE s.Audit (Id int NOT NULL PRIMARY KEY, Code int NOT NULL)",
    "CREATE TABLE s.Stamp (Id int NOT NULL PRIMARY KEY, TakenAt datetimeoffset(7) NOT NULL)",
    "CREATE VIEW s.vItems AS SELECT i.Id, i.Name, i.Qty FROM s.Item AS i",
    "CREATE FUNCTION s.fnAuditTotal() RETURNS int AS BEGIN RETURN (SELECT SUM(a.Code) FROM s.Audit AS a) END",
    "CREATE TRIGGER s.trAudit ON s.Audit AFTER INSERT AS SET NOCOUNT ON",
    # ------------------------------------------------------------ for the SQL Server runner
    """CREATE PROCEDURE s.uspMany AS
    BEGIN
        DECLARE @n int;
        SELECT Id, Qty FROM s.Item WHERE Qty > 10 ORDER BY Id;
        SELECT @n = COUNT(*) FROM s.Item;
        PRINT N'counted';
        SELECT Id, Name INTO #t FROM s.Item WHERE Qty > 20;
        SELECT Name, CAST(Id AS decimal(10, 2)) AS Amount, CAST('2024-02-29' AS date) AS Day FROM #t ORDER BY Id;
        RETURN @n;
    END""",
    """CREATE PROCEDURE s.uspNested AS
    BEGIN
        INSERT INTO s.Log (Note) VALUES (N'nested');
        SELECT Note FROM s.Log;
    END""",
    """CREATE PROCEDURE s.uspWrite AS
    BEGIN
        UPDATE s.Item SET Qty = Qty + 100 WHERE Qty > 10;
        INSERT INTO s.Item (Name, Qty, CategoryId) VALUES (N'added', 1, 1);
        EXEC s.uspNested;
        SELECT Id, Qty FROM s.Item ORDER BY Id;
    END""",
    """CREATE PROCEDURE s.uspFail AS
    BEGIN
        SELECT Id FROM s.Item ORDER BY Id;
        SELECT 1 / 0 AS Boom;
        RAISERROR(N'later', 16, 1);
        SELECT Qty FROM s.Item ORDER BY Id;
        RETURN 5;
    END""",
    """CREATE PROCEDURE s.uspIndirect AS
    BEGIN
        SELECT Id, Name, Qty FROM s.vItems ORDER BY Id;
        SELECT s.fnAuditTotal() AS Total;
    END""",
    "CREATE PROCEDURE s.uspCalc AS SELECT Id, Doubled FROM s.Calc ORDER BY Id",
    "CREATE PROCEDURE s.uspInner AS BEGIN DECLARE @x int; SELECT @x = 1; SELECT Id AS Nested FROM s.Item WHERE Qty > 10; END",
    # Statements that send the client rows, among others whose counts a lossy client could be mistaken for.
    """CREATE PROCEDURE s.uspCounted AS
    BEGIN
        DECLARE @n int, @fetched int;
        DECLARE @kept TABLE (Id int);
        SET NOCOUNT OFF;
        SELECT @n = COUNT(*) FROM s.Item;                                   -- no rows sent, count 1
        SELECT Id INTO #t FROM s.Item WHERE Qty > 10;                       -- no rows sent, count 3
        PRINT N'half';
        SELECT Id AS Whole FROM s.Item ORDER BY Id;                         -- 4 rows
        UPDATE s.Item SET Qty = Qty + 1 WHERE Id < 13;                      -- no rows sent, count 2
        INSERT INTO s.Log (Note) OUTPUT inserted.Note AS Logged VALUES (N'a'), (N'b');    -- 2 rows
        DELETE FROM #t OUTPUT deleted.Id INTO @kept WHERE Id = 12;          -- no rows sent, count 1
        EXEC s.uspInner;                                                    -- 3 rows
        SELECT Id AS Nothing FROM s.Item WHERE Id < 0;                      -- 0 rows
        DECLARE c CURSOR LOCAL FAST_FORWARD FOR SELECT Id AS Cursed FROM s.Item ORDER BY Id;
        OPEN c;
        FETCH NEXT FROM c INTO @fetched;                                    -- no rows sent
        FETCH NEXT FROM c;                                                  -- 1 row
        CLOSE c;
        DEALLOCATE c;
        SELECT Id AS Remaining FROM #t ORDER BY Id;                         -- 2 rows
        RETURN 0;
    END""",
    # A loop that runs more statements than Extended Events keeps unless it is told to, and one past what it can hand back.
    """CREATE PROCEDURE s.uspLoop AS
    BEGIN
        SELECT Id FROM s.Item ORDER BY Id;
        DECLARE @i int = 0;
        WHILE @i < 900 SET @i += 1;
        SELECT @i AS Turns;
    END""",
    """CREATE PROCEDURE s.uspEndless AS
    BEGIN
        SELECT Id FROM s.Item ORDER BY Id;
        DECLARE @i int = 0;
        WHILE @i < 40000 SET @i += 1;
    END""",
    # ------------------------------------------------------------ for engine.reconcile
    """CREATE PROCEDURE s.uspOverview AS
    BEGIN
        SET NOCOUNT ON;
        SELECT i.Id, i.Name, i.Qty FROM s.Item AS i ORDER BY i.Id;
        SELECT i.CategoryId, i.Qty AS Amount FROM s.Item AS i WHERE i.Qty > 0;
        RETURN 2;
    END""",
    "CREATE PROCEDURE s.uspUpdates AS UPDATE s.Item SET Qty = Qty + 1",
    "CREATE PROCEDURE s.uspDeletes AS BEGIN SELECT Id FROM s.Audit; DELETE FROM s.Audit WHERE Code > 0; END",
    "CREATE PROCEDURE s.uspInserts AS INSERT INTO s.Log (Note) VALUES (N'x')",
    "CREATE PROCEDURE s.uspCaller AS EXEC s.uspOverview",
    "CREATE PROCEDURE s.uspParameter @least int = 3 AS SELECT Id FROM s.Item WHERE Qty > @least",
    "CREATE PROCEDURE s.uspOutput @total int OUTPUT AS BEGIN SELECT Id FROM s.Item; SET @total = 7; END",
    "CREATE PROCEDURE s.uspStamps AS SELECT Id FROM s.Stamp ORDER BY Id",
    "CREATE PROCEDURE s.uspManual AS SELECT Id, Name FROM s.Item ORDER BY Id FOR XML PATH('item')",
    # The extractor's read-only grants, as conftest's scratch database gives them.
    "CREATE USER [migration_extractor] FOR LOGIN [migration_extractor]",
    "GRANT VIEW DEFINITION TO [migration_extractor]",
    "GRANT SELECT ON sys.sql_expression_dependencies TO [migration_extractor]",
]


def name(object_name: str) -> str:
    """The catalog identity of an object of schema `s`."""
    return f"{DATABASE}.s.{object_name}"


def _drop(master) -> None:
    master.query(f"IF DB_ID(N'{DATABASE}') IS NOT NULL BEGIN ALTER DATABASE [{DATABASE}] SET SINGLE_USER WITH ROLLBACK "
                 f"IMMEDIATE; DROP DATABASE [{DATABASE}]; END")


@contextlib.contextmanager
def scratch():
    with sa_connection() as master:
        _drop(master)
        master.query(f"CREATE DATABASE [{DATABASE}] COLLATE SQL_Latin1_General_CP1_CI_AS")
    try:
        with sa_connection(DATABASE) as conn:
            for batch in BATCHES:
                conn.query(batch)
        yield DATABASE
    finally:
        with sa_connection() as master:
            _drop(master)


def source():
    return sandbox_server(databases=(DATABASE,))


def address():
    from migrt.sources.sqlserver import shapes

    return shapes.SandboxAddress(os.environ.get("MSSQL_HOST", "sqlserver"), 1433, "sa", os.environ["MSSQL_SA_PASSWORD"],
                                 label=RUN)


def sandbox():
    from migrt import engine

    return engine.Sandbox(os.environ.get("MSSQL_HOST", "sqlserver"), 1433, "sa", os.environ["MSSQL_SA_PASSWORD"],
                          label=RUN, image=os.environ["MIGRT_SANDBOX_SQLSERVER_IMAGE"])


def snapshot():
    """The scratch database extracted as the engine's extraction does it, with no control database."""
    from migrt.sources.sqlserver import extractor

    found = extractor.ServerAddress(os.environ.get("MSSQL_HOST", "sqlserver"), 1433, "migration_extractor",
                                    os.environ["MIGRT_EXTRACTOR_PASSWORD"])
    return extractor.extract(found, [DATABASE])
