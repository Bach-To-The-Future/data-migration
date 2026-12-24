"""A scratch database of small procedures for the reconciliation tests of procedures: what the corpus does not offer (a
required reference of a table to itself, several result sets, writes, nested calls, a failing statement)."""
import contextlib
import os

from conftest import RUN, sa_connection, sandbox_server

DATABASE = f"MigrtProcTest_{RUN}"

# Tables SQL Server treats in a way neither sandbox reproduces (temporal, IGNORE_DUP_KEY), and ordinary ones beside them.
# The scratch database holds them, and a folder of files of data definition can (they need only the schema).
PRICE_PERIOD = """ValidFrom datetime2(7) GENERATED ALWAYS AS ROW START NOT NULL,
        ValidTo datetime2(7) GENERATED ALWAYS AS ROW END NOT NULL,
        PERIOD FOR SYSTEM_TIME (ValidFrom, ValidTo)"""
UNREPRODUCED = [
    f"""CREATE TABLE s.Price (
        Id int NOT NULL CONSTRAINT PK_Price PRIMARY KEY,
        Qty int NOT NULL,
        {PRICE_PERIOD}) WITH (SYSTEM_VERSIONING = ON (HISTORY_TABLE = s.PriceHistory))""",
    "CREATE PROCEDURE s.uspPrice AS UPDATE s.Price SET Qty = 8 WHERE Qty > 0",
    f"CREATE TABLE s.Rate (Id int NOT NULL CONSTRAINT PK_Rate PRIMARY KEY, Qty int NOT NULL, {PRICE_PERIOD})",
    "ALTER TABLE s.Rate SET (SYSTEM_VERSIONING = ON (HISTORY_TABLE = s.RateHistory))",
    "CREATE PROCEDURE s.uspRate AS DELETE FROM s.Rate WHERE Qty > 0",
    """CREATE TABLE s.Quote (
        Id int NOT NULL CONSTRAINT PK_Quote PRIMARY KEY,
        PriceId int NULL CONSTRAINT FK_Quote_Price REFERENCES s.Price (Id))""",
    "CREATE PROCEDURE s.uspQuote AS INSERT INTO s.Quote (Id, PriceId) VALUES (-700001, NULL)",
    "CREATE TABLE s.DupKey (Id int NOT NULL CONSTRAINT PK_DupKey PRIMARY KEY WITH (IGNORE_DUP_KEY = ON), Qty int NOT NULL)",
    "CREATE PROCEDURE s.uspDupKey AS INSERT INTO s.DupKey (Id, Qty) VALUES (-700001, 1), (-700001, 2)",
    "CREATE TABLE s.DupUnique (Id int NOT NULL CONSTRAINT PK_DupUnique PRIMARY KEY, Code int NOT NULL)",
    "ALTER TABLE s.DupUnique ADD CONSTRAINT UQ_DupUnique UNIQUE (Code) WITH (IGNORE_DUP_KEY = ON)",
    "CREATE PROCEDURE s.uspDupUnique AS INSERT INTO s.DupUnique (Id, Code) VALUES (-700001, 5)",
    "CREATE TABLE s.Ticket (Id int NOT NULL CONSTRAINT PK_Ticket PRIMARY KEY, Qty int NOT NULL)",
    """CREATE TABLE s.Stub (
        Id int NOT NULL CONSTRAINT PK_Stub PRIMARY KEY,
        TicketId int NOT NULL CONSTRAINT FK_Stub_Ticket REFERENCES s.Ticket (Id) ON DELETE CASCADE)""",
    "CREATE UNIQUE INDEX UX_Stub ON s.Stub (Id, TicketId) WITH (IGNORE_DUP_KEY = ON)",
    "CREATE PROCEDURE s.uspStub AS DELETE FROM s.Ticket WHERE Qty > 0",
    """CREATE TABLE s.Plain (
        Id int NOT NULL CONSTRAINT PK_Plain PRIMARY KEY WITH (IGNORE_DUP_KEY = OFF),
        Code int NOT NULL)""",
    "CREATE UNIQUE INDEX UX_Plain ON s.Plain (Code, Id) WITH (IGNORE_DUP_KEY = OFF)",
    """CREATE PROCEDURE s.uspPlain AS
    BEGIN
        INSERT INTO s.Plain (Id, Code) VALUES (-700001, 6);
        DELETE FROM s.Plain WHERE Code < -3;
    END""",
]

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
    # ------------------------------------------------------------ for engine.reconcile on procedures that write
    """CREATE TABLE s.Shelf (
        ShelfNo int IDENTITY(100, 5) NOT NULL CONSTRAINT PK_Shelf PRIMARY KEY,
        Label nvarchar(20) NOT NULL,
        Room int NOT NULL)""",
    """CREATE TABLE s.Box (
        BoxId int IDENTITY(1, 1) NOT NULL CONSTRAINT PK_Box PRIMARY KEY,
        ShelfNo int NULL CONSTRAINT FK_Box_Shelf REFERENCES s.Shelf (ShelfNo),
        Title nvarchar(30) COLLATE Latin1_General_CS_AS NULL,
        Amount int NOT NULL)""",
    """CREATE PROCEDURE s.uspStock AS
    BEGIN
        INSERT INTO s.Shelf (Label, Room) VALUES (N'north', -31), (N'south', -47);
        INSERT INTO s.Box (ShelfNo, Title, Amount)
            SELECT f.ShelfNo, f.Label, f.Room FROM s.Shelf AS f WHERE f.Room > 0 ORDER BY f.ShelfNo;
        UPDATE s.Box SET Amount = 777 WHERE Amount > 555;
        DELETE FROM s.Box WHERE Amount < -222;
    END""",
    # Referential actions: Plant is deleted from; Leaf is reached through Branch. Grade's key is updated.
    "CREATE TABLE s.Plant (PlantId int NOT NULL PRIMARY KEY, Size int NOT NULL)",
    """CREATE TABLE s.Branch (
        BranchId int NOT NULL PRIMARY KEY,
        PlantId int NOT NULL CONSTRAINT FK_Branch_Plant REFERENCES s.Plant (PlantId) ON DELETE CASCADE)""",
    """CREATE TABLE s.Leaf (
        LeafId int NOT NULL PRIMARY KEY,
        BranchId int NULL CONSTRAINT FK_Leaf_Branch REFERENCES s.Branch (BranchId) ON DELETE SET NULL)""",
    """CREATE TABLE s.Sign (
        SignId int NOT NULL PRIMARY KEY,
        PlantId int NULL CONSTRAINT FK_Sign_Plant REFERENCES s.Plant (PlantId) ON DELETE SET NULL)""",
    "CREATE PROCEDURE s.uspPrune AS DELETE FROM s.Plant WHERE Size > 0",
    "CREATE TABLE s.Grade (Code int NOT NULL PRIMARY KEY)",
    """CREATE TABLE s.Pupil (
        PupilId int NOT NULL PRIMARY KEY,
        Code int NOT NULL CONSTRAINT FK_Pupil_Grade REFERENCES s.Grade (Code) ON UPDATE CASCADE)""",
    "CREATE PROCEDURE s.uspRegrade AS UPDATE s.Grade SET Code = Code - 2147483647 WHERE Code > 0",
    # Tables a description cannot carry faithfully, written or needed by a write; s.Quiet's check and trigger are disabled.
    "CREATE TABLE s.Checked (Id int NOT NULL PRIMARY KEY, Qty int NOT NULL CONSTRAINT CK_Checked CHECK (Qty > -5))",
    "CREATE PROCEDURE s.uspChecked AS UPDATE s.Checked SET Qty = 8",
    "CREATE TABLE s.Versioned (Id int NOT NULL PRIMARY KEY, Qty int NOT NULL, Version rowversion NOT NULL)",
    "CREATE PROCEDURE s.uspVersioned AS UPDATE s.Versioned SET Qty = 8",
    "CREATE TABLE s.Filtered (Id int NOT NULL PRIMARY KEY, Qty int NOT NULL)",
    "CREATE UNIQUE INDEX UX_Filtered ON s.Filtered (Qty) WHERE Qty > 100",
    "CREATE PROCEDURE s.uspFiltered AS DELETE FROM s.Filtered WHERE Qty > 0",
    "CREATE PROCEDURE s.uspComputed AS DELETE FROM s.Calc WHERE Qty > 0",
    "CREATE TABLE s.Owner (Id int NOT NULL PRIMARY KEY, Qty int NOT NULL)",
    """CREATE TABLE s.Owned (
        Id int NOT NULL PRIMARY KEY,
        OwnerId int NOT NULL REFERENCES s.Owner (Id) ON DELETE CASCADE,
        Qty int NOT NULL CONSTRAINT CK_Owned CHECK (Qty > -5))""",
    "CREATE PROCEDURE s.uspDropOwners AS DELETE FROM s.Owner WHERE Qty > 0",
    "CREATE TABLE s.Root (Id int NOT NULL PRIMARY KEY, Qty int NOT NULL)",
    "CREATE TABLE s.Middle (Id int NOT NULL PRIMARY KEY, RootId int NOT NULL REFERENCES s.Root (Id) ON DELETE CASCADE)",
    """CREATE TABLE s.Tip (
        Id int NOT NULL PRIMARY KEY,
        MiddleId int NOT NULL REFERENCES s.Middle (Id) ON DELETE CASCADE,
        Qty int NOT NULL CONSTRAINT CK_Tip CHECK (Qty > -5))""",
    "CREATE PROCEDURE s.uspUproot AS DELETE FROM s.Root WHERE Qty > 0",
    "CREATE TABLE s.Part (Id int NOT NULL PRIMARY KEY, CalcId int NOT NULL REFERENCES s.Calc (Id))",
    "CREATE PROCEDURE s.uspAddPart AS INSERT INTO s.Part (Id, CalcId) SELECT -700001, MAX(c.Id) FROM s.Calc AS c",
    """CREATE TABLE s.Quiet (
        Id int NOT NULL PRIMARY KEY,
        Code int NOT NULL CONSTRAINT UQ_Quiet UNIQUE,
        Qty int NOT NULL CONSTRAINT CK_Quiet CHECK (Qty > -5))""",
    "ALTER TABLE s.Quiet NOCHECK CONSTRAINT CK_Quiet",
    "CREATE TRIGGER s.trQuiet ON s.Quiet AFTER INSERT, UPDATE AS SET NOCOUNT ON",
    "DISABLE TRIGGER s.trQuiet ON s.Quiet",
    """CREATE PROCEDURE s.uspQuiet AS
    BEGIN
        INSERT INTO s.Owner (Id, Qty) VALUES (-700001, 12);
        UPDATE s.Quiet SET Qty = -9 WHERE Qty > 0;
    END""",
    # Errors: the original goes on after one unless XACT_ABORT is on or a TRY catches it.
    "CREATE TABLE s.Tag (Id int NOT NULL PRIMARY KEY, Weight int NOT NULL)",
    """CREATE PROCEDURE s.uspTwice AS
    BEGIN
        INSERT INTO s.Tag (Id, Weight) VALUES (-700001, 1);
        INSERT INTO s.Tag (Id, Weight) VALUES (-700001, 2);
        UPDATE s.Tag SET Weight = 44;
        SELECT t.Id FROM s.Tag AS t;
    END""",
    """CREATE PROCEDURE s.uspOrphan AS
    BEGIN
        INSERT INTO s.Box (ShelfNo, Title, Amount) SELECT -700001, f.Label, 1 FROM s.Shelf AS f;
        UPDATE s.Box SET Amount = 44;
    END""",
    """CREATE PROCEDURE s.uspTwiceAborts AS
    BEGIN
        SET XACT_ABORT ON;
        UPDATE s.Tag SET Weight = 333 WHERE Weight > 0;
        INSERT INTO s.Tag (Id, Weight) VALUES (-700001, 1);
        INSERT INTO s.Tag (Id, Weight) VALUES (-700001, 2);
        UPDATE s.Tag SET Weight = 44;
    END""",
    """CREATE PROCEDURE s.uspTwiceTried AS
    BEGIN
        BEGIN TRY
            INSERT INTO s.Tag (Id, Weight) VALUES (-700001, 1);
            INSERT INTO s.Tag (Id, Weight) VALUES (-700001, 2);
            UPDATE s.Tag SET Weight = 44;
        END TRY
        BEGIN CATCH
            UPDATE s.Tag SET Weight = 333 WHERE Weight > 0;
            THROW;
        END CATCH
    END""",
    # Errors the original does not carry on from, and one it does; the generator leaves each of these as manual work.
    """CREATE PROCEDURE s.uspThrows AS
    BEGIN
        UPDATE s.Tag SET Weight = 44 WHERE Weight > 0;
        THROW 50000, N'stop', 1;
    END""",
    """CREATE PROCEDURE s.uspConverts AS
    BEGIN
        DECLARE @n int;
        UPDATE s.Tag SET Weight = 44 WHERE Weight > 0;
        SET @n = N'abc';
    END""",
    """CREATE PROCEDURE s.uspRaises AS
    BEGIN
        UPDATE s.Tag SET Weight = 44 WHERE Weight > 0;
        RAISERROR(N'go on', 16, 1);
        UPDATE s.Tag SET Weight = 55 WHERE Weight < 0;
    END""",
    # A RAISERROR beside a THROW: the number 50000 says which raised the error only where the THROW gives another one.
    """CREATE PROCEDURE s.uspRaisesThrows AS
    BEGIN
        UPDATE s.Tag SET Weight = 44 WHERE Weight > 0;
        RAISERROR(N'go on', 16, 1);
        THROW 50000, N'stop', 1;
    END""",
    """CREATE PROCEDURE s.uspRaisesThrowsOwn AS
    BEGIN
        RAISERROR(N'go on', 16, 1);
        THROW 51000, N'stop', 1;
    END""",
    # A disabled foreign key is not enforced, so no write of s.Grade reaches this table.
    """CREATE TABLE s.Former (
        FormerId int NOT NULL PRIMARY KEY,
        Code int NOT NULL CONSTRAINT FK_Former_Grade REFERENCES s.Grade (Code) ON UPDATE CASCADE)""",
    "ALTER TABLE s.Former NOCHECK CONSTRAINT FK_Former_Grade",
    # s.Shelf is only read, by the foreign key check of this write.
    "CREATE PROCEDURE s.uspLoose AS INSERT INTO s.Box (ShelfNo, Title, Amount) VALUES (NULL, N'loose', 4)",
    *UNREPRODUCED,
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
