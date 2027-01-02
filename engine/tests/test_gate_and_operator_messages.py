"""The gate fails when it cannot list what changed, and no text the engine produces names a ticket. The numbers in the
names are the acceptance criteria."""
import ast
import pathlib
import re

import pytest

import test_shards
from migrt import engine
from migrt.sources.sqlserver import extractor, folders

SOURCE_ROOT = pathlib.Path(__file__).resolve().parents[1] / "src"
TICKET = re.compile(r"#\s*\d+|\b(?:issue|ticket)s?\s+#?\d+", re.IGNORECASE)
BARE = re.compile(r"#\d+")                                     # a `waits_for` value


# ---------------------------------------------------------------- 2: a git listing that fails stops the gate

def git_failing_on(*listings: str) -> str:
    """A stand-in git: merge-base works, each listing names a file, and those in `listings` then fail."""
    arms = "".join(f'    *"{name}"*) echo engine/src/migrt/engine.py; exit 128 ;;\n' for name in listings)
    return ('case "$*" in\n    *merge-base*) echo 0123abc ;;\n' + arms
            + '    *diff*|*ls-files*) echo engine/src/migrt/engine.py ;;\nesac\n')


@pytest.mark.parametrize("failing", [("diff",), ("ls-files",), ("diff", "ls-files")], ids=" and ".join)
def test_2_the_gate_fails_and_says_why_before_lint_or_tests_when_git_cannot_list_the_changed_files(
        tmp_path, monkeypatch, failing):
    monkeypatch.setitem(test_shards.FAKES, "git", git_failing_on(*failing))

    result, calls = test_shards.script(tmp_path)

    assert any(call[0] == "git" and set(failing) & set(call) for call in calls), calls      # the listing did run
    assert result.returncode != 0, result.stdout + result.stderr
    said = [line for line in result.stderr.splitlines() if line.startswith("engine-tests:")]
    assert any("git" in line or "changed" in line for line in said), result.stdout + result.stderr
    assert not test_shards.tools_called(calls) & {"pyright", "python -m pyflakes", "python -m pytest"}, calls


# ---------------------------------------------------------------- 3: the two messages keep their meaning, less the ticket

@pytest.mark.parametrize("version", ["13.0.7000.253", "12.0.6024.0", "10.50.6000.34"])
def test_3_the_refusal_of_a_version_before_2017_names_no_ticket(version):
    with pytest.raises(extractor.UnsupportedServer) as refused:
        extractor.check_version({"EngineEdition": "3", "Edition": "Standard Edition", "ProductVersion": version})

    message = str(refused.value)
    for kept in (version, "before 2017", "not built", "Nothing was read"):
        assert kept in message, message
    assert not TICKET.search(message), message


def test_3_the_reason_a_script_s_result_shape_is_unavailable_names_no_ticket(tmp_path):
    (tmp_path / "shapes.sql").write_text(
        "CREATE VIEW dbo.vOne AS SELECT 1 AS n\nGO\n"
        "CREATE FUNCTION dbo.fnTwo (@a int) RETURNS TABLE AS RETURN (SELECT @a AS a)\nGO\n", encoding="utf-8")
    settings = extractor.Settings(collations={"Db": "Latin1_General_CI_AS"}, version="2019",
                                  compatibility_levels={"Db": 150}, language="us_english")

    snapshot = extractor.extract(None, [], time_zone="UTC", settings=settings,
                                 folder_inputs=(folders.FolderInput(tmp_path, "Db"),))

    for identity in ("Db.dbo.vOne", "Db.dbo.fnTwo"):
        reason = snapshot.get(identity).fact("result_shape_unavailable").value
        for kept in ("columns", "server's metadata", "sandbox"):
            assert kept in reason, reason
        assert not TICKET.search(reason), reason


# ---------------------------------------------------------------- 4: no string literal names a ticket in prose

def ticket_literals(source: str) -> list[tuple[int, str]]:
    """The line and text of every string literal, docstrings apart, that refers to a ticket in prose. Comments are not in
    the syntax tree."""
    tree = ast.parse(source)
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr):
                docstrings.add(id(first.value))
    return [(node.lineno, node.value) for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
            and TICKET.search(node.value) and not BARE.fullmatch(node.value)]


PLANTED = '''"""Module docstring, issue #1."""
# a comment: see #2
WAITS = ("#87",)


def f(n):
    """Function docstring, ticket #3."""
    a = "not built yet (issue #74)"
    b = f"see #41 for {n}"
    c = ("described "
         "by ticket 12")
    return {"waits_for": ["#53"]}, a, b, c, "Issue 9 blocks it"


class C:
    """Class docstring, #4."""
    reason = "waits for #100, #101"
'''


def test_4_no_string_literal_in_the_engine_s_source_refers_to_a_ticket_in_prose():
    assert sorted(line for line, _ in ticket_literals(PLANTED)) == [8, 9, 10, 12, 17]        # the scan itself

    modules = sorted(SOURCE_ROOT.rglob("*.py"))
    assert pathlib.Path(engine.__file__).resolve() in modules
    found = [f"{path.relative_to(SOURCE_ROOT).as_posix()}:{line}: {text}"
             for path in modules for line, text in ticket_literals(path.read_text(encoding="utf-8-sig"))]
    assert not found, "\n".join(found)
