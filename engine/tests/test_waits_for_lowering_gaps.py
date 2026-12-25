"""A fragment lowering keeps as written waits for the ticket that will lower it, and for lowering assist (#63) only where
no ticket owns the rule.

Which ticket owns what is read from the tickets themselves: #145 names SCHEMA_NAME, QUOTENAME, DATEFROMPARTS,
IF UPDATE(col) and the columns of a few catalog views; #144 SERVERPROPERTY; #120 CREATE INDEX on a temp table; #87
NEXT VALUE FOR; #48 point-in-time reads; #284 a column named schema.table.column, compound assignment, a write whose
target is not in its FROM, CURRENT_USER, NCHAR, HASHBYTES and the JSON functions."""
import pytest

from generation_helpers import generate_text

IF_EXISTS = "IF EXISTS (SELECT 1 FROM {} WHERE {}) PRINT 'found';"


def waiting(snapshot, body: str, kind: str = "procedure") -> set[tuple[str, ...]]:
    """What the fragments kept as written in a procedure or trigger wait for, one entry for each distinct answer."""
    if kind == "trigger":
        sql, name = f"CREATE TRIGGER sales.trTest ON sales.[Order] AFTER UPDATE AS BEGIN\n{body}\nEND", "trTest"
    else:
        sql, name = f"CREATE PROCEDURE sales.uspTest @s nvarchar(100), @n int AS BEGIN\n{body}\nEND", "uspTest"
    parameters = [] if kind == "trigger" else [
        {"name": "@s", "declared_type": "nvarchar", "system_type": "nvarchar", "max_length": 200, "precision": 0, "scale": 0,
         "direction": "input", "readonly": False, "nullable": True, "default": None},
        {"name": "@n", "declared_type": "int", "system_type": "int", "max_length": 4, "precision": 10, "scale": 0,
         "direction": "input", "readonly": False, "nullable": True, "default": None}]
    found = generate_text(snapshot, sql, kind=kind, name=name, parameters=parameters)
    nodes = {n.id: n for n in found.artefact.nodes()}
    return {item.waits_for for item in found.file.manual_items if nodes[item.node].kind == "opaque_fragment"}


OWNED = [                                                   # what is written, the procedure's body, its ticket
    ("QUOTENAME", "DECLARE @q nvarchar(200) = QUOTENAME(@s);", "#145"),
    ("SCHEMA_NAME", "DECLARE @q nvarchar(200) = SCHEMA_NAME(@n);", "#145"),
    ("DATEFROMPARTS", "DECLARE @d date = DATEFROMPARTS(@n, 1, 1);", "#145"),
    ("sys.procedures", IF_EXISTS.format("sys.procedures", "name = @s"), "#145"),
    ("sys.tables, in other letters", IF_EXISTS.format("SYS.Tables", "name = @s"), "#145"),
    ("sys.sequences", IF_EXISTS.format("sys.sequences", "name = @s"), "#145"),
    ("sys.database_principals", IF_EXISTS.format("sys.database_principals", "name = @s"), "#145"),
    ("sys.objects, read whole", "IF EXISTS (SELECT * FROM sys.objects AS o WHERE o.name = @s) PRINT 'found';", "#145"),
    ("sys.database_role_members by an alias", IF_EXISTS.format("sys.database_role_members AS drm",
                                                               "drm.member_principal_id = @n"), "#145"),
    ("sys.schemas joined to sys.tables", IF_EXISTS.format(
        "sys.tables AS t JOIN sys.schemas AS s ON s.schema_id = t.schema_id", "s.name = @s"), "#145"),
    ("SERVERPROPERTY", "IF SERVERPROPERTY(N'IsXTPSupported') = 0 PRINT 'no';", "#144"),
    ("SERVERPROPERTY inside a conversion", "DECLARE @q nvarchar(100) = CONVERT(nvarchar(100), SERVERPROPERTY(N'lcid'));", "#144"),
    ("an index on a temp table", "CREATE TABLE #t (Id int);\nCREATE INDEX IX_t ON #t (Id);", "#120"),
    ("NEXT VALUE FOR", "DECLARE @i int;\nSET @i = NEXT VALUE FOR sales.OrderNumbers;", "#87"),
    ("FOR SYSTEM_TIME", IF_EXISTS.format("sales.[Order] FOR SYSTEM_TIME ALL", "OrderId = @n"), "#48"),
    ("a three-part column name", "SELECT sales.[Order].OrderId FROM sales.[Order];", "#284"),
    ("a compound assignment in UPDATE", "UPDATE sales.[Order] SET OrderId += @n;", "#284"),
    ("a compound assignment in a SELECT list", "DECLARE @t int = 0;\nSELECT @t += OrderId FROM sales.[Order];", "#284"),
    ("a write to a table not in FROM",
     "UPDATE sales.[Order] SET OrderId = @n FROM ref.Customer AS c WHERE c.CustomerId = @n;", "#284"),
    ("CURRENT_USER", "DECLARE @u nvarchar(128) = CURRENT_USER;", "#284"),
    ("NCHAR", "DECLARE @c nchar(1) = NCHAR(@n);", "#284"),
    ("nchar, in small letters", "DECLARE @c nchar(1) = nchar(@n);", "#284"),
    ("HASHBYTES", "DECLARE @h varbinary(32) = HASHBYTES(N'SHA2_256', @s);", "#284"),
    ("ISJSON", "DECLARE @i int = ISJSON(@s);", "#284"),
    ("JSON_VALUE", "DECLARE @v nvarchar(100) = JSON_VALUE(@s, N'$.a');", "#284"),
    ("JSON_QUERY", "DECLARE @v nvarchar(100) = JSON_QUERY(@s, N'$.a');", "#284"),
    ("JSON_MODIFY", "DECLARE @v nvarchar(100) = JSON_MODIFY(@s, N'$.a', @n);", "#284"),
    ("OPENJSON", "SELECT j.[key] FROM OPENJSON(@s) AS j;", "#284"),
]

NOT_OWNED = [
    ("a catalog view no ticket names", IF_EXISTS.format("sys.indexes", "name = @s")),
    ("an audit view", IF_EXISTS.format("sys.server_audits", "name = @s")),
    ("an unnamed view under a named one's alias", IF_EXISTS.format("sys.indexes AS drm", "drm.name = @s")),
    ("a named view of another database", IF_EXISTS.format("msdb.sys.tables", "name = @s")),
    ("TABLESAMPLE", IF_EXISTS.format("sales.[Order] TABLESAMPLE (10 PERCENT)", "OrderId = @n")),
    ("another change to a temp table", "CREATE TABLE #t (Id int);\nTRUNCATE TABLE #t;\nALTER TABLE #t ADD b int;"),
    ("a function no ticket names", "DECLARE @c int = CHECKSUM(@s);"),
    ("another nameless function of the session", "DECLARE @u nvarchar(128) = SYSTEM_USER;"),
    ("a four-part column name", "SELECT RetailSample.sales.[Order].OrderId FROM sales.[Order];"),
    ("a write whose target is in FROM twice",
     "UPDATE sales.[Order] SET OrderId = @n FROM sales.[Order] AS a JOIN sales.[Order] AS b ON a.OrderId = b.OrderId;"),
]


@pytest.mark.parametrize("body, ticket", [c[1:] for c in OWNED], ids=[c[0] for c in OWNED])
def test_a_construct_a_ticket_will_lower_waits_for_that_ticket(corpus_snapshot, body, ticket):
    assert waiting(corpus_snapshot, body) == {(ticket,)}


def test_if_update_of_a_column_waits_for_the_ticket_that_lowers_it(corpus_snapshot):
    assert waiting(corpus_snapshot, "IF UPDATE(Status) PRINT 'changed';", kind="trigger") == {("#145",)}


@pytest.mark.parametrize("body", [c[1] for c in NOT_OWNED], ids=[c[0] for c in NOT_OWNED])
def test_a_construct_no_ticket_owns_stays_with_lowering_assist(corpus_snapshot, body):
    assert waiting(corpus_snapshot, body) == {("#63",)}
