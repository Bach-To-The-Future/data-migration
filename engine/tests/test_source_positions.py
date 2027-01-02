"""Characters above U+FFFF (an emoji, a rare CJK character) before or inside T-SQL text change nothing that is read
from it (spec sections 3 and 4). ScriptDom counts UTF-16 code units and Python counts code points, so each such
character would shift everything sliced after it. Positions count code points, and only the parser module reads
ScriptDom's own."""
import ast
import pathlib
from typing import Any

import pytest

from migrt import cli, engine
from migrt.sources.sqlserver import extractor, folders

from conftest import RUN, sa_connection, sandbox_server
from lowering_helpers import lower_source_text, lower_text, parameter

# Each "§" in a template below stands for one character: an ordinary one as written, or one above U+FFFF.
WIDE = "🚀𠮷𝔸"


def widen(template: str) -> str:
    parts = template.split("§")
    return parts[0] + "".join(WIDE[i % len(WIDE)] + part for i, part in enumerate(parts[1:]))


def narrow(value) -> Any:
    """The value with every character above U+FFFF replaced by the ordinary one."""
    if isinstance(value, str):
        return "".join("§" if ord(c) > 0xFFFF else c for c in value)
    if isinstance(value, dict):
        return {k: narrow(v) for k, v in value.items()}
    if isinstance(value, list):
        return [narrow(v) for v in value]
    return value


def from_folder(path, files: dict[str, str]):
    path.mkdir()
    for name, text in files.items():
        (path / name).write_text(text, encoding="utf-8")
    return extractor.extract(None, [], time_zone="UTC", folder_inputs=(folders.FolderInput(path, "Db"),),
                             settings=extractor.Settings({"Db": "Latin1_General_CI_AS"}, "2022", {"Db": 160},
                                                         "us_english"))


def facts(snapshot, identity):
    return {f.name: f.value for f in snapshot.get(identity).facts}


# ---------------------------------------------------------------- 1: extraction

OBJECTS = """-- §§§ orders §§§§
CREATE TABLE dbo.T (
    A int IDENTITY(-1,-1) NOT NULL,
    B nvarchar(20) NULL CONSTRAINT DF_B DEFAULT (N'§b'),
    C int NOT NULL CONSTRAINT DF_C DEFAULT (-1),
    D AS (CONCAT(B, N'§d')),
    E int NULL CONSTRAINT CK_E CHECK (E <> -1),
    F int NULL
);
GO
/* §§§§§ */
ALTER TABLE dbo.T ADD CONSTRAINT DF_F DEFAULT 100 FOR F;
ALTER TABLE dbo.T ADD CONSTRAINT CK_F CHECK (F > -5 AND B <> N'§');
GO
-- §§
CREATE VIEW dbo.V AS SELECT N'§' AS x, T.A FROM dbo.T;
GO
-- §§§
CREATE PROCEDURE dbo.P @s nvarchar(10) = N'§y', @n int = -12 AS SELECT @n AS n, N'§' AS s;
GO
CREATE FUNCTION dbo.Fn (@k int = 4271) RETURNS int AS BEGIN RETURN @k /* § */ END
"""


def test_criterion_1_extraction_reads_the_same_facts_whatever_characters_come_before(tmp_path):
    plain = from_folder(tmp_path / "plain", {"a.sql": OBJECTS})
    wide = from_folder(tmp_path / "wide", {"a.sql": widen(OBJECTS)})

    columns = {c["name"]: c for c in facts(wide, "Db.dbo.T")["columns"]}
    assert (columns["A"]["identity_seed"], columns["A"]["identity_increment"]) == (-1, -1)
    assert narrow(columns["B"]["default"]["definition"]) == "(N'§b')"
    assert columns["C"]["default"]["definition"] == "(-1)"
    assert narrow(columns["D"]["computed_expression"]) == "(CONCAT(B, N'§d'))"
    assert columns["F"]["default"]["definition"] == "100"
    checks = {c["name"]: narrow(c["definition"]) for c in facts(wide, "Db.dbo.T")["check_constraints"]}
    assert checks == {"CK_E": "E <> -1", "CK_F": "F > -5 AND B <> N'§'"}
    assert [narrow(p["default"]) for p in facts(wide, "Db.dbo.P")["parameters"]] == ["N'§y'", "-12"]
    assert [p["default"] for p in facts(wide, "Db.dbo.Fn")["parameters"]] == ["4271"]

    for name in ("columns", "check_constraints"):
        assert narrow(facts(wide, "Db.dbo.T")[name]) == facts(plain, "Db.dbo.T")[name], name
    for module in ("Db.dbo.V", "Db.dbo.P", "Db.dbo.Fn"):
        found, expected = facts(wide, module), facts(plain, module)
        assert narrow(found["source_text"]) == expected["source_text"], module
        assert narrow(found.get("parameters")) == expected.get("parameters"), module
    text = facts(wide, "Db.dbo.Fn")["source_text"]
    assert text.startswith("CREATE FUNCTION dbo.Fn") and narrow(text).rstrip().endswith("/* § */ END")


@pytest.mark.slow
def test_criterion_1_a_live_modules_parameter_defaults_are_read_whatever_characters_come_before(engagement):
    database = f"MigrtPositionsTest_{RUN}"
    drop = (f"IF DB_ID(N'{database}') IS NOT NULL BEGIN ALTER DATABASE [{database}] SET SINGLE_USER WITH ROLLBACK "
            f"IMMEDIATE; DROP DATABASE [{database}]; END")
    with sa_connection() as master:
        master.query(drop)
        master.query(f"CREATE DATABASE [{database}]")
    try:
        with sa_connection(database) as conn:
            conn.query(widen("-- §§§§§§§ header\nCREATE PROCEDURE dbo.uspWide /* §§ */ @s nvarchar(20) = N'§d', "
                             "@n int = -1573, @z int = 86 AS SELECT @s AS s, @n AS n, @z AS z"))
            conn.query("CREATE USER [migration_extractor] FOR LOGIN [migration_extractor]")
            conn.query("GRANT VIEW DEFINITION TO [migration_extractor]")
            conn.query("GRANT SELECT ON sys.sql_expression_dependencies TO [migration_extractor]")

        snapshot = engine.extract(engagement, sandbox_server(databases=(database,)))

        found = facts(snapshot, f"{database}.dbo.uspWide")
        assert [narrow(p["default"]) for p in found["parameters"]] == ["N'§d'", "-1573", "86"]
    finally:
        with sa_connection() as master:
            master.query(drop)


# ---------------------------------------------------------------- 2: lowering gives the source's text

VIEW = """-- 🚀𠮷🚀𠮷 header 𝔸
CREATE VIEW sales.vTest AS
SELECT N'a𠮷b🚀' AS Mark, -- note 🎯 after
       o.OrderId AS [Id 𝔸🚀],
       /* 𠮷 about the status */
       o.Status,
       FOOBAR(o.Status, N'🚀z') AS Odd
FROM sales.[Order] AS o WITH (NOLOCK, INDEX([ix🚀𝔸]))
"""

PROCEDURE = """-- 🚀🚀🚀 𠮷
CREATE PROCEDURE sales.uspTest @s varchar(20) = '𠮷x🚀', @n int = -7315 AS
/* 𝔸 step 🚀 */
DECLARE @t varchar(40) = 'q🚀r';
SELECT o.OrderId AS [Od𠮷], FOOBAR(@t, N'𝔸') AS Odd FROM sales.[Order] AS o WITH (INDEX([ix🚀])) OPTION (MAXDOP 3);
"""


def values(artefact) -> list:
    return [n.attrs["value"] for n in artefact.nodes() if n.kind == "literal" and "value" in n.attrs]


def texts(artefact) -> list[str]:
    return [n.attrs["text"] for n in artefact.nodes() if n.kind == "opaque_fragment"]


def comments(artefact) -> list[str]:
    return sorted(c for n in artefact.nodes() for c in n.comments)


def test_criterion_2_a_view_lowers_to_exactly_the_sources_text(corpus_snapshot):
    artefact, _ = lower_text(corpus_snapshot, VIEW)

    assert "a𠮷b🚀" in values(artefact)
    assert texts(artefact) == ["FOOBAR(o.Status, N'🚀z')"]
    assert [h["hint"] for h in artefact.hints] == ["NOLOCK", "INDEX([ix🚀𝔸])"]
    assert [n.attrs["output_name"] for n in artefact.nodes() if n.role == "output"] == [
        "Mark", "Id 𝔸🚀", "Status", "Odd"]
    assert comments(artefact) == sorted(["-- 🚀𠮷🚀𠮷 header 𝔸", "-- note 🎯 after", "/* 𠮷 about the status */"])
    annotated = {c: n.attrs.get("output_name") for n in artefact.nodes() for c in n.comments}
    assert annotated["-- note 🎯 after"] == "Mark"
    assert annotated["/* 𠮷 about the status */"] == "Status"


def test_criterion_2_a_procedure_lowers_to_exactly_the_sources_text(corpus_snapshot):
    artefact, _ = lower_text(corpus_snapshot, PROCEDURE, kind="procedure", name="uspTest",
                             parameters=[parameter("@s", "varchar", length=20), parameter("@n")])

    declared = {p.attrs["name"]: p.attrs["default"] for p in artefact.body.children_with("parameter")}
    assert declared == {"@s": "'𠮷x🚀'", "@n": "-7315"}
    assert "q🚀r" in values(artefact)
    assert texts(artefact) == ["FOOBAR(@t, N'𝔸')"]
    assert sorted(h["hint"] for h in artefact.hints) == ["INDEX([ix🚀])", "MAXDOP 3"]
    assert comments(artefact) == sorted(["-- 🚀🚀🚀 𠮷", "/* 𝔸 step 🚀 */"])


# ---------------------------------------------------------------- 3: secrets

SECRET = """
CREATE PROCEDURE sales.uspTest AS
DECLARE @password varchar(30), @other varchar(30);
SET @password = 'madeUp';
SET @other = 'stays as written';
"""


@pytest.mark.parametrize("count", [8, 13, 40])
def test_criterion_3_a_secret_after_a_header_of_wide_characters_is_still_marked(corpus_snapshot, count):
    header = "-- " + "§" * count

    plain, _ = lower_text(corpus_snapshot, header + SECRET, kind="procedure", name="uspTest")
    wide, _ = lower_text(corpus_snapshot, widen(header) + SECRET, kind="procedure", name="uspTest")

    def literals(artefact):
        return [n.attrs for n in artefact.nodes() if n.kind == "literal"]

    assert "madeUp" not in str(literals(wide))
    assert values(wide) == ["stays as written"]
    [setting] = [a["secret_setting"] for a in literals(wide) if "secret_setting" in a]
    assert wide.secret_settings == [setting]
    assert literals(wide) == literals(plain)


# ---------------------------------------------------------------- 4: positions count code points

def position(text: str, offset: int) -> tuple[int, int]:
    """The 1-based line and column of a code point offset."""
    before = text[:offset]
    return before.count("\n") + 1, offset - before.rfind("\n")


def assert_positions(artefact, text: str) -> None:
    for n in artefact.nodes():
        if n.span is None:
            continue
        s = n.span
        assert (s.start_line, s.start_column) == position(text, s.offset), (n.kind, s)
        assert (s.end_line, s.end_column) == position(text, s.offset + s.length), (n.kind, s)


def slices(artefact, text: str, kind: str) -> list[str]:
    return [text[n.position.offset:n.position.offset + n.position.length] for n in artefact.nodes() if n.kind == kind]


def test_criterion_4_a_nodes_offset_length_and_columns_locate_its_source(corpus_snapshot):
    text = ("/* 🚀𠮷𝔸 */ CREATE VIEW sales.vTest AS SELECT N'🚀𠮷' AS Mark, o.Status,\n"
            "  FOOBAR(N'𝔸', o.Status) AS Odd, N'after 🎯' AS [L𠮷st] FROM sales.[Order] AS o")

    artefact, _ = lower_text(corpus_snapshot, text)

    assert slices(artefact, text, "literal") == ["N'🚀𠮷' AS Mark", "N'after 🎯' AS [L𠮷st]"]
    assert slices(artefact, text, "column") == ["o.Status"]
    assert slices(artefact, text, "opaque_fragment") == ["FOOBAR(N'𝔸', o.Status) AS Odd"]
    assert slices(artefact, text, "read_table") == ["sales.[Order] AS o"]
    assert_positions(artefact, text)


def test_criterion_4_positions_in_a_script_of_several_batches_count_code_points(corpus_snapshot):
    text = ("-- 🚀🚀🚀\nDECLARE @a varchar(20) = '𠮷𠮷'; SET @a = '𝔸b';\nGO\n"
            "/* 🎯 */ SELECT N'🚀' AS x, o.OrderId FROM sales.[Order] AS o;\n")

    artefact, _ = lower_text(corpus_snapshot, text, kind="query_batch", name="wide")

    assert slices(artefact, text, "literal") == ["'𠮷𠮷'", "'𝔸b'", "N'🚀' AS x"]
    assert slices(artefact, text, "column") == ["o.OrderId"]
    assert_positions(artefact, text)


def test_criterion_4_the_parts_of_a_module_that_does_not_parse_are_located_in_code_points(corpus_snapshot):
    text = ("CREATE PROCEDURE sales.uspTest AS\nPRINT N'🚀🚀'; /* 𠮷 */ SELEKT N'𝔸' FROM;  SELECT N'🎯' AS one;\n"
            "-- 🚀\nSET @n = 2;")

    artefact, _ = lower_source_text(corpus_snapshot, text, kind="procedure")

    found = [n for n in artefact.nodes() if n.kind == "opaque_fragment"]
    assert slices(artefact, text, "opaque_fragment") == [n.attrs["text"] for n in found]
    assert [n.attrs["text"].split("\n")[-1] for n in found] == [
        "PRINT N'🚀🚀'; /* 𠮷 */", "SELEKT N'𝔸' FROM;", "SELECT N'🎯' AS one;", "SET @n = 2;"]
    assert_positions(artefact, text)


# ---------------------------------------------------------------- 5: SQL Agent job scripts

JOB = """-- §§§§§§§ nightly §§§§
USE msdb;
GO
DECLARE @jobId binary(16);
EXEC msdb.dbo.sp_add_job @job_name = N'Nightly § roll-up', @start_step_id = -13, @job_id = @jobId OUTPUT;
EXEC msdb.dbo.sp_add_jobstep @job_id = @jobId, @step_name = N'first §', @step_id = 1, @subsystem = N'TSQL',
     @command = N'SELECT N''§§'' AS a;', @retry_attempts = -27, @retry_interval = 5;
/* §§§ */
EXEC msdb.dbo.sp_add_jobstep @job_id = @jobId, @step_name = N'second', @step_id = 2, @subsystem = N'TSQL',
     @command = N'EXEC dbo.P; -- §', @retry_attempts = -4;
"""


def test_criterion_5_a_scripted_job_reads_the_same_whatever_characters_come_before(tmp_path):
    plain = from_folder(tmp_path / "plain", {"job.sql": JOB})
    wide = from_folder(tmp_path / "wide", {"job.sql": widen(JOB)})

    [identity] = [o.identity for o in wide.objects if o.identity.startswith("agent_job:")]
    assert narrow(identity) == "agent_job:Nightly § roll-up"
    found = facts(wide, identity)
    assert found["start_step"] == -13
    assert [s["retry_attempts"] for s in found["steps"]] == [-27, -4]
    assert [narrow(s["command"]) for s in found["steps"]] == ["SELECT N'§§' AS a;", "EXEC dbo.P; -- §"]
    expected = facts(plain, "agent_job:Nightly § roll-up")
    for name in ("start_step", "steps"):
        assert narrow(found[name]) == expected[name], name


# ---------------------------------------------------------------- 6: one reader of ScriptDom's positions

SCRIPTDOM_POSITIONS = {"StartOffset", "FragmentLength", "StartColumn", "Offset"}


def test_criterion_6_only_the_parser_module_reads_scriptdoms_positions():
    package = pathlib.Path(cli.__file__).parent
    parser_module = package / "sources" / "sqlserver" / "parser.py"
    assert parser_module.is_file()
    found = []
    for path in sorted(package.rglob("*.py")):
        if path == parser_module:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            # an attribute, or its name as a string, as getattr takes it
            name = node.attr if isinstance(node, ast.Attribute) else (
                node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None)
            if isinstance(node, ast.expr) and name in SCRIPTDOM_POSITIONS:
                found.append(f"{path.relative_to(package).as_posix()}:{node.lineno} {name}")
    assert found == []


def test_criterion_6_nodes_of_text_with_only_ordinary_characters_keep_their_positions(corpus_snapshot):
    text = ("/* é中 */ CREATE VIEW sales.vTest AS SELECT N'é中' AS a,\n"
            "  o.Status FROM sales.[Order] AS o")

    artefact, _ = lower_text(corpus_snapshot, text)

    spans = {n.kind: (n.position.start_line, n.position.start_column, n.position.end_line, n.position.end_column,
                      n.position.offset, n.position.length) for n in artefact.nodes() if n.kind in ("literal", "column", "read_table")}
    assert spans == {"literal": (1, 44, 1, 54, 43, 10), "column": (2, 3, 2, 11, 57, 8),
                     "read_table": (2, 17, 2, 35, 71, 18)}
