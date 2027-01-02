"""Folder extraction drops nothing without saying so, and does not abort on a valid table
definition (spec section 3, "Files in folders"). Each test is named after its acceptance
criterion."""
import json
import re

import pytest

from migrt import engine
from migrt.sources.sqlserver import folders, parser, references

from conftest import sandbox_server

DB = engine.FolderSettings({"Db": "Latin1_General_CI_AS"}, "UTC", "2022", {"Db": 160}, "us_english")


def facts(snapshot, identity):
    return {f.name: f.value for f in snapshot.get(identity).facts}


def extract(engagement, tmp_path, files: dict[str, str]):
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    return engine.extract(engagement, None, [engine.Folder(tmp_path, "Db")], DB)


def roles(snapshot):
    return {f["file"]: f for f in facts(snapshot, folders.FOLDERS_IDENTITY)["files"]}


def jobs_in(snapshot):
    return sorted(o.identity for o in snapshot.objects if o.kind == "agent_job")


# ---------------------------------------------------------------- 1: unread job calls

@pytest.mark.parametrize("script, line, unquoted", [
    ("EXEC msdb.dbo.sp_add_job @job_name = @qzx_name;", 1, ["qzx_name"]),
    ("DECLARE @zzowner sysname = SUSER_SNAME();\n"
     "EXEC msdb.dbo.sp_add_job @job_name = N'Nightly load', @description = N'Password=Zebra9!;',\n"
     "    @owner_login_name = @zzowner;", 2, ["zzowner", "Zebra9"]),
    ("BEGIN TRANSACTION\n"
     "DECLARE @jobId binary(16), @rc int, @who sysname\n"
     "EXEC @rc = msdb.dbo.sp_add_job @job_name = N'Purge', @owner_login_name = @who, @job_id = @jobId OUTPUT\n"
     "EXEC @rc = msdb.dbo.sp_add_jobstep @job_id = @jobId, @step_name = N's', @command = N'Password=Zebra9!;'\n"
     "COMMIT TRANSACTION", 3, ["@who", "Zebra9"]),
    ("USE msdb;\nGO\n\nEXEC dbo.sp_add_job N'Zebra9 positional';", 4, ["Zebra9"]),
], ids=["variable name", "unreadable owner", "ssms style", "positional"])
def test_ac1_an_unread_job_call_of_a_script_that_makes_no_job_is_listed_as_not_replayed(
        engagement, tmp_path, script, line, unquoted):
    snapshot = extract(engagement, tmp_path, {
        "a.sql": "CREATE TABLE dbo.T (A int);\nCREATE INDEX IX ON dbo.T (A);", "j.sql": script})

    assert jobs_in(snapshot) == []
    listed = engine.extraction_findings(snapshot)["folders"]["not_replayed"]
    # The other statement not replayed is still there, and the job call is beside it.
    assert ("Db/a.sql", 2) in {(s["file"], s["line"]) for s in listed}
    [call] = [s for s in listed if s["file"] == "Db/j.sql" and s["line"] == line]
    assert call["statement"] and call["reason"]
    for text in unquoted:
        assert text not in json.dumps(listed)


# ---------------------------------------------------------------- 2: sp_add_job in a module body

PROC = "CREATE PROCEDURE dbo.uMakeJob AS\nEXEC msdb.dbo.sp_add_job @job_name = N'Made inside';"


@pytest.mark.parametrize("files, module", [
    ({"m.sql": PROC}, "Db.dbo.uMakeJob"),
    ({"m.sql": "CREATE OR ALTER PROCEDURE dbo.uMakeJob @n sysname AS\nBEGIN\n    BEGIN TRY\n"
               "        IF @n IS NOT NULL EXEC msdb.dbo.sp_add_job @job_name = @n;\n    END TRY\n"
               "    BEGIN CATCH\n        THROW;\n    END CATCH\nEND"}, "Db.dbo.uMakeJob"),
    ({"a.sql": "CREATE PROCEDURE dbo.uMakeJob AS SELECT 1 AS a;",
      "m.sql": "ALTER PROCEDURE dbo.uMakeJob AS\nEXEC msdb.dbo.sp_add_job @job_name = N'Made inside';"},
     "Db.dbo.uMakeJob"),
    ({"m.sql": "CREATE FUNCTION dbo.fMakeJob() RETURNS int AS\nBEGIN\n"
               "    EXEC msdb.dbo.sp_add_job @job_name = N'Made inside';\n    RETURN 1;\nEND"}, "Db.dbo.fMakeJob"),
    ({"a.sql": "CREATE TABLE dbo.T (A int);",
      "m.sql": "CREATE TRIGGER dbo.trMakeJob ON dbo.T AFTER INSERT AS\n"
               "EXEC msdb.dbo.sp_add_job @job_name = N'Made inside';"}, "Db.dbo.trMakeJob"),
], ids=["procedure", "nested in blocks", "alter procedure", "function", "trigger"])
def test_ac2_a_call_only_inside_a_module_body_does_not_make_a_job_script(engagement, tmp_path, files, module):
    snapshot = extract(engagement, tmp_path, files)

    assert roles(snapshot)["Db/m.sql"]["role"] == folders.DATA_DEFINITION
    assert jobs_in(snapshot) == []
    assert "sp_add_job" in facts(snapshot, module)["source_text"]


def test_ac2_a_query_batch_that_also_creates_such_a_procedure_stays_a_query_batch(engagement, tmp_path):
    snapshot = extract(engagement, tmp_path, {"m.sql": f"{PROC}\nGO\nSELECT 1 AS a;\n"})

    assert roles(snapshot)["Db/m.sql"]["role"] == folders.QUERY_BATCH
    assert snapshot.get("batch:Db/m.sql").kind == "query_batch"
    assert jobs_in(snapshot) == []


@pytest.mark.parametrize("script", [
    "IF NOT EXISTS (SELECT 1 FROM msdb.dbo.sysjobs WHERE name = N'Weekly')\n"
    "    EXEC msdb.dbo.sp_add_job @job_name = N'Weekly';",
    "BEGIN\n    EXEC msdb.dbo.sp_add_job @job_name = N'Weekly';\nEND",
    "IF 1 = 0\n    PRINT N'no';\nELSE\nBEGIN\n    EXEC msdb.dbo.sp_add_job @job_name = N'Weekly';\nEND",
    "CREATE PROCEDURE dbo.uOther AS SELECT 1 AS a;\nGO\nBEGIN\n    EXEC msdb.dbo.sp_add_job @job_name = N'Weekly';\nEND",
], ids=["if", "begin", "else begin", "after a procedure"])
def test_ac2_a_call_in_a_top_level_block_still_makes_a_job_script(engagement, tmp_path, script):
    snapshot = extract(engagement, tmp_path, {"j.sql": script})

    assert roles(snapshot)["Db/j.sql"]["role"] == folders.JOB_SCRIPT
    assert jobs_in(snapshot) == ["agent_job:Weekly"]


# ---------------------------------------------------------------- 3: CHECK using a property or method

def test_ac3_a_check_using_a_property_or_method_records_the_column_the_server_records(engagement, tmp_path):
    snapshot = extract(engagement, tmp_path, {
        "a.sql": "CREATE TABLE dbo.T (\n"
                 "    Id int NOT NULL,\n"
                 "    g geography NULL CONSTRAINT CK_inline CHECK (g.Lat < 80),\n"
                 "    h hierarchyid NULL, p geometry NULL, q geometry NULL,\n"
                 "    CONSTRAINT CK_lat CHECK (g.Lat > 0),\n"
                 "    CONSTRAINT CK_srid CHECK (g.STSrid = 4326),\n"
                 "    CONSTRAINT CK_valid CHECK ([g].STIsValid() = 1),\n"
                 "    CONSTRAINT CK_level CHECK ([H].GetLevel() < 4),\n"
                 "    CONSTRAINT CK_str CHECK (h.ToString() <> '/'),\n"
                 "    CONSTRAINT CK_same CHECK (p.STX >= 0 AND p.STY >= 0),\n"
                 "    CONSTRAINT CK_dist CHECK (g.STDistance(geography::Point(1, 2, 4326)) < 100000),\n"
                 "    CONSTRAINT CK_static CHECK (geography::Point(1, 2, 4326).Lat < Id),\n"
                 "    CONSTRAINT CK_and_column CHECK (g.Lat > 0 AND Id > 0),\n"
                 "    CONSTRAINT CK_two CHECK (p.STX < q.STX),\n"
                 "    CONSTRAINT CK_chain CHECK (p.STBuffer(1).STArea() > Id),\n"
                 "    CONSTRAINT CK_qualified CHECK (T.Id > 0));",
        "b.sql": "ALTER TABLE dbo.T ADD CONSTRAINT CK_added CHECK (q.STArea() >= 0);"})

    checks = facts(snapshot, "Db.dbo.T")["check_constraints"]
    # As sys.check_constraints.parent_column_id records each on SQL Server 2022: the one
    # column the condition uses, or none where it uses two.
    assert {c["name"]: c["column"] for c in checks} == {
        "CK_inline": "g", "CK_lat": "g", "CK_srid": "g", "CK_valid": "g", "CK_level": "h", "CK_str": "h",
        "CK_same": "p", "CK_dist": "g", "CK_static": "Id", "CK_and_column": None, "CK_two": None,
        "CK_chain": None, "CK_qualified": "Id", "CK_added": "q"}


# ---------------------------------------------------------------- 4: alias and CTE names elsewhere

@pytest.mark.parametrize("text, expected", [
    ("SELECT * FROM Product AS product;", [("Product", False)]),
    ("UPDATE product SET Price = 1 FROM Product product;", [("Product", True)]),
    ("DELETE stock FROM Stock AS stock WHERE stock.Qty = 0;", [("Stock", True)]),
    ("WITH Orders AS (SELECT 1 AS a) SELECT * FROM Orders;\nSELECT * FROM Orders;", [("Orders", False)]),
    ("WITH Stock AS (SELECT * FROM dbo.A) SELECT * FROM Stock;\nDELETE FROM Stock;",
     [("dbo.A", False), ("Stock", True)]),
    ("SELECT * FROM dbo.A AS Invoice;\nINSERT INTO Invoice (Id) VALUES (1);", [("dbo.A", False), ("Invoice", True)]),
    ("SELECT * FROM dbo.A Ledger;\nUPDATE Ledger SET v = 1;", [("dbo.A", False), ("Ledger", True)]),
    ("SELECT (SELECT COUNT(*) FROM dbo.A AS Audit) AS n FROM Audit;", [("dbo.A", False), ("Audit", False)]),
    ("SELECT * FROM dbo.A AS Bin JOIN Bin AS b ON b.Id = Bin.Id;", [("dbo.A", False), ("Bin", False)]),
    ("CREATE PROCEDURE dbo.uP AS\nBEGIN\n    SELECT * FROM dbo.A AS Queue;\n    TRUNCATE TABLE Queue;\n"
     "    MERGE INTO Queue AS t USING dbo.B AS s ON t.Id = s.Id WHEN MATCHED THEN DELETE;\nEND",
     [("dbo.A", False), ("Queue", True), ("Queue", True), ("dbo.B", False)]),
], ids=["own alias", "update through own alias", "delete through own alias", "cte in another statement",
        "cte then delete", "alias then insert", "alias then update", "alias in a subquery", "alias then joined",
        "in a procedure"])
def test_ac4_a_name_that_is_an_alias_or_cte_elsewhere_is_still_a_reference(text, expected):
    found = references.find(parser.parse("t", text, 160, True), {"int"}, {"dbo"})

    assert sorted((".".join(f.parts), f.write) for f in found) == sorted(expected)


@pytest.mark.parametrize("text, expected", [
    ("WITH c AS (SELECT 1 AS a) SELECT * FROM c WHERE EXISTS (SELECT 1 FROM c);", []),
    ("WITH a AS (SELECT 1 AS x), b AS (SELECT x FROM a) SELECT * FROM b;", []),
    ("WITH r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r WHERE n < 5) SELECT * FROM r;", []),
    ("UPDATE p SET Price = 1 FROM dbo.Product AS p WHERE EXISTS (SELECT 1 FROM dbo.B AS b WHERE b.Id = p.Id);",
     ["dbo.Product", "dbo.B"]),
    ("UPDATE d SET x = 1 FROM (SELECT x FROM dbo.A) AS d;", ["dbo.A"]),
    ("WITH c AS (SELECT * FROM dbo.A) INSERT INTO dbo.T SELECT * FROM c;", ["dbo.A", "dbo.T"]),
], ids=["cte in a subquery", "cte in a later cte", "recursive cte", "update through alias", "derived table",
        "cte into insert"])
def test_ac4_guard_a_name_that_is_an_alias_or_cte_in_scope_is_not_a_reference(text, expected):
    found = references.find(parser.parse("t", text, 160, True), {"int"}, {"dbo"})

    assert sorted(".".join(f.parts) for f in found) == sorted(expected)


def test_ac4_a_batch_records_a_table_aliased_as_itself(engagement, tmp_path):
    snapshot = extract(engagement, tmp_path, {
        "a.sql": "CREATE TABLE dbo.Product (Id int NOT NULL);",
        "q.sql": "UPDATE product SET Id = 1 FROM Product product;"})

    assert [(r["resolved"], r["write"]) for r in facts(snapshot, "batch:Db/q.sql")["references"]] == [
        ("Db.dbo.Product", True)]


# ---------------------------------------------------------------- 5: sp_update_job @start_step_id

JOB_SCRIPT = (
    "DECLARE @jobId binary(16), @otherId binary(16), @rc int, @s int\n"
    "EXEC msdb.dbo.sp_add_job @job_name = N'Load', @job_id = @jobId OUTPUT\n"
    "EXEC msdb.dbo.sp_add_job @job_name = N'Other', @job_id = @otherId OUTPUT\n"
    "EXEC msdb.dbo.sp_add_jobstep @job_id = @jobId, @step_id = 1, @step_name = N'a', @command = N'SELECT 1'\n"
    "EXEC msdb.dbo.sp_add_jobstep @job_id = @jobId, @step_id = 2, @step_name = N'b', @command = N'SELECT 2'\n"
    "EXEC msdb.dbo.sp_add_jobstep @job_id = @jobId, @step_id = 3, @step_name = N'c', @command = N'SELECT 3'\n")
UPDATE_LINE = 7


def assumed_start_step(job):
    return [a for a in job.get("assumed_values", []) if a["property"] == "start_step_id"]


@pytest.mark.parametrize("call, step", [
    ("EXEC msdb.dbo.sp_update_job @job_id = @jobId, @start_step_id = 3", 3),
    ("EXEC msdb.dbo.sp_update_job @job_name = N'Load', @start_step_id = 2", 2),
    ("EXEC @rc = msdb.dbo.sp_update_job @start_step_id = 3, @job_id = @jobId", 3),
    ("BEGIN\n    EXEC msdb.dbo.sp_update_job @job_id = @jobId, @start_step_id = 2\nEND", 2),
], ids=["by job id", "by job name", "with a return code", "in a block"])
def test_ac5_sp_update_job_sets_the_start_step(engagement, tmp_path, call, step):
    snapshot = extract(engagement, tmp_path, {"j.sql": JOB_SCRIPT + call})

    job, other = facts(snapshot, "agent_job:Load"), facts(snapshot, "agent_job:Other")
    assert job["start_step"] == step
    assert job["not_interpreted"] == []
    assert assumed_start_step(job) == []          # read from the script, no longer assumed
    assert other["start_step"] == 1 and len(assumed_start_step(other)) == 1


def test_ac5_another_change_in_the_same_call_is_still_listed(engagement, tmp_path):
    snapshot = extract(engagement, tmp_path, {
        "j.sql": JOB_SCRIPT + "EXEC msdb.dbo.sp_update_job @job_id = @jobId, @start_step_id = 2, @enabled = 0, "
                              "@description = N'Password=Zebra9!;'"})

    job = facts(snapshot, "agent_job:Load")
    assert job["start_step"] == 2
    assert job["enabled"] is True and job["description"] is None
    listed = [(n["line"], n["procedure"]) for n in job["not_interpreted"]]
    assert listed == [(UPDATE_LINE, "sp_update_job")]
    assert "Zebra9" not in json.dumps(job["not_interpreted"])


@pytest.mark.parametrize("procedure, arguments", [
    ("sp_update_job", "@job_id = @jobId, @enabled = 0"),
    ("sp_update_job", "@job_name = N'Load', @new_name = N'Load 2'"),
    ("sp_update_job", "@job_id = @jobId, @start_step_id = @s"),
    ("sp_update_job", "@job_name = N'Elsewhere', @start_step_id = 2"),
    ("sp_update_jobstep", "@job_id = @jobId, @step_id = 2, @command = N'SELECT 9'"),
], ids=["enabled", "renamed", "unreadable start step", "a job not created here", "a step"])
def test_ac5_guard_other_updates_are_listed_and_leave_the_start_step(engagement, tmp_path, procedure, arguments):
    snapshot = extract(engagement, tmp_path, {"j.sql": f"{JOB_SCRIPT}EXEC msdb.dbo.{procedure} {arguments}"})

    job = facts(snapshot, "agent_job:Load")
    assert job["start_step"] == 1 and len(assumed_start_step(job)) == 1
    assert [(n["line"], n["procedure"]) for n in job["not_interpreted"]] == [(UPDATE_LINE, procedure)]


# ---------------------------------------------------------------- 6: files that do not parse

@pytest.mark.parametrize("text", [
    "SELECT * FROM dbo.T WHERE (;\n",
    "CREATE TABLE dbo.Broken (Id int,, B int);\n",
    "UPDATE dbo.T SET A = 1;\nGO\nSELECT 'Password=Zebra9!;\n",
    "EXEC msdb.dbo.sp_add_job @job_name = ;\n",
], ids=["query", "data definition", "unterminated string", "job call"])
def test_ac6_a_file_that_does_not_parse_is_a_query_batch_without_references(engagement, tmp_path, text):
    snapshot = extract(engagement, tmp_path, {"a.sql": "CREATE TABLE dbo.T (A int);", "bad.sql": text})

    entry = roles(snapshot)["Db/bad.sql"]
    assert entry["role"] == folders.DID_NOT_PARSE and entry["reason"]
    assert snapshot.has("batch:Db/bad.sql")
    assert snapshot.get("batch:Db/bad.sql").kind == "query_batch"
    batch = facts(snapshot, "batch:Db/bad.sql")
    assert (batch["database"], batch["source_text"]) == ("Db", text)
    unavailable = batch["references_unavailable"]
    reasons = [unavailable] if isinstance(unavailable, str) else [r["reason"] for r in unavailable]
    assert reasons and all("pars" in r.casefold() for r in reasons)
    assert not batch.get("references")
    if "Zebra9" in text:                      # its text can leave the catalog, so its secrets are marked
        assert batch["secrets"]
    assert snapshot.has("Db.dbo.T") and jobs_in(snapshot) == []
    listed = engine.extraction_findings(snapshot)["folders"]["files"]
    assert entry in listed


@pytest.mark.slow
def test_ac6_beside_a_live_server_a_file_that_does_not_parse_is_a_query_batch(engagement, tmp_path):
    (tmp_path / "bad.sql").write_text("SELECT FROM WHERE;\n", encoding="utf-8")

    snapshot = engine.extract(engagement, sandbox_server(), [engine.Folder(tmp_path, "RetailSample")])

    assert roles(snapshot)["RetailSample/bad.sql"]["role"] == folders.DID_NOT_PARSE
    assert snapshot.has("batch:RetailSample/bad.sql")
    batch = facts(snapshot, "batch:RetailSample/bad.sql")
    assert batch["references_unavailable"] and batch["dependency_cross_check"]["status"] == "not run"


# ---------------------------------------------------------------- Amendment A, 6: no batch stops a run

@pytest.mark.slow
@pytest.mark.parametrize("text", [
    "SELECT 1 AS a;\nSELECT 'never closed FROM dbo.T;\n",
    'SELECT "never closed FROM dbo.T;\n',
    "SELECT [never closed FROM dbo.T;\n",
    "SELECT 1 AS a;\n/* never closed\nSELECT 2 AS b;\n",
    "SELECT 1 AS a;\nSELECT 2 \\ 1;\n",
    ":setvar name Reporting\n:r .\\other_script.sql\nGO\n",
], ids=["string", "quoted identifier", "bracket", "comment", "backslash", "sqlcmd"])
def test_ac6a_a_batch_the_lexer_cannot_read_stops_no_run_and_is_manual_work(engagement, tmp_path, text):
    source = tmp_path / "in"
    source.mkdir()
    (source / "a.sql").write_text("CREATE TABLE dbo.T (A int NOT NULL);", encoding="utf-8")
    (source / "v.sql").write_text("CREATE VIEW dbo.vGood AS SELECT A FROM dbo.T;", encoding="utf-8")
    (source / "bad.sql").write_text(text, encoding="utf-8")

    result = engine.preview_run(engagement, None, ["batch:Db/bad.sql", "Db.dbo.vGood"], tmp_path / "out",
                                [engine.Folder(source, "Db")], DB)

    bad, view = result.artefacts
    assert bad.manual_items and bad.file.is_file()
    assert view.layer1.passed and not view.manual_items and view.file.is_file()
    items = {i["name"]: i for i in json.loads(result.report_data_path.read_text(encoding="utf-8"))["artefacts"]}
    assert {c["status"] for c in items["batch:Db/bad.sql"]["constructs"]} == {"manual work"}
    kept = facts(engine.read_snapshot(engagement, result.snapshot_id), "batch:Db/bad.sql")
    assert kept["source_text"] == text


@pytest.mark.parametrize("text", [
    "SELECT 1 AS a;\nSELECT 'zq7secret\n",
    "SELECT A FROM dbo.T WHERE A = 1 zq7secret;\n",
    "CREATE LOGIN u WITH PASSWORD 'zq7secret';\n",
    "SELECT 1 AS a;\n/* zq7secret\n",
], ids=["unclosed string", "stray word", "stray literal", "unclosed comment"])
def test_ac6a_the_reasons_quote_nothing_and_say_the_text_did_not_parse(engagement, tmp_path, text):
    snapshot = extract(engagement, tmp_path, {"bad.sql": text})

    batch = facts(snapshot, "batch:Db/bad.sql")
    unavailable, check = batch["references_unavailable"], batch["dependency_cross_check"]
    assert unavailable and "zq7" not in json.dumps(unavailable)
    assert "pars" in json.dumps(unavailable).casefold()
    assert check["status"] == "not run"
    assert "pars" in check["reason"].casefold() and "parsed from a file" not in check["reason"]
    assert "zq7" not in json.dumps(check)


# ---------------------------------------------------------------- Amendment A, 3: table-qualified columns

def test_ac3a_a_table_qualified_column_keeps_its_column_beside_a_column_named_as_the_table(engagement, tmp_path):
    snapshot = extract(engagement, tmp_path, {
        "a.sql": "CREATE TYPE dbo.PhoneNo FROM varchar(20);",
        "b.sql": "CREATE TABLE dbo.Phone (Id int NOT NULL, Number int NULL, Phone dbo.PhoneNo NULL,\n"
                 "    CONSTRAINT CK_typed CHECK (Phone.Number > 0),\n"
                 "    CONSTRAINT CK_typed_two CHECK (Phone.Number > Phone.Id));",
        "c.sql": "CREATE TABLE dbo.Gauge (Reading int NOT NULL, Gauge AS (Reading * 2) PERSISTED,\n"
                 "    CONSTRAINT CK_computed CHECK (Gauge.Reading > 0));"})

    checks = facts(snapshot, "Db.dbo.Phone")["check_constraints"] + facts(snapshot, "Db.dbo.Gauge")["check_constraints"]
    # What extraction recorded before this change (the server records no column for CK_typed).
    assert {c["name"]: c["column"] for c in checks} == {"CK_typed": "Number", "CK_typed_two": None,
                                                        "CK_computed": "Reading"}


# ---------------------------------------------------------------- Amendment A, 5: only a certain sp_update_job

UPDATE = "EXEC msdb.dbo.sp_update_job @job_id = @jobId, @start_step_id = 2"


@pytest.mark.parametrize("tail", [
    f"SELECT @jobId AS id\nSET @s = 1\n{UPDATE}",
    "SET @jobId = NULL\nEXEC msdb.dbo.sp_update_job @job_name = N'Load', @start_step_id = 2",
    f"IF @rc <> 0\n    PRINT N'failed'\n{UPDATE}",
    f"BEGIN TRY\n    PRINT N'x'\nEND TRY\nBEGIN CATCH\n    THROW\nEND CATCH\n{UPDATE}",
], ids=["variable only read", "by name after the variable changed", "after an IF", "after a TRY"])
def test_ac5a_a_certain_call_sets_the_start_step(engagement, tmp_path, tail):
    snapshot = extract(engagement, tmp_path, {"j.sql": JOB_SCRIPT + tail})

    job = facts(snapshot, "agent_job:Load")
    assert job["start_step"] == 2 and job["not_interpreted"] == []


def test_ac5a_the_first_step_can_be_set_again(engagement, tmp_path):
    script = JOB_SCRIPT.replace("@job_name = N'Load',", "@job_name = N'Load', @start_step_id = 2,")

    snapshot = extract(engagement, tmp_path,
                       {"j.sql": script + "EXEC msdb.dbo.sp_update_job @job_id = @jobId, @start_step_id = 1"})

    job = facts(snapshot, "agent_job:Load")
    assert job["start_step"] == 1 and job["not_interpreted"] == []


@pytest.mark.parametrize("tail", [
    "EXEC msdb.dbo.sp_update_job @job_name = N'Load', @job_id = @jobId, @start_step_id = 2",
    f"SELECT @jobId = job_id FROM msdb.dbo.sysjobs WHERE name = N'Elsewhere'\n{UPDATE}",
    f"SET @jobId = @otherId\n{UPDATE}",
    f"IF @rc = 0 SELECT TOP (1) @jobId = job_id FROM msdb.dbo.sysjobs\n{UPDATE}",
    f"EXEC msdb.dbo.sp_add_job @job_name = N'Third', @job_id = @jobId OUTPUT\n{UPDATE}",
    f"EXEC msdb.dbo.sp_add_job @job_name = @who, @job_id = @jobId OUTPUT\n{UPDATE}",
    f"IF @rc = 0\n    {UPDATE}",
    f"IF @rc = 0\nBEGIN\n    {UPDATE}\nEND",
    f"IF @rc = 0\n    PRINT N'ok'\nELSE\n    {UPDATE}",
    f"WHILE @rc > 0\nBEGIN\n    {UPDATE}\n    SET @rc = @rc - 1\nEND",
    f"BEGIN TRY\n    {UPDATE}\nEND TRY\nBEGIN CATCH\n    THROW\nEND CATCH",
    f"BEGIN TRY\n    PRINT N'x'\nEND TRY\nBEGIN CATCH\n    {UPDATE}\nEND CATCH",
    "EXEC [OtherSrv].msdb.dbo.sp_update_job @job_name = N'Load', @start_step_id = 2",
    "EXEC msdb.dbo.sp_update_job @job_id = @jobId, @start_step_id = 0",
    "EXEC msdb.dbo.sp_update_job @job_id = @jobId, @start_step_id = 4",
    "EXEC msdb.dbo.sp_update_job @job_name = N'Load', @start_step_id = -1",
    "EXEC msdb.dbo.sp_update_job @job_name = N'Other', @start_step_id = 2",
], ids=["name and id", "id selected", "id set", "id selected in an IF", "id taken by another job",
        "id taken by an unread job", "if", "if block", "else", "while", "try", "catch", "linked server", "step 0",
        "step past the last", "negative step", "job without steps"])
def test_ac5a_an_uncertain_call_leaves_the_start_step_and_is_listed(engagement, tmp_path, tail):
    script = JOB_SCRIPT.replace("@s int\n", "@s int, @who sysname\n") + tail
    line = script.count("\n", 0, script.index("sp_update_job")) + 1

    snapshot = extract(engagement, tmp_path, {"j.sql": script})

    for name in ("Load", "Other"):
        job = facts(snapshot, f"agent_job:{name}")
        assert job["start_step"] == 1 and len(assumed_start_step(job)) == 1, name
    assert (line, "sp_update_job") in [(n["line"], n["procedure"])
                                       for n in facts(snapshot, "agent_job:Load")["not_interpreted"]]


# ---------------------------------------------------------------- Amendment A, 4: functions and ODBC joins

@pytest.mark.parametrize("text, expected", [
    ("SELECT Sales.fnTotal(1); SELECT * FROM dbo.Orders AS sales;", ["Sales.fnTotal", "dbo.Orders"]),
    ("SELECT * FROM Sales.fnRows(1) AS r; SELECT * FROM dbo.Orders AS sales;", ["Sales.fnRows", "dbo.Orders"]),
    ("WITH util AS (SELECT 1 AS a) SELECT * FROM util;\nSELECT util.fnClean(N'x') AS c;", ["util.fnClean"]),
    ("SELECT util.fnClean(N'x') AS c FROM dbo.Orders AS o WHERE EXISTS (SELECT 1 FROM dbo.S AS util);",
     ["util.fnClean", "dbo.Orders", "dbo.S"]),
    ("SELECT * FROM dbo.T AS stock;\nSELECT * FROM dbo.Orders AS o CROSS APPLY Stock.fnLots(o.Id) AS l;",
     ["dbo.T", "dbo.Orders", "Stock.fnLots"]),
], ids=["scalar beside an alias", "table function beside an alias", "scalar beside a CTE",
        "alias in a subquery only", "applied table function"])
def test_ac4a_an_alias_or_cte_name_does_not_hide_a_schema_qualified_function(text, expected):
    # The database has dbo and the schema each qualified function is in.
    schemas = {"dbo"} | {name.split(".")[0].casefold() for name in expected}
    found = references.find(parser.parse("t", text, 160, True), {"int"}, schemas)

    assert sorted(".".join(f.parts) for f in found) == sorted(expected)


@pytest.mark.parametrize("text", [
    "SELECT x.value('(/a)[1]', 'int') FROM dbo.T;",
    "SELECT c.value('.', 'int') FROM dbo.T AS t CROSS APPLY t.x.nodes('/a') AS n(c);",
    "SELECT x.value('.', 'int') FROM dbo.T AS x;",
], ids=["column", "rowset column", "column named as the alias"])
def test_ac4a_guard_a_method_on_a_column_of_an_alias_in_scope_is_not_a_reference(text):
    found = references.find(parser.parse("t", text, 160, True), {"int"}, {"dbo"})

    assert [".".join(f.parts) for f in found] == ["dbo.T"]


@pytest.mark.parametrize("text, never_written", [
    ("DELETE a FROM {oj dbo.T a LEFT OUTER JOIN dbo.S b ON a.i = b.i};", "dbo.S"),
    ("UPDATE b SET x = 1 FROM {oj dbo.T AS a RIGHT OUTER JOIN dbo.S AS b ON a.i = b.i};", "dbo.T"),
    ("SELECT a.i, b.i FROM {oj dbo.T a FULL OUTER JOIN dbo.S b ON a.i = b.i};", "dbo.S"),
], ids=["delete", "update", "select"])
def test_ac4a_an_alias_declared_inside_an_odbc_join_is_an_alias(text, never_written):
    found = references.find(parser.parse("t", text, 160, True), {"int"}, {"dbo"})

    assert {".".join(f.parts) for f in found} == {"dbo.T", "dbo.S"}
    assert not [f for f in found if f.write and ".".join(f.parts) == never_written]


# ---------------------------------------------------------------- Amendment A, 2: EXEC @procedureVariable

RUN_VARIABLE = "DECLARE @p sysname = N'msdb.dbo.sp_add_job', @rc int;\nEXEC @rc = @p @job_name = N'Ghost';"


@pytest.mark.parametrize("text, role", [
    (RUN_VARIABLE, folders.QUERY_BATCH),
    ("DECLARE @p sysname = N'dbo.uDo';\nIF @p IS NOT NULL\nBEGIN\n    EXEC @p;\nEND", folders.QUERY_BATCH),
    ("CREATE PROCEDURE dbo.uRun @p sysname AS\nEXEC @p;", folders.DATA_DEFINITION),
], ids=["batch", "in a block", "in a procedure"])
def test_ac2a_a_procedure_variable_does_not_abort_extraction(engagement, tmp_path, text, role):
    snapshot = extract(engagement, tmp_path, {"q.sql": text})

    assert roles(snapshot)["Db/q.sql"]["role"] == role
    assert jobs_in(snapshot) == []


def test_ac2a_in_a_job_script_a_procedure_variable_is_not_a_job_call(engagement, tmp_path):
    snapshot = extract(engagement, tmp_path,
                       {"j.sql": f"EXEC msdb.dbo.sp_add_job @job_name = N'Real';\n{RUN_VARIABLE}"})

    assert roles(snapshot)["Db/j.sql"]["role"] == folders.JOB_SCRIPT
    assert jobs_in(snapshot) == ["agent_job:Real"]
    assert facts(snapshot, "agent_job:Real")["not_interpreted"] == []


# ---------------------------------------------------------------- Amendment B, 6: no secret from an unreadable tail

READABLE = "SELECT 1 AS a;\nSELECT 2 AS b;\n"          # the lexer stops on line 3


@pytest.mark.slow
@pytest.mark.parametrize("tail", [
    "CREATE LOGIN u WITH PASSWORD = 'Zq9-made-up;\nSELECT zq9later;\n",
    "EXEC dbo.uConnect @connection = N'Server=s;Password=Zq9-made-up;\n-- zq9later\n",
    "/* the old password was Zq9-made-up\nzq9later\n",
    'SELECT "Password=Zq9-made-up;\nzq9later\n',
    "SELECT [Password=Zq9-made-up;\nzq9later\n",
    "\\ Password=Zq9-made-up\nSELECT zq9later;\n",
    ":r .\\Password=Zq9-made-up.sql\nSELECT zq9later;\n",
], ids=["password literal", "connection string", "comment", "quoted identifier", "bracket", "backslash", "sqlcmd"])
def test_ac6b_nothing_from_where_the_lexer_stops_is_written_out(engagement, tmp_path, tail):
    source = tmp_path / "in"
    source.mkdir()
    (source / "bad.sql").write_text(READABLE + tail, encoding="utf-8")
    out = tmp_path / "out"

    result = engine.preview_run(engagement, None, ["batch:Db/bad.sql"], out, [engine.Folder(source, "Db")], DB)

    [bad] = result.artefacts
    written = {p.relative_to(out).as_posix(): p.read_text(encoding="utf-8") for p in out.rglob("*")
               if p.is_file() and p != result.report_data_path}
    assert bad.file.relative_to(out).as_posix() in written
    written["report artefacts"] = json.dumps(
        json.loads(result.report_data_path.read_text(encoding="utf-8"))["artefacts"])
    assert [name for name, text in written.items() if "zq9" in text.casefold()] == []
    assert any("bad.sql" in item.reason and re.search(r"(?:line |L|sql:)3(?!\d)", item.reason)
               for item in bad.manual_items), [item.reason for item in bad.manual_items]


# ---------------------------------------------------------------- Amendment C, 5: more calls that may not apply

def last_update_line(script):
    return script.count("\n", 0, script.rindex("sp_update_job")) + 1


BY_NAME = "EXEC msdb.dbo.sp_update_job @job_name = N'Load', @start_step_id = 2"


@pytest.mark.parametrize("tail", [
    f"IF @rc <> 0 RETURN\n{UPDATE}",
    f"IF @rc <> 0\nBEGIN\n    PRINT N'x'\n    RETURN\nEND\n{UPDATE}",
    f"RETURN\n{UPDATE}",
    f"GOTO Done\n{UPDATE}\nDone:",
    f"BEGIN\n    GOTO Done\nEND\n{UPDATE}\nDone:",
    "EXEC Utility.dbo.sp_update_job @job_id = @jobId, @start_step_id = 2",
    "EXEC msdb.ops.sp_update_job @job_name = N'Load', @start_step_id = 2",
    "EXEC ops.sp_update_job @job_id = @jobId, @start_step_id = 2",
    "EXEC Utility..sp_update_job @job_name = N'Load', @start_step_id = 2",
    f"EXEC msdb.dbo.sp_update_job @job_id = @jobId, @new_name = N'Load 2'\n{UPDATE}",
    f"EXEC msdb.dbo.sp_update_job @job_name = N'Load', @new_name = N'Load 2'\n{BY_NAME}",
    f"EXEC msdb.dbo.sp_delete_job @job_name = N'Load'\n{UPDATE}",
    f"EXEC msdb.dbo.sp_delete_job @job_id = @jobId\n{BY_NAME}",
    f"GO\nEXEC msdb.dbo.sp_delete_job @job_name = N'Load'\nGO\n{BY_NAME}",
], ids=["conditional return", "return in a block", "return", "goto", "goto in a block", "another database",
        "another schema", "schema alone", "another database, no schema", "renamed by id", "renamed by name",
        "deleted by name", "deleted by id", "deleted in an earlier batch"])
def test_ac5c_a_call_that_may_not_run_or_reach_the_job_is_listed(engagement, tmp_path, tail):
    script = JOB_SCRIPT + tail

    snapshot = extract(engagement, tmp_path, {"j.sql": script})

    job = facts(snapshot, "agent_job:Load")
    assert job["start_step"] == 1 and len(assumed_start_step(job)) == 1
    assert (last_update_line(script), "sp_update_job") in [(n["line"], n["procedure"]) for n in job["not_interpreted"]]


@pytest.mark.parametrize("tail", [
    "EXEC sp_update_job @job_id = @jobId, @start_step_id = 2",
    "EXEC dbo.sp_update_job @job_id = @jobId, @start_step_id = 2",
    "EXEC msdb..sp_update_job @job_id = @jobId, @start_step_id = 2",
    "EXEC MSDB.DBO.sp_update_job @job_id = @jobId, @start_step_id = 2",
    f"{UPDATE}\nRETURN",
    f"{UPDATE}\nGOTO Done\nDone:",
    f"RETURN\nGO\n{BY_NAME}",
    f"GOTO Done\nDone:\nGO\n{BY_NAME}",
    f"EXEC msdb.dbo.sp_update_job @job_id = @otherId, @new_name = N'Other 2'\n{UPDATE}",
    f"EXEC msdb.dbo.sp_delete_job @job_name = N'Other'\n{UPDATE}",
], ids=["unqualified", "dbo", "msdb default schema", "upper case", "return after", "goto after",
        "return in an earlier batch", "goto in an earlier batch", "another job renamed", "another job deleted"])
def test_ac5c_a_certain_call_still_sets_the_start_step(engagement, tmp_path, tail):
    script = JOB_SCRIPT + tail

    snapshot = extract(engagement, tmp_path, {"j.sql": script})

    job = facts(snapshot, "agent_job:Load")
    assert job["start_step"] == 2 and assumed_start_step(job) == []
    assert last_update_line(script) not in [n["line"] for n in job["not_interpreted"]]


CHECK_RC = "IF (@@ERROR <> 0 OR @r <> 0) GOTO QuitWithRollback\n"
SSMS_JOB = (
    "BEGIN TRANSACTION\n"
    "DECLARE @r int\n"
    "SELECT @r = 0\n"
    "IF NOT EXISTS (SELECT name FROM msdb.dbo.syscategories WHERE name = N'Nightly' AND category_class = 1)\n"
    "BEGIN\n"
    "EXEC @r = msdb.dbo.sp_add_category @class = N'JOB', @type = N'LOCAL', @name = N'Nightly'\n"
    f"{CHECK_RC}"
    "END\n"
    "DECLARE @jobId binary(16)\n"
    "EXEC @r = msdb.dbo.sp_add_job @job_name = N'Load', @job_id = @jobId OUTPUT\n"
    f"{CHECK_RC}"
    "EXEC @r = msdb.dbo.sp_add_jobstep @job_id = @jobId, @step_id = 1, @step_name = N'a', @command = N'SELECT 1'\n"
    f"{CHECK_RC}"
    "EXEC @r = msdb.dbo.sp_add_jobstep @job_id = @jobId, @step_id = 2, @step_name = N'b', @command = N'SELECT 2'\n"
    f"{CHECK_RC}"
    "EXEC @r = msdb.dbo.sp_update_job @job_id = @jobId, @start_step_id = 2\n"
    f"{CHECK_RC}"
    "EXEC @r = msdb.dbo.sp_add_jobserver @job_id = @jobId, @server_name = N'(local)'\n"
    f"{CHECK_RC}"
    "COMMIT TRANSACTION\n"
    "GOTO EndSave\n"
    "QuitWithRollback:\n"
    "    IF (@@TRANCOUNT > 0) ROLLBACK TRANSACTION\n"
    "EndSave:\n"
    "GO\n")


@pytest.mark.parametrize("script", [
    SSMS_JOB,
    "IF EXISTS (SELECT 1 FROM msdb.dbo.sysjobs WHERE name = N'Load')\n"
    f"    EXEC msdb.dbo.sp_delete_job @job_name = N'Load'\nGO\n{SSMS_JOB}",
    SSMS_JOB.replace("N'Load'", "N'First'") + SSMS_JOB,
], ids=["as scripted", "dropped and created again", "second job of the script"])
def test_ac5c_the_usual_ssms_script_still_sets_the_start_step(engagement, tmp_path, script):
    snapshot = extract(engagement, tmp_path, {"j.sql": script})

    job = facts(snapshot, "agent_job:Load")
    assert job["start_step"] == 2 and job["not_interpreted"] == []


# ---------------------------------------------------------------- Amendment C, 6: the parser's line count

@pytest.mark.slow
@pytest.mark.parametrize("text, line", [
    ("SELECT 1 AS a;\rSELECT 2 AS b;\rSELECT 'Zq9-made-up;\r", 3),
    ("SELECT 1 AS a;\r\nSELECT 2 AS b;\rSELECT 3 AS c;\nSELECT 'Zq9-made-up;\r\nSELECT 4;\r", 4),
    ("SELECT 1 AS a;\r\r\nSELECT 2 AS b;\n/* Zq9-made-up\rzq9later\r", 4),
    ("SELECT 1 AS a;\n\rSELECT 2 AS b;\r\\ Zq9-made-up\r", 4),
], ids=["lone CR", "mixed", "comment", "line feed then return"])
def test_ac6c_the_line_where_the_lexer_stops_is_counted_as_the_parser_counts(engagement, tmp_path, text, line):
    source = tmp_path / "in"
    source.mkdir()
    (source / "bad.sql").write_bytes(text.encode("utf-8"))
    out = tmp_path / "out"

    result = engine.preview_run(engagement, None, ["batch:Db/bad.sql"], out, [engine.Folder(source, "Db")], DB)

    [bad] = result.artefacts
    assert any("bad.sql" in item.reason and re.search(rf"(?:line |L|sql:){line}(?!\d)", item.reason)
               for item in bad.manual_items), [item.reason for item in bad.manual_items]
    assert "zq9" not in bad.file.read_text(encoding="utf-8").casefold()
