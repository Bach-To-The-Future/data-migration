"""A procedure that only configures SQL Server itself (auditing, indexes, full-text search) is manual work by decision: one
manual item for the whole procedure, which waits for no ticket. One that also touches the client's data is not one."""
import pytest

from generation_helpers import generate_text

DECIDED = "only configures SQL Server itself"

AUDIT = """DECLARE @SQL nvarchar(max);
IF SERVERPROPERTY(N'IsXTPSupported') <> 0 PRINT N'supported';
IF NOT EXISTS (SELECT 1 FROM sys.server_audits WHERE name = N'A')
BEGIN
    SET @SQL = N'CREATE SERVER AUDIT A TO APPLICATION_LOG;';
    EXECUTE (@SQL);
    PRINT N'made';
END;"""

CONFIGURES = [
    ("a server audit, by dynamic SQL", AUDIT),
    ("an audit specification of the database",
     "IF EXISTS (SELECT 1 FROM sys.database_audit_specifications WHERE name = N'A') EXECUTE (N'DROP DATABASE AUDIT SPECIFICATION A;');"),
    ("a full-text index, by sp_executesql",
     "IF NOT EXISTS (SELECT 1 FROM sys.fulltext_indexes) EXEC sys.sp_executesql N'CREATE FULLTEXT CATALOG c AS DEFAULT;';"),
    ("indexes rebuilt from the catalog",
     "DECLARE @SQL nvarchar(max) = N'';\nBEGIN TRAN;\nSELECT @SQL += N'ALTER INDEX [' + i.name + N'] ON t REBUILD;' "
     "FROM sys.indexes AS i JOIN sys.tables AS o ON i.object_id = o.object_id;\nEXECUTE (@SQL);\nCOMMIT;"),
    ("a procedure run as its owner is named in the text", AUDIT + "\nEXECUTE (N'CREATE PROCEDURE p WITH EXECUTE AS OWNER AS SELECT 1;');"),
    ("a columnstore index written in the body",
     "IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'CCX') CREATE CLUSTERED COLUMNSTORE INDEX CCX ON sales.OrderLine;"),
]

ALSO_DOES_MORE = [
    ("reads a table of the client's", AUDIT + "\nIF EXISTS (SELECT 1 FROM sales.[Order]) PRINT N'x';"),
    ("writes a table of the client's", AUDIT + "\nUPDATE sales.[Order] SET Status = N'x';"),
    ("gives back rows", AUDIT + "\nSELECT name FROM sys.indexes;"),
    ("calls a procedure", AUDIT + "\nEXEC sales.uspOther;"),
    ("calls a function of the client's", AUDIT + "\nDECLARE @n int = sales.fnOther();"),
    ("reads a table-valued function", AUDIT + "\nDECLARE @n int;\nSELECT @n = COUNT(*) FROM STRING_SPLIT(N'a', N',');"),
    ("runs dynamic SQL that changes rows", AUDIT + "\nEXECUTE (N'DELETE FROM sales.[Order];');"),
    ("only asks about an index", "DECLARE @n int;\nSELECT @n = COUNT(*) FROM sys.indexes;\nPRINT @n;"),
    ("changes a table, asking nothing about configuration",
     "IF EXISTS (SELECT 1 FROM sys.tables WHERE name = N'x') EXECUTE (N'DROP TABLE x;');"),
    ("drops a table", AUDIT + "\nDROP TABLE sales.OrderLine;"),
    ("loads a file into a table", AUDIT + "\nBULK INSERT sales.OrderLine FROM 'C:\\x.csv';"),
    ("drops a table by dynamic SQL", AUDIT + "\nEXECUTE (N'DROP TABLE sales.[Order];');"),
    ("copies rows by dynamic SQL", AUDIT + "\nEXECUTE (N'SELECT * INTO sales.Copy FROM sales.[Order];');"),
    ("calls a procedure by dynamic SQL", AUDIT + "\nEXECUTE (N'EXEC sales.uspOther;');"),
    ("moves a partition by dynamic SQL", AUDIT + "\nEXECUTE (N'ALTER TABLE a SWITCH PARTITION 1 TO b;');"),
]


def generated(snapshot, body: str):
    return generate_text(snapshot, f"CREATE PROCEDURE sales.uspTest AS BEGIN\n{body}\nEND", kind="procedure", name="uspTest",
                         parameters=[])


@pytest.mark.parametrize("body", [c[1] for c in CONFIGURES], ids=[c[0] for c in CONFIGURES])
def test_a_procedure_that_only_configures_the_server_is_manual_by_decision(corpus_snapshot, body):
    found = generated(corpus_snapshot, body)
    [item] = found.file.manual_items
    assert (item.waits_for, item.replaces) == ((), found.artefact.body.id)
    assert DECIDED in item.reason
    assert found.file.fails_when_called
    assert found.layer1.failures == []


@pytest.mark.parametrize("body", [c[1] for c in ALSO_DOES_MORE], ids=[c[0] for c in ALSO_DOES_MORE])
def test_a_procedure_that_does_more_is_not(corpus_snapshot, body):
    found = generated(corpus_snapshot, body)
    assert not [i for i in found.file.manual_items if DECIDED in i.reason]


def test_a_procedure_with_parameters_is_not(corpus_snapshot):
    """What it runs may be its caller's, so nothing says it only configures."""
    found = generate_text(
        corpus_snapshot, f"CREATE PROCEDURE sales.uspTest @s nvarchar(100) AS BEGIN\n{AUDIT}\nEXECUTE (@s);\nEND",
        kind="procedure", name="uspTest", parameters=[
            {"name": "@s", "declared_type": "nvarchar", "system_type": "nvarchar", "max_length": 200, "precision": 0,
             "scale": 0, "direction": "input", "readonly": False, "nullable": True, "default": None}])

    assert not [i for i in found.file.manual_items if DECIDED in i.reason]
