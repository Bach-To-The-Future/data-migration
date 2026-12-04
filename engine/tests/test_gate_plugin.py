"""The `slow` marker's plugin (`gate_plugin`), judged through inner pytest runs (`pytester`) and
`default_workers` called directly. Inner runs are subprocesses, so the plugin's audit hook never
lands in this process."""
import os
import pathlib
import re
import subprocess
import sys

import pytest

pytest_plugins = ["pytester"]

TESTS = pathlib.Path(__file__).resolve().parent
ROOT = TESTS.parents[1]
GIB = 1024**3
TITLE = "slowest tests not marked slow"


@pytest.fixture
def inner(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> pytest.Pytester:
    """A pytester whose subprocess runs can load `-p gate_plugin`."""
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [str(TESTS), os.environ.get("PYTHONPATH", "")])))
    return pytester


def run(pytester: pytest.Pytester, *args: str) -> pytest.RunResult:
    return pytester.runpytest_subprocess("-p", "no:cacheprovider", "-p", "gate_plugin", *args)


def text_of(result: pytest.RunResult) -> str:
    return result.stdout.str() + "\n" + result.stderr.str()


def blocks(result: pytest.RunResult) -> dict[str, tuple[str, str]]:
    """Each failure or error block of the report: test name -> (phase, block text)."""
    found: dict[str, tuple[str, str]] = {}
    name = phase = None
    lines: list[str] = []
    header = re.compile(r"^_+ (?:ERROR at (setup|teardown) of )?(\S+) _+$")
    for line in result.stdout.lines + [""]:
        match = header.match(line)
        if match or line.startswith("="):
            if name is not None:
                found[name] = (phase or "call", "\n".join(lines))
            name, phase, lines = (match.group(2), match.group(1), []) if match else (None, None, [])
        elif name is not None:
            lines.append(line)
    return found


def summary(result: pytest.RunResult) -> list[str]:
    """The entries (lines naming a node id) of the one section titled `slowest tests not marked slow`."""
    lines = result.stdout.lines
    starts = [i for i, line in enumerate(lines) if TITLE in line]
    assert len(starts) == 1, result.stdout.str()
    body = []
    for line in lines[starts[0] + 1:]:
        if line.startswith("="):
            break
        body.append(line)
    return [line for line in body if "::" in line]


def entry(entries: list[str], nodeid: str) -> str:
    [line] = [line for line in entries if re.search(re.escape(nodeid) + r"(?![\w\[])", line)]
    return line


def seconds(line: str, nodeid: str) -> float:
    return float(re.findall(r"\d+\.\d+", line.replace(nodeid, " "))[0])


def shape(line: str, nodeid: str) -> str:
    """The entry without its node id and numbers: what is left marks a test as over the limit or not."""
    return " ".join(re.sub(r"\d+(?:\.\d+)?", "N", line.replace(nodeid, "ID")).split())


def passed(result: pytest.RunResult, nodeid: str) -> bool:
    return any(nodeid in line and "PASSED" in line for line in result.stdout.lines)


def without_summary(result: pytest.RunResult) -> str:
    lines, kept, skipping = result.stdout.lines, [], False
    for line in lines:
        if TITLE in line:
            skipping = True
        elif line.startswith("="):
            skipping = False
        if not skipping:
            kept.append(line)
    return "\n".join(kept)


SLOW_WORD = re.compile(r"\bslow\b")


@pytest.mark.slow
def test_1_slow_is_declared_and_a_typo_is_an_error(inner: pytest.Pytester):
    inner.makepyfile(test_right="import pytest\n\n@pytest.mark.slow\ndef test_marked():\n    pass\n")
    accepted = run(inner, "--strict-markers")
    assert accepted.ret == pytest.ExitCode.OK, text_of(accepted)
    accepted.assert_outcomes(passed=1)

    inner.makepyfile(test_wrong="import pytest\n\n@pytest.mark.slwo\ndef test_typo():\n    pass\n")
    refused = run(inner, "--strict-markers", "test_wrong.py")
    assert refused.ret not in (pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED), text_of(refused)
    assert "slwo" in text_of(refused)
    assert not passed(refused, "test_wrong.py::test_typo")


CONFTEST_DESELECTED = """\
import pathlib

def pytest_deselected(items):
    with open(pathlib.Path(__file__).parent / "deselected.txt", "a") as log:
        for item in items:
            log.write(item.nodeid + "\\n")
"""

ALPHA = "import pytest\n\n@pytest.mark.slow\ndef test_slow_alpha():\n    pass\n\ndef test_quick_alpha():\n    pass\n"
BETA = ("import pytest\n\n@pytest.mark.slow\nclass TestBeta:\n    def test_one(self):\n        pass\n\n"
        "    def test_two(self):\n        pass\n\ndef test_quick_beta():\n    pass\n")
GAMMA = "import pytest\n\npytestmark = pytest.mark.slow\n\ndef test_slow_gamma():\n    pass\n"
QUICK = ["tests/a/test_alpha.py::test_quick_alpha", "tests/b/test_beta.py::test_quick_beta"]
SLOW = {"alpha": ["tests/a/test_alpha.py::test_slow_alpha"],
        "beta": ["tests/b/test_beta.py::TestBeta::test_one", "tests/b/test_beta.py::TestBeta::test_two"],
        "gamma": ["tests/c/test_gamma.py::test_slow_gamma"]}


def suite_in_subfolders(pytester: pytest.Pytester) -> pathlib.Path:
    """Rootdir is pytester.path (its ini), but pytest is started from `tests/`, so paths in FILE
    (relative to the start directory) differ from node ids (relative to rootdir)."""
    pytester.makeini("[pytest]\n")
    pytester.makeconftest(CONFTEST_DESELECTED)
    for relative, source in {"tests/a/test_alpha.py": ALPHA, "tests/b/test_beta.py": BETA, "tests/c/test_gamma.py": GAMMA}.items():
        path = pytester.path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return pytester.path / "tests"


def deselected_by_hook(pytester: pytest.Pytester) -> set[str]:
    log = pytester.path / "deselected.txt"
    return set(log.read_text(encoding="utf-8").split()) if log.exists() else set()


@pytest.mark.parametrize("lines, kept", [
    (["a/test_alpha.py", "", "{gamma}", ""], ["alpha", "gamma"]),
    (["all"], ["alpha", "beta", "gamma"]),
    ([], []),
    (None, ["alpha", "beta", "gamma"]),
], ids=["listed-relative-and-absolute", "all", "empty-file", "no-option"])
def test_2_slow_tests_from_keeps_only_the_listed_modules(inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, lines, kept):
    start = suite_in_subfolders(inner)
    args = ["-v"]
    if lines is not None:
        listing = inner.path / "chosen.txt"
        listing.write_text("".join(line.format(gamma=start / "c" / "test_gamma.py") + "\n" for line in lines), encoding="utf-8")
        args.append(f"--slow-tests-from={listing}")
    monkeypatch.chdir(start)

    result = run(inner, *args)

    dropped = [nodeid for module, nodeids in SLOW.items() if module not in kept for nodeid in nodeids]
    kept_ids = [nodeid for module in kept for nodeid in SLOW[module]]
    assert result.ret == pytest.ExitCode.OK, text_of(result)
    result.assert_outcomes(passed=len(QUICK) + len(kept_ids), deselected=len(dropped))
    # -v shows paths relative to the start directory (`tests/`); node ids are relative to rootdir.
    assert all(passed(result, nodeid.removeprefix("tests/")) for nodeid in QUICK + kept_ids), result.stdout.str()
    assert not any(passed(result, nodeid.removeprefix("tests/")) for nodeid in dropped), result.stdout.str()
    assert deselected_by_hook(inner) == set(dropped)


def test_2_a_missing_slow_tests_file_is_a_usage_error(inner: pytest.Pytester):
    inner.makepyfile(test_any="def test_quick():\n    pass\n")
    missing = inner.path / "no_such_list_7f3.txt"

    result = run(inner, f"--slow-tests-from={missing}")

    assert result.ret == pytest.ExitCode.USAGE_ERROR, text_of(result)
    assert "no_such_list_7f3.txt" in text_of(result)


CONFTEST_SPARK = """\
import pytest

@pytest.fixture(scope="session")
def spark():
    return object()

@pytest.fixture
def frame(spark):
    return [spark]
"""

SPARK_TESTS = """\
import pytest

def test_direct(spark):
    pass

def test_indirect(frame):
    pass

@pytest.mark.slow
def test_marked(spark):
    pass

@pytest.mark.slow
class TestMarked:
    def test_in_class(self, frame):
        pass

def test_plain():
    pass
"""


def test_3_a_test_not_marked_slow_using_spark_fails_in_setup(inner: pytest.Pytester):
    inner.makeconftest(CONFTEST_SPARK)
    inner.makepyfile(test_spark=SPARK_TESTS)

    result = run(inner, "-v")

    result.assert_outcomes(passed=3, errors=2)
    failures = blocks(result)
    assert set(failures) == {"test_direct", "test_indirect"}, result.stdout.str()
    for name in ("test_direct", "test_indirect"):
        phase, block = failures[name]
        assert phase == "setup" and SLOW_WORD.search(block), block
    for nodeid in ("test_spark.py::test_marked", "test_spark.py::TestMarked::test_in_class", "test_spark.py::test_plain"):
        assert passed(result, nodeid), result.stdout.str()


CONFTEST_PROCESS = """\
import subprocess
import sys

import pytest


def J(*parts):
    # Joined at run time, so a command line in a report cannot come from the test's source.
    return "".join(parts)


def start(*args):
    subprocess.run([sys.executable, "-c", "", *args], check=False)


@pytest.fixture
def at_setup():
    start(J("/opt/q7/", "bin/spark", "-submit"))
    yield


@pytest.fixture
def at_teardown():
    yield
    start(J("/srv/k2/", "spark-submit", ".cmd"))
"""

PROCESS_TESTS = """\
import pytest
from conftest import J, start


def test_call_submit():
    start(J("/opt/z9/bin/", "spark-", "submit"), "--version")


def test_call_cmd():
    start(J("/mnt/w4/", "spark-submit", ".cmd"))


def test_call_bare():
    start("--name", J("spark", "-submit"))


def test_call_runner():
    start("-m", J("migrt.targets.pyspark.", "runner_process"))


def test_swallowed():
    try:
        start(J("/opt/r5/", "spark-submit"))
    except BaseException:
        pass


def test_setup(at_setup):
    pass


def test_teardown(at_teardown):
    pass


@pytest.mark.slow
def test_marked_may_start_one():
    start(J("/opt/z9/bin/", "spark-", "submit"))


def test_other_commands():
    start("/opt/spark-submit/bin/tool", "spark-submit-wrapper", "migrt.targets.pyspark.runner_process_x",
          "--conf=x/spark-submit.sh")
    start()
"""

STARTED = {"test_call_submit": "/opt/z9/bin/spark-submit", "test_call_cmd": "/mnt/w4/spark-submit.cmd",
           "test_call_bare": "spark-submit", "test_call_runner": "migrt.targets.pyspark.runner_process",
           "test_swallowed": "/opt/r5/spark-submit", "test_setup": "/opt/q7/bin/spark-submit",
           "test_teardown": "/srv/k2/spark-submit.cmd"}


def test_4_a_test_not_marked_slow_starting_spark_fails(inner: pytest.Pytester):
    inner.makeconftest(CONFTEST_PROCESS)
    inner.makepyfile(test_process=PROCESS_TESTS)

    result = run(inner, "-v", "-o", "slow_threshold=1000")

    assert result.ret == pytest.ExitCode.TESTS_FAILED, text_of(result)
    failures = blocks(result)
    assert set(failures) == set(STARTED), result.stdout.str()
    for name, command in STARTED.items():
        _, block = failures[name]
        assert command in block and SLOW_WORD.search(block), f"{name}:\n{block}"
    assert passed(result, "test_process.py::test_marked_may_start_one"), result.stdout.str()
    assert passed(result, "test_process.py::test_other_commands"), result.stdout.str()


CONFTEST_HEAVY = """\
import time

import pytest

@pytest.fixture
def heavy():
    time.sleep(0.45)
    yield
    time.sleep(0.45)
"""

TIMING_TESTS = """\
import time

import pytest

def test_heavy(heavy):
    pass

def test_long():
    time.sleep(0.65)

def test_mid():
    time.sleep(0.3)

@pytest.mark.slow
def test_marked_long():
    time.sleep(1.2)

@pytest.mark.parametrize("n", range(10))
def test_quick(n):
    time.sleep(0.01)
"""


@pytest.mark.slow
def test_5_the_summary_lists_the_slowest_unmarked_tests_and_fails_the_session_over_the_limit(inner: pytest.Pytester):
    inner.makeconftest(CONFTEST_HEAVY)
    inner.makepyfile(test_timing=TIMING_TESTS)

    over = run(inner, "-o", "slow_threshold=0.55")

    assert over.ret == 1, text_of(over)
    over.assert_outcomes(passed=14)
    entries = summary(over)
    assert len(entries) == 10, entries
    heavy, long, mid = "test_timing.py::test_heavy", "test_timing.py::test_long", "test_timing.py::test_mid"
    assert [heavy in entries[0], long in entries[1], mid in entries[2]] == [True, True, True], entries
    assert not any("test_marked_long" in line for line in entries), entries
    assert 0.85 <= seconds(entries[0], heavy) < 5, entries[0]
    assert 0.6 <= seconds(entries[1], long) < 0.85, entries[1]
    durations = [seconds(line, re.search(r"\S*::\S*", line).group(0)) for line in entries]  # type: ignore[union-attr]
    assert durations == sorted(durations, reverse=True), entries
    marked = {shape(entries[0], heavy), shape(entries[1], long)}
    # Seven of the ten quick tests fit in the list, and which seven is down to timing noise: take the last one listed.
    quick_id = re.search(r"test_timing\.py::test_quick\[\d\]", entries[-1]).group(0)  # type: ignore[union-attr]
    unmarked = {shape(entries[2], mid), shape(entries[-1], quick_id)}
    assert len(marked) == 1 and len(unmarked) == 1 and marked != unmarked, entries

    under = run(inner, "-o", "slow_threshold=100")

    assert under.ret == pytest.ExitCode.OK, text_of(under)
    assert len(summary(under)) == 10


CONFTEST_POOL = """\
import time

import pytest

@pytest.fixture(scope="session")
def pool():
    time.sleep(0.8)
    yield
    time.sleep(1.0)
"""

LAST_TESTS = """\
import time

def test_first():
    pass

def test_zlast(pool):
    time.sleep(0.3)
"""


@pytest.mark.slow
def test_5_neither_a_session_fixture_s_setup_nor_the_last_test_s_teardown_is_counted(inner: pytest.Pytester):
    inner.makeconftest(CONFTEST_POOL)
    inner.makepyfile(test_last=LAST_TESTS)

    result = run(inner, "-o", "slow_threshold=0.6")

    assert result.ret == pytest.ExitCode.OK, text_of(result)
    result.assert_outcomes(passed=2)
    last = "test_last.py::test_zlast"
    # The call (0.3) counts; the session fixture's setup (0.8), shared by the whole run, and its teardown (1.0) do not.
    assert 0.25 <= seconds(entry(summary(result), last), last) < 0.6, summary(result)


@pytest.mark.slow
def test_5_the_limit_defaults_to_five_seconds(inner: pytest.Pytester):
    inner.makepyfile(test_default="import time\n\ndef test_a():\n    time.sleep(5.4)\n\n"
                                  "def test_b():\n    time.sleep(4.5)\n\ndef test_c():\n    pass\n")

    result = run(inner)

    assert result.ret == 1, text_of(result)
    result.assert_outcomes(passed=3)
    entries = summary(result)
    a, b, c = (f"test_default.py::test_{name}" for name in "abc")
    assert shape(entry(entries, a), a) != shape(entry(entries, b), b) == shape(entry(entries, c), c), entries


XDIST_FAILING = """\
import pytest
from conftest import J, start

def test_uses_spark(spark):
    pass

def test_starts_spark():
    start(J("/opt/x3/bin/", "spark-submit"))

def test_fine():
    pass
"""

XDIST_SLOW = {"test_kept.py": "import pytest\n\n@pytest.mark.slow\ndef test_kept_slow():\n    pass\n",
              "test_dropped.py": "import pytest\n\n@pytest.mark.slow\ndef test_dropped_slow():\n    pass\n"}

XDIST_TIMING = """\
import time

def test_t1():
    time.sleep(0.1)

def test_t2():
    time.sleep(0.2)

def test_t3():
    time.sleep(0.3)

def test_t4():
    time.sleep(0.8)
"""


@pytest.mark.slow
def test_6_the_plugin_works_under_xdist(inner: pytest.Pytester):
    inner.makeconftest(CONFTEST_SPARK + CONFTEST_PROCESS.replace("import pytest\n", "") + CONFTEST_DESELECTED)
    inner.makepyfile(test_failing=XDIST_FAILING, **{name[:-3]: source for name, source in XDIST_SLOW.items()})
    listing = inner.path / "chosen.txt"
    listing.write_text("test_kept.py\n", encoding="utf-8")

    failing = run(inner, "-n", "2", "-v", f"--slow-tests-from={listing}", "-o", "slow_threshold=1000")

    assert failing.ret == pytest.ExitCode.TESTS_FAILED, text_of(failing)
    failures = blocks(failing)
    assert set(failures) == {"test_uses_spark", "test_starts_spark"}, failing.stdout.str()
    assert SLOW_WORD.search(failures["test_uses_spark"][1]), failures["test_uses_spark"][1]
    assert "/opt/x3/bin/spark-submit" in failures["test_starts_spark"][1] and SLOW_WORD.search(failures["test_starts_spark"][1])
    assert passed(failing, "test_kept.py::test_kept_slow") and passed(failing, "test_failing.py::test_fine"), failing.stdout.str()
    assert not passed(failing, "test_dropped.py::test_dropped_slow"), failing.stdout.str()
    assert deselected_by_hook(inner) == {"test_dropped.py::test_dropped_slow"}
    assert {"test_failing.py::test_fine", "test_failing.py::test_uses_spark", "test_failing.py::test_starts_spark"} <= {
        re.search(r"\S*::\S*", line).group(0) for line in summary(failing)}  # type: ignore[union-attr]

    for name in ("test_failing.py", "test_kept.py", "test_dropped.py"):
        (inner.path / name).unlink()
    inner.makepyfile(test_timing=XDIST_TIMING)

    timing = run(inner, "-n", "2", "-o", "slow_threshold=0.6")

    assert timing.ret == 1, text_of(timing)
    timing.assert_outcomes(passed=4)
    entries = summary(timing)
    ids = [f"test_timing.py::test_t{n}" for n in (4, 3, 2, 1)]
    assert [next(nodeid for nodeid in ids if nodeid in line) for line in entries] == ids, entries
    assert shape(entries[0], ids[0]) != shape(entries[1], ids[1]) == shape(entries[3], ids[3]), entries


@pytest.mark.parametrize("cores, memory_bytes, expected", [
    (8, 64 * GIB, 8),
    (16, 20 * GIB, 2),
    (6, 32 * GIB - 1, 3),
    (6, 32 * GIB, 4),
    (4, int(15.6 * GIB), 1),         # a 16 GB runner holding the sandbox's SQL Server and Postgres
    (2, 8 * GIB, 1),
    (4, 16 * GIB - 1, 1),
    (4, 5 * GIB, 1),
    (1, 512 * GIB, 1),
    (12, 0, 1),
])
def test_7_default_workers_allows_8_gib_per_worker(cores, memory_bytes, expected):
    import gate_plugin

    assert gate_plugin.default_workers(cores, memory_bytes) == expected


@pytest.mark.slow
def test_7_n_auto_uses_the_cpus_and_available_memory(inner: pytest.Pytester):
    inner.makepyfile(test_any="def test_a():\n    pass\n\ndef test_b():\n    pass\n")
    available = next(int(line.split()[1]) * 1024 for line in pathlib.Path("/proc/meminfo").read_text().splitlines()
                     if line.startswith("MemAvailable:"))
    expected = max(1, min(len(os.sched_getaffinity(0)), available // (8 * GIB)))

    result = run(inner, "-n", "auto")

    assert result.ret == pytest.ExitCode.OK, text_of(result)
    workers = re.findall(r"(\d+) workers? \[\d+ items?\]", result.stdout.str())
    assert workers and int(workers[-1]) == expected, (expected, result.stdout.str())


@pytest.mark.slow
def test_8_the_engine_suite_loads_the_plugin_with_strict_markers(request: pytest.FixtureRequest):
    assert request.config.pluginmanager.has_plugin("gate_plugin")
    assert "--strict-markers" in request.config.getini("addopts")
    conftest = (TESTS / "conftest.py").read_text(encoding="utf-8")
    assert re.search(r'^pytest_plugins = \["gate_plugin"\]$', conftest, re.MULTILINE)

    collected = subprocess.run([sys.executable, "-m", "pytest", "engine", "--collect-only", "-q"], cwd=ROOT,
                               capture_output=True, text=True, check=False)

    assert collected.returncode == 0, collected.stdout[-3000:] + collected.stderr[-3000:]
