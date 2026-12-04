"""The suite's conftest holds under pytest-xdist: each worker has a run suffix of its own (docs/agents/worktrees.md, Names
that never collide), a fixed suffix is refused in a worker, and the guard against reading docs a docs-only pull request
skips still fails the run when a worker reads one. Each case is an inner pytest run whose conftest loads the real one."""
import os
import pathlib

import pytest

pytestmark = pytest.mark.slow

pytest_plugins = ["pytester"]

TESTS = pathlib.Path(__file__).resolve().parent
ROOT = TESTS.parents[1]
INNER_CONFTEST = f"""
import importlib.util
import sys

_spec = importlib.util.spec_from_file_location("engine_conftest", {str(TESTS / "conftest.py")!r})
real = sys.modules["engine_conftest"] = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(real)
pytest_sessionfinish = real.pytest_sessionfinish
if hasattr(real, "pytest_testnodedown"):
    pytest_testnodedown = real.pytest_testnodedown
"""


@pytest.fixture
def inner(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> pytest.Pytester:
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [str(TESTS), os.environ.get("PYTHONPATH", "")])))
    for name in [n for n in os.environ if n.startswith("PYTEST_XDIST_")]:
        monkeypatch.delenv(name)
    monkeypatch.delenv("MIGRT_TEST_RUN", raising=False)
    pytester.makeconftest(INNER_CONFTEST)
    return pytester


@pytest.mark.parametrize("workers", ["0", "2"])
def test_a_test_that_reads_a_fast_pathed_doc_fails_the_run_with_or_without_workers(inner: pytest.Pytester, workers):
    inner.makepyfile(test_reads=f"def test_reads_a_doc():\n    open({str(ROOT / 'CLAUDE.md')!r}, encoding='utf-8').close()\n\n"
                                "def test_other():\n    pass\n")

    result = inner.runpytest_subprocess("-p", "no:cacheprovider", "-n", workers)

    assert result.ret == 1, result.stdout.str()
    assert "Tests read fast-pathed files" in result.stdout.str() and "  CLAUDE.md" in result.stdout.lines, result.stdout.str()


def test_each_worker_has_a_run_suffix_of_its_own(inner: pytest.Pytester):
    record = inner.path / "runs"
    record.mkdir()
    inner.makepyfile(test_runs=f"""
import os, sys, time

def _write():
    real = sys.modules["engine_conftest"]
    time.sleep(0.5)  # so that both workers take a test
    with open(os.path.join({str(record)!r}, os.environ["PYTEST_XDIST_WORKER"]), "w") as f:
        f.write(real.RUN)

def test_one():
    _write()

def test_two():
    _write()
""")

    result = inner.runpytest_subprocess("-p", "no:cacheprovider", "-n", "2")

    assert result.ret == 0, result.stdout.str()
    runs = {path.name: path.read_text() for path in record.iterdir()}
    assert set(runs) == {"gw0", "gw1"} and runs["gw0"] != runs["gw1"], runs


def test_a_fixed_run_suffix_is_refused_in_a_worker(inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MIGRT_TEST_RUN", "abc123")
    inner.makepyfile(test_any="def test_any():\n    pass\n")

    result = inner.runpytest_subprocess("-p", "no:cacheprovider", "-n", "1")

    assert result.ret != 0, result.stdout.str()
    assert "MIGRT_TEST_RUN" in result.stdout.str() + result.stderr.str()
