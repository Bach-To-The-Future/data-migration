"""`tools/ci_paths.py` decides which changes are docs-only (CI may skip the full suite) and tags the toolbox image from the
files that go into it. It is stdlib-only and run with the runner's `python3`; the tests import it by file path."""
import importlib.util
import pathlib
import re
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "ci_paths.py"
spec = importlib.util.spec_from_file_location("ci_paths", TOOL)
assert spec is not None and spec.loader is not None
ci_paths = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = ci_paths
spec.loader.exec_module(ci_paths)

ADR_23 = "docs/adr/0023-a-snapshots-identifier-is-the-hash-of-its-content.md"


def make_inputs(root: pathlib.Path) -> None:
    files = {
        "sandbox/tools.Dockerfile": b"FROM python:3\n",
        "sandbox/.dockerignore": b"*.pyc\n",
        "sandbox/dotnet/toolbox-libs.csproj": b"<Project/>\n",
        "sandbox/dotnet/src/a.cs": b"class A {}\n",
        "sandbox/spark-catalog/src/b.scala": b"object B\n",
    }
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


@pytest.mark.parametrize("path", [
    "docs/notes/new-idea.txt",
    "docs/agents/worktrees.md",
    "docs/adr/0031-something-else.md",
    "CONTEXT.md",
    "CODING_STANDARDS.md",
    "README.md",
    "engine/README.md",
    "tools/notes/deep/er/readme.md",
    "engine/notes.md",
])
def test_1_docs_and_markdown_paths_are_fast_path(path):
    assert ci_paths.is_fast_path(path) is True


@pytest.mark.parametrize("path", [
    "engine/src/migrt/engine.py",
    ".github/workflows/sandbox.yml",
    "tools/ci_paths.py",
    "sandbox/tools.Dockerfile",
    "docsx/a.md.py",
    "docsx/readme.txt",
    "engine/tests/test_x.py",
    "notes.md.txt",
    "mydocs/a.py",
    "corpus/build.py",
])
def test_1_other_paths_are_not_fast_path(path):
    assert ci_paths.is_fast_path(path) is False


@pytest.mark.parametrize("path", [
    "docs/spec/overview.md",
    "docs/spec/deep/er/table.json",
    "docs/spec-drafts/x.md",
    "docs/spec-drafts/sub/y.txt",
    "docs/corpus/set/z.md",
    "docs/corpus/data.csv",
    ADR_23,
])
def test_2_docs_that_code_or_tests_read_are_never_fast_path(path):
    assert ci_paths.is_fast_path(path) is False


@pytest.mark.parametrize("path", [
    "docs/specs/x.md",
    "docs/corpus2/x.md",
    "docs/adr/0022-other.md",
    "docs/adr/0024-a-snapshots-identifier-is-the-hash-of-its-content.md",
    "docs/adr/0023-another-decision.md",
])
def test_2_other_docs_and_adrs_stay_fast_path(path):
    assert ci_paths.is_fast_path(path) is True


@pytest.mark.parametrize("path", [
    "corpus/build.py",
    "corpus/sets/new/readme.md",
    "corpus/data.sql",
    "engine/src/migrt/notes.md",
    "engine/src/migrt/engine.py",
    "engine/tests/fixtures/sample.md",
    "engine/tests/data.json",
    "sandbox/README.md",
    "sandbox/dotnet/src/notes.md",
    "sandbox/spark-catalog/info.txt",
])
def test_2_corpus_engine_src_engine_tests_and_sandbox_are_never_fast_path(path):
    assert ci_paths.is_fast_path(path) is False


@pytest.mark.parametrize("path", [
    "engine/README.md",
    "engine/docs/guide.md",
    "engine/srcx/notes.md",
    "corpusx/notes.md",
    "sandboxed/notes.md",
    "tools/README.md",
])
def test_2_markdown_outside_those_folders_stays_fast_path(path):
    assert ci_paths.is_fast_path(path) is True


def test_2_never_fast_path_is_exposed():
    assert ci_paths.NEVER_FAST_PATH
    assert ADR_23 in ci_paths.NEVER_FAST_PATH or any(ADR_23.startswith(p) for p in ci_paths.NEVER_FAST_PATH)


@pytest.mark.parametrize("paths, expected", [
    (["docs/agents/a.md", "CONTEXT.md", "docs/adr/0030-x.md"], True),
    (["docs/agents/a.md"], True),
    (("README.md", "engine/README.md"), True),
    ([], False),
    (["docs/agents/a.md", "engine/src/migrt/engine.py"], False),
    (["engine/src/migrt/engine.py", "docs/agents/a.md"], False),
    (["docs/agents/a.md", "docs/spec/overview.md"], False),
    (["tools/ci_paths.py"], False),
])
def test_3_docs_only_needs_a_non_empty_list_of_fast_path_files(paths, expected):
    assert ci_paths.docs_only(paths) is expected


def test_3_docs_only_accepts_a_generator():
    assert ci_paths.docs_only(p for p in ["docs/a/b.md", "X.md"]) is True
    assert ci_paths.docs_only(p for p in []) is False


def test_4_fast_pathed_reads_returns_sorted_unique_relative_paths_under_the_root(tmp_path):
    root = tmp_path / "repo"
    other = tmp_path / "elsewhere"
    opened = [
        str(root / "docs" / "z" / "last.md"),
        str(root / "CONTEXT.md"),
        str(root / "engine" / "src" / "migrt" / "engine.py"),
        str(root / "docs" / "spec" / "overview.md"),
        str(root / "docs" / "adr" / "0023-a-snapshots-identifier-is-the-hash-of-its-content.md"),
        str(root / "docs" / "z" / "last.md"),
        str(root / "docs" / "agents" / "a.md"),
        str(other / "docs" / "outside.md"),
        str(other / "README.md"),
        str(tmp_path / "NOTES.md"),
    ]

    assert ci_paths.fast_pathed_reads(opened, root) == ["CONTEXT.md", "docs/agents/a.md", "docs/z/last.md"]


def test_4_nothing_fast_pathed_read_gives_an_empty_list(tmp_path):
    root = tmp_path / "repo"
    assert ci_paths.fast_pathed_reads([str(root / "engine" / "a.py"), str(tmp_path / "docs" / "x.md")], root) == []
    assert ci_paths.fast_pathed_reads([], root) == []


def test_5_image_tag_is_24_lowercase_hex_and_stable(tmp_path):
    make_inputs(tmp_path)

    tag = ci_paths.image_tag(tmp_path)

    assert re.fullmatch(r"[0-9a-f]{24}", tag)
    assert ci_paths.image_tag(tmp_path) == tag


def test_5_the_same_inputs_in_another_root_give_the_same_tag(tmp_path):
    make_inputs(tmp_path / "one")
    make_inputs(tmp_path / "two" / "deeper")

    assert ci_paths.image_tag(tmp_path / "one") == ci_paths.image_tag(tmp_path / "two" / "deeper")


@pytest.mark.parametrize("rel", [
    "sandbox/tools.Dockerfile",
    "sandbox/.dockerignore",
    "sandbox/dotnet/toolbox-libs.csproj",
    "sandbox/dotnet/src/a.cs",
    "sandbox/spark-catalog/src/b.scala",
])
def test_5_a_changed_input_file_changes_the_tag(tmp_path, rel):
    make_inputs(tmp_path)
    before = ci_paths.image_tag(tmp_path)

    with (tmp_path / rel).open("ab") as f:
        f.write(b"# changed\n")

    assert ci_paths.image_tag(tmp_path) != before


def test_5_a_renamed_or_added_input_file_changes_the_tag(tmp_path):
    make_inputs(tmp_path)
    before = ci_paths.image_tag(tmp_path)

    (tmp_path / "sandbox/dotnet/src/a.cs").rename(tmp_path / "sandbox/dotnet/src/renamed.cs")
    renamed = ci_paths.image_tag(tmp_path)
    assert renamed != before

    (tmp_path / "sandbox/spark-catalog/src/extra.scala").write_bytes(b"object C\n")
    assert ci_paths.image_tag(tmp_path) not in (before, renamed)


def test_5_a_file_outside_the_inputs_does_not_change_the_tag(tmp_path):
    make_inputs(tmp_path)
    before = ci_paths.image_tag(tmp_path)

    for rel, data in {
        "sandbox/docker-compose.yml": b"services: {}\n",
        "sandbox/engine-tests.sh": b"echo hi\n",
        "engine/src/migrt/engine.py": b"x = 1\n",
        "docs/a.md": b"# doc\n",
        "sandbox/dotnetx/a.cs": b"class X {}\n",
        "README.md": b"hello\n",
    }.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    assert ci_paths.image_tag(tmp_path) == before


def test_5_image_inputs_are_the_listed_paths():
    assert tuple(ci_paths.IMAGE_INPUTS) == (
        "sandbox/tools.Dockerfile", "sandbox/.dockerignore", "sandbox/dotnet", "sandbox/spark-catalog",
    )


def build_sources(dockerfile: str) -> list[str]:
    """The build-context sources of a Dockerfile: COPY and ADD sources (not `--from=` copies) and the `source=` of
    `RUN --mount=type=bind` without `from=`. A leading "./" is removed as a prefix."""
    text = dockerfile.replace("\\\n", " ")
    sources: list[str] = []
    for line in text.splitlines():
        words = line.split()
        if not words:
            continue
        keyword, args = words[0].upper(), words[1:]
        found: list[str] = []
        if keyword in ("COPY", "ADD"):
            if any(a.startswith("--from=") for a in args):
                continue
            found = [a for a in args if not a.startswith("--")][:-1]
        elif keyword == "RUN":
            for a in args:
                if not a.startswith("--mount="):
                    continue
                options = dict(o.split("=", 1) for o in a[len("--mount="):].split(",") if "=" in o)
                if options.get("type") == "bind" and "from" not in options and "source" in options:
                    found.append(options["source"])
        sources.extend(f[2:] if f.startswith("./") else f for f in found)
    return sources


def test_5_every_build_context_source_of_the_real_dockerfile_lies_under_an_image_input():
    sources = build_sources((ROOT / "sandbox" / "tools.Dockerfile").read_text(encoding="utf-8"))
    assert sources
    for source in sources:
        full = "sandbox/" + source
        assert any(full == i or full.startswith(i.rstrip("/") + "/") for i in ci_paths.IMAGE_INPUTS), source


def test_5_the_source_check_itself_reads_copy_add_bind_mounts_and_dot_files():
    text = (
        "COPY --from=x /a /b\n"
        "COPY dotnet/a.csproj /src/\n"
        "COPY ./other/file /dst\n"
        "ADD .dockerignore /d/\n"
        "ADD --chown=1:1 spark-catalog/x.tar /y\n"
        "RUN --mount=type=bind,source=dotnet/lib,target=/lib make\n"
        "RUN --mount=type=bind,from=build,source=/out,target=/o make\n"
        "RUN --mount=type=cache,target=/c,source=cachesrc make\n"
        "RUN echo hi\n"
    )
    assert build_sources(text) == [
        "dotnet/a.csproj", "other/file", ".dockerignore", "spark-catalog/x.tar", "dotnet/lib",
    ]


def run_cli(*args: str, stdin: str = ""):
    return subprocess.run([sys.executable, str(TOOL), *args], input=stdin, capture_output=True, text=True, cwd=ROOT)


def test_6_image_tag_prints_the_tag_of_the_repo_it_sits_in():
    result = run_cli("image-tag")

    assert result.returncode == 0
    assert re.fullmatch(r"[0-9a-f]{24}", result.stdout.strip())
    assert result.stdout.strip() == ci_paths.image_tag(ROOT)


def test_6_image_tag_does_not_depend_on_the_working_directory(tmp_path):
    result = subprocess.run([sys.executable, str(TOOL), "image-tag"], capture_output=True, text=True, cwd=tmp_path)

    assert result.returncode == 0
    assert result.stdout.strip() == ci_paths.image_tag(ROOT)


@pytest.mark.parametrize("stdin, expected", [
    ("docs/agents/a.md\nCONTEXT.md\n\nREADME.md\n", "true"),
    ("\n\ndocs/adr/0030-x.md\n\n", "true"),
    ("docs/agents/a.md\nengine/src/migrt/engine.py\n", "false"),
    ("docs/spec/overview.md\n", "false"),
    ("", "false"),
    ("\n\n\n", "false"),
])
def test_6_docs_only_reads_paths_from_stdin_and_prints_true_or_false(stdin, expected):
    result = run_cli("docs-only", stdin=stdin)

    assert result.returncode == 0
    assert result.stdout.strip() == expected
