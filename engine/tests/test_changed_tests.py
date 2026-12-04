"""`tools/changed_tests.py` names the test modules under `engine/tests` that a branch's changed files can affect, by import
dependency and never by file or folder name. It is stdlib-only; the tests import it by file path."""
import importlib.util
import pathlib
import subprocess
import sys
import textwrap

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "changed_tests.py"
spec = importlib.util.spec_from_file_location("changed_tests", TOOL)
assert spec is not None and spec.loader is not None
changed_tests = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = changed_tests
spec.loader.exec_module(changed_tests)


def make_tree(root: pathlib.Path, files: dict[str, str]) -> pathlib.Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")
    return root


def modules(*names: str) -> list[str]:
    return sorted(f"engine/tests/{name}.py" for name in names)


IMPORTS_TREE = {
    "engine/src/pkg/__init__.py": "",
    "engine/src/pkg/core/__init__.py": "",
    "engine/src/pkg/core/testing.py": "T = 1\n",
    "engine/src/pkg/engine.py": "X = 1\n",
    "engine/src/pkg/user_of_engine.py": """\
        def f():
            from .engine import X
            return X
        """,
    "engine/src/pkg/sub/__init__.py": "",
    "engine/src/pkg/sub/leaf.py": "Y = 2\n",
    "engine/src/pkg/sub/rel.py": "from ..core import testing\n",
    "engine/src/pkg/sub/rel2.py": "from .leaf import Y\n",
    "engine/src/pkg/sub/rel3.py": "from . import leaf\n",
    "engine/tests/helper.py": "import pkg.sub.rel\n",
    "engine/tests/test_direct.py": "import pkg.engine\n",
    "engine/tests/test_function_import.py": """\
        def test_a():
            import pkg.sub.leaf
            assert pkg.sub.leaf
        """,
    "engine/tests/test_transitive.py": "import helper\n",
    "engine/tests/test_from_name.py": "from pkg.core import testing\n",
    "engine/tests/test_rel2.py": "from pkg.sub import rel2\n",
    "engine/tests/test_rel3.py": "import pkg.sub.rel3\n",
    "engine/tests/test_uses_engine_user.py": "from pkg import user_of_engine\n",
    "engine/tests/test_package_only.py": "import pkg\n",
    "engine/tests/test_engine.py": "import os\n",
    "engine/tests/test_unrelated.py": "import json\n",
}


@pytest.mark.parametrize("changed, expected", [
    ("engine/src/pkg/engine.py", modules("test_direct", "test_uses_engine_user")),
    ("engine/src/pkg/core/testing.py", modules("test_from_name", "test_transitive")),
    ("engine/src/pkg/sub/leaf.py", modules("test_function_import", "test_rel2", "test_rel3")),
    ("engine/src/pkg/core/__init__.py", modules("test_from_name", "test_transitive")),
    ("engine/src/pkg/sub/__init__.py", modules("test_function_import", "test_transitive", "test_rel2", "test_rel3")),
    ("engine/src/pkg/__init__.py", modules(
        "test_direct", "test_function_import", "test_transitive", "test_from_name", "test_rel2", "test_rel3",
        "test_uses_engine_user", "test_package_only",
    )),
    ("engine/tests/helper.py", modules("test_transitive")),
])
def test_1_a_changed_module_selects_every_test_module_importing_it_directly_or_transitively(tmp_path, changed, expected):
    root = make_tree(tmp_path, IMPORTS_TREE)

    assert changed_tests.select([changed], root) == expected


def test_1_several_changed_modules_select_the_union_once_each(tmp_path):
    root = make_tree(tmp_path, IMPORTS_TREE)

    assert changed_tests.select(["engine/src/pkg/sub/rel.py", "engine/src/pkg/engine.py"], root) == modules(
        "test_direct", "test_transitive", "test_uses_engine_user",
    )


STRINGS_TREE = {
    "engine/src/pkg/__init__.py": "",
    "engine/src/pkg/config.py": "C = 1\n",
    "engine/src/pkg/runner_process.py": "R = 1\n",
    "engine/src/pkg/launcher.py": """\
        import sys
        CMD = [sys.executable, "-m", "pkg.runner_process"]
        """,
    "engine/tests/test_launch.py": "import pkg.launcher\n",
    "engine/tests/test_dynamic.py": """\
        import importlib


        def test_x():
            importlib.import_module("pkg.config")
        """,
    "engine/tests/test_token_in_text.py": 'MSG = "run python -m pkg.config now"\n',
    "engine/tests/test_docstring.py": '''\
        """Mentions pkg.config and pkg.runner_process in its docstring."""


        def test_y():
            """Also pkg.config here."""


        class Thing:
            """And pkg.runner_process here."""
        ''',
    "engine/tests/test_not_whole_token.py": """\
        NAMES = ["pkg.configs", "xpkg.config", "pkg.config_old", "pkg.config.yaml", "my_pkg.config", "pkg.config2",
                 "pkg.runner_process_x", ".pkg.runner_process"]
        """,
}


@pytest.mark.parametrize("changed, expected", [
    ("engine/src/pkg/config.py", modules("test_dynamic", "test_token_in_text")),
    ("engine/src/pkg/runner_process.py", modules("test_launch")),
])
def test_2_a_string_constant_naming_a_module_as_a_whole_token_counts_as_an_import(tmp_path, changed, expected):
    root = make_tree(tmp_path, STRINGS_TREE)

    assert changed_tests.select([changed], root) == expected


def test_3_a_changed_test_module_selects_itself_and_its_importers(tmp_path):
    root = make_tree(tmp_path, {
        "engine/src/pkg/__init__.py": "",
        "engine/tests/test_alone.py": "import os\n",
        "engine/tests/test_reuses.py": "from test_alone import os\n",
        "engine/tests/test_other.py": "import pkg\n",
    })

    assert changed_tests.select(["engine/tests/test_alone.py"], root) == modules("test_alone", "test_reuses")
    assert changed_tests.select(["engine/tests/test_other.py"], root) == modules("test_other")


CONFTEST_TREE = {
    "engine/src/pkg/__init__.py": "",
    "engine/src/pkg/engine.py": "E = 1\n",
    "engine/src/pkg/other.py": "O = 1\n",
    "engine/tests/shared_helper.py": "S = 1\n",
    "engine/tests/conftest.py": """\
        import os

        import pytest

        import shared_helper

        RUN = os.environ.get("RUN_ID", "r") + str(shared_helper.S)


        @pytest.fixture
        def plain():
            return 1


        @pytest.fixture
        def uses_engine():
            from pkg import engine
            return engine


        def helper_other():
            import pkg.other
            return pkg.other


        @pytest.fixture
        def via_param(uses_engine):
            return uses_engine


        @pytest.fixture
        def via_body():
            return helper_other()
        """,
    "engine/tests/test_plain.py": """\
        def test_a(plain):
            assert plain
        """,
    "engine/tests/test_engine_fixture.py": """\
        import pytest


        @pytest.fixture
        def mine(uses_engine):
            return uses_engine


        def test_a(mine):
            assert mine
        """,
    "engine/tests/test_param_chain.py": """\
        def test_a(via_param):
            assert via_param
        """,
    "engine/tests/test_body_chain.py": """\
        def test_a(via_body):
            assert via_body
        """,
    "engine/tests/test_import_func.py": "from conftest import helper_other\n",
    "engine/tests/test_usefixtures.py": """\
        import pytest

        pytestmark = pytest.mark.usefixtures("uses_engine")


        def test_a():
            pass
        """,
    "engine/tests/test_import_conftest.py": """\
        import conftest


        def test_a():
            assert conftest.helper_other()
        """,
    "engine/tests/test_import_constant.py": "from conftest import RUN\n",
    "engine/tests/test_none.py": "import os\n",
}
CONFTEST_ALL = modules(
    "test_plain", "test_engine_fixture", "test_param_chain", "test_body_chain", "test_import_func", "test_usefixtures",
    "test_import_conftest", "test_import_constant", "test_none",
)


@pytest.mark.parametrize("changed, expected", [
    ("engine/src/pkg/engine.py", modules(
        "test_engine_fixture", "test_param_chain", "test_usefixtures", "test_import_conftest",
    )),
    ("engine/src/pkg/other.py", modules("test_body_chain", "test_import_func", "test_import_conftest")),
    ("engine/src/pkg/__init__.py", modules(
        "test_engine_fixture", "test_param_chain", "test_usefixtures", "test_body_chain", "test_import_func",
        "test_import_conftest",
    )),
    ("engine/tests/shared_helper.py", CONFTEST_ALL),
    ("engine/tests/conftest.py", CONFTEST_ALL),
])
def test_4_conftest_is_split_into_its_module_level_code_and_each_top_level_function(tmp_path, changed, expected):
    root = make_tree(tmp_path, CONFTEST_TREE)

    assert changed_tests.select([changed], root) == expected


def test_4_importing_the_conftest_module_itself_depends_on_every_conftest_function(tmp_path):
    root = make_tree(tmp_path, {
        **CONFTEST_TREE,
        "engine/tests/test_import_conftest.py": "import conftest\n",
        "engine/tests/test_aliased_conftest.py": "import conftest as c\n",
    })

    for changed in ("engine/src/pkg/engine.py", "engine/src/pkg/other.py"):
        selected = changed_tests.select([changed], root)
        assert isinstance(selected, list)
        assert "engine/tests/test_import_conftest.py" in selected
        assert "engine/tests/test_aliased_conftest.py" in selected
        assert "engine/tests/test_import_constant.py" not in selected
        assert "engine/tests/test_plain.py" not in selected


@pytest.mark.parametrize("changed", [
    ["docs/agents/worktrees.md"],
    ["README.md", "docs/notes/idea.txt"],
    ["engine/README.md"],
    [],
])
def test_5_fast_pathed_docs_select_nothing(tmp_path, changed):
    root = make_tree(tmp_path, IMPORTS_TREE)

    assert changed_tests.select(changed, root) == []


def test_5_fast_pathed_docs_add_nothing_to_a_module_change(tmp_path):
    root = make_tree(tmp_path, IMPORTS_TREE)

    assert changed_tests.select(["CONTEXT.md", "engine/src/pkg/engine.py", "docs/x.md"], root) == modules(
        "test_direct", "test_uses_engine_user",
    )


@pytest.mark.parametrize("changed", [
    ["engine/tests/data/expected.json"],
    ["engine/src/pkg/mapping.json"],
    ["engine/pyproject.toml"],
    ["sandbox/docker-compose.yml"],
    ["sandbox/scripts/setup.py"],
    ["tools/ci_paths.py"],
    ["corpus/build.py"],
    ["docs/spec/section-3.md"],
    ["engine/src/pkg/notes.md"],
    ["engine/src/pkg/engine.py", "sandbox/engine-tests.sh"],
    ["docs/agents/worktrees.md", "corpus/data/rows.csv"],
])
def test_5_any_other_non_engine_python_path_selects_all(tmp_path, changed):
    root = make_tree(tmp_path, IMPORTS_TREE)

    assert changed_tests.select(changed, root) == "all"


def test_6_a_deleted_module_still_selects_the_test_modules_importing_its_name(tmp_path):
    root = make_tree(tmp_path, {
        "engine/src/pkg/__init__.py": "",
        "engine/src/pkg/user.py": "from .gone import thing\n",
        "engine/tests/helper_gone.py": "from pkg.gone import thing\n",
        "engine/tests/test_gone_direct.py": "import pkg.gone\n",
        "engine/tests/test_gone_from.py": "from pkg import gone\n",
        "engine/tests/test_gone_transitive.py": "import helper_gone\n",
        "engine/tests/test_user.py": "import pkg.user\n",
        "engine/tests/test_unrelated.py": "import pkg\n",
    })
    assert not (root / "engine/src/pkg/gone.py").exists()

    assert changed_tests.select(["engine/src/pkg/gone.py"], root) == modules(
        "test_gone_direct", "test_gone_from", "test_gone_transitive", "test_user",
    )


@pytest.mark.parametrize("broken", [
    "engine/src/pkg/broken.py",
    "engine/tests/broken_helper.py",
    "engine/tests/test_broken.py",
    "engine/tests/conftest.py",
])
def test_7_an_unparseable_engine_python_file_selects_all(tmp_path, broken):
    root = make_tree(tmp_path, {**IMPORTS_TREE, broken: "def (:\n    import pkg.engine\n"})

    assert changed_tests.select(["engine/src/pkg/engine.py"], root) == "all"


@pytest.mark.slow
def test_8_a_change_to_the_engine_module_selects_the_result_shapes_test_on_this_repository():
    selected = changed_tests.select(["engine/src/migrt/engine.py"], ROOT)

    assert isinstance(selected, list)
    assert "engine/tests/test_result_shapes.py" in selected


@pytest.mark.slow
def test_a_change_to_the_support_library_does_not_select_every_test_module_on_this_repository():
    # The gate's own plugin names the PySpark runner only to recognise it; that must not make every test module, through
    # conftest, depend on the runner and so on the support library it imports.
    selected = changed_tests.select(["engine/src/migrt_spark/session.py"], ROOT)

    assert isinstance(selected, list)
    assert "engine/tests/test_support_session.py" in selected
    assert "engine/tests/test_catalog.py" not in selected


def run_cli(stdin: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(TOOL)], input=stdin, capture_output=True, text=True, cwd=ROOT)


@pytest.mark.slow
def test_9_the_command_line_prints_the_selected_test_modules_sorted_one_per_line():
    result = run_cli("\nengine/src/migrt/engine.py\n\n")

    assert result.returncode == 0
    lines = result.stdout.splitlines()
    assert "engine/tests/test_result_shapes.py" in lines
    assert lines == sorted(set(lines))
    assert all(line.startswith("engine/tests/test_") and line.endswith(".py") for line in lines)
    assert all((ROOT / line).is_file() for line in lines)


@pytest.mark.slow
def test_9_the_command_line_selects_a_changed_test_module():
    result = run_cli("\n\nengine/tests/test_ci_paths.py\n\n")

    assert result.returncode == 0
    assert "engine/tests/test_ci_paths.py" in result.stdout.splitlines()


@pytest.mark.slow
@pytest.mark.parametrize("stdin", ["", "\n\n", "docs/agents/worktrees.md\nCONTEXT.md\n"])
def test_9_the_command_line_prints_nothing_when_nothing_is_selected(stdin):
    result = run_cli(stdin)

    assert result.returncode == 0
    assert result.stdout == ""


@pytest.mark.slow
def test_9_the_command_line_prints_all_and_writes_each_reason_to_stderr():
    result = run_cli("sandbox/docker-compose.yml\nengine/pyproject.toml\n")

    assert result.returncode == 0
    assert result.stdout.splitlines() == ["all"]
    assert "sandbox/docker-compose.yml" in result.stderr
    assert "engine/pyproject.toml" in result.stderr


@pytest.mark.parametrize("nested", [
    "engine/tests/sub/conftest.py",
    "engine/tests/deep/er/conftest.py",
])
def test_10_a_conftest_other_than_the_top_level_one_selects_all(tmp_path, nested):
    root = make_tree(tmp_path, {**CONFTEST_TREE, nested: "import pytest\n"})

    assert changed_tests.select(["engine/src/pkg/other.py"], root) == "all"


def test_10_the_top_level_conftest_alone_does_not_select_all(tmp_path):
    root = make_tree(tmp_path, {**CONFTEST_TREE, "engine/tests/sub/helper.py": "import os\n"})

    assert changed_tests.select(["engine/src/pkg/other.py"], root) != "all"


def test_10_the_command_line_writes_a_nested_conftest_reason_to_stderr(tmp_path):
    copy = tmp_path / "repo"
    make_tree(copy, {**CONFTEST_TREE, "engine/tests/sub/conftest.py": "import pytest\n"})
    (copy / "tools").mkdir()
    for name in ("changed_tests.py", "ci_paths.py"):
        (copy / "tools" / name).write_bytes((ROOT / "tools" / name).read_bytes())

    result = subprocess.run([sys.executable, str(copy / "tools" / "changed_tests.py")], input="engine/src/pkg/other.py\n",
                            capture_output=True, text=True, cwd=copy)

    assert result.returncode == 0
    assert result.stdout.splitlines() == ["all"]
    assert "engine/tests/sub/conftest.py" in result.stderr
