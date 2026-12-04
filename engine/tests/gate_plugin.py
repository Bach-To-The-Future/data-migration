"""The `slow` marker for the engine's suite. A test that needs Spark (the `spark` fixture, or a process that starts
spark-submit or the PySpark runner) must be marked slow; `--slow-tests-from=FILE` keeps only the slow tests of the
listed test modules; the terminal summary lists the slowest tests not marked slow and fails the session if any took
longer than `slow_threshold`; and `-n auto` starts as many pytest-xdist workers as the cores and memory allow."""
import os
import pathlib
import re
import sys
import time

import pytest

SPARK_PROGRAMS = {"spark-submit", "spark-submit.cmd"}
# The PySpark runner's module (migrt.targets.pyspark, module runner_process), recognised by its last name: written whole,
# the name would make tools/changed_tests.py count it as an import, and so every test, through conftest, as depending on
# the runner and on the support library it imports.
RUNNER_NAME = "runner_process"
# A worker's whole share: its session's 4 GB Spark driver, the JVM's overhead beyond its heap, the Spark of a
# reconciliation it starts (runner_process, at Spark's default size) and Python, plus what the memory available at the
# start does not yet show: the sandbox's SQL Server growing to its 4 GB limit, and the SQL Server the tracer's test starts.
# At 4 GiB, two workers filled a 12 GB VM; at 6 GiB, two workers lost CI's 16 GB runner.
WORKER_MEMORY = 8 * 1024**3
_KEEP = pytest.StashKey[object]()  # "all" or the set of listed module paths
_SPARK_STARTS = pytest.StashKey[list]()
_SHARED = pytest.StashKey[float]()  # seconds a test's setup spent setting up session-scoped fixtures
_LAST = pytest.StashKey[bool]()  # the process's last test, whose teardown finalises the session-scoped fixtures
_running: list[pytest.Item] = []  # tests in their setup, call or teardown, innermost last


def default_workers(cores: int, memory_bytes: int) -> int:
    return max(1, min(cores, memory_bytes // WORKER_MEMORY))


@pytest.hookimpl(optionalhook=True, tryfirst=True)  # before pytest-xdist's own answer
def pytest_xdist_auto_num_workers(config) -> int:
    meminfo = pathlib.Path("/proc/meminfo").read_text()
    available = next(int(line.split()[1]) * 1024 for line in meminfo.splitlines() if line.startswith("MemAvailable:"))
    return default_workers(len(os.sched_getaffinity(0)), available)


def pytest_addoption(parser):
    parser.addoption("--slow-tests-from", metavar="FILE",
                     help="keep only the slow tests of the test modules FILE lists, one per line ('all' keeps every one)")
    parser.addini("slow_threshold", "seconds a test not marked slow may take", type="float", default=5.0)


def pytest_configure(config):
    config.addinivalue_line("markers", "slow: the test needs Spark or takes longer than slow_threshold")
    listing = config.getoption("slow_tests_from")
    if listing is not None:
        base = config.invocation_params.dir
        file = base / listing
        if not file.is_file():
            raise pytest.UsageError(f"--slow-tests-from: {file} does not exist")
        lines = {line.strip() for line in file.read_text().splitlines() if line.strip()}
        config.stash[_KEEP] = "all" if "all" in lines else {(base / line).resolve() for line in lines}
    if not hasattr(config, "workerinput"):
        config.pluginmanager.register(_Controller(config), "gate_plugin_controller")


def pytest_collection_modifyitems(config, items):
    keep = config.stash.get(_KEEP, "all")
    if keep == "all":
        return
    deselected = [item for item in items if item.get_closest_marker("slow") and item.path.resolve() not in keep]
    if deselected:
        dropped = set(deselected)
        items[:] = [item for item in items if item not in dropped]
        config.hook.pytest_deselected(items=deselected)
        if hasattr(config, "workeroutput"):  # the controller reports what the workers deselected
            config.workeroutput["slow_deselected"] = [item.nodeid for item in deselected]


def _text(arg) -> str:
    return os.fsdecode(arg) if isinstance(arg, (str, bytes, os.PathLike)) else str(arg)


def _starts_spark(command) -> bool:
    """Never raises: the audit hook runs inside the test's own Popen. A one-string command (as on Windows) is split
    on whitespace outside double quotes, keeping backslashes."""
    if isinstance(command, (str, bytes, os.PathLike)):
        command = [token.strip('"') for token in re.findall(r'"[^"]*"|\S+', _text(command))]
    return any(arg.rpartition(".")[2] == RUNNER_NAME or pathlib.PureWindowsPath(arg).name in SPARK_PROGRAMS
               for arg in map(_text, command))


def _record_spark(event, args):
    if event == "subprocess.Popen" and _running and _starts_spark(args[1]):
        item = _running[-1]
        if item.get_closest_marker("slow") is None:
            item.stash.setdefault(_SPARK_STARTS, []).append(args[1])


sys.addaudithook(_record_spark)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    item.stash[_LAST] = nextitem is None
    _running.append(item)
    try:
        return (yield)
    finally:
        _running.pop()


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(fixturedef, request):
    """Times each session-scoped fixture's setup: it is shared by the whole run, so it is not the time of the test that
    happens to set it up first (which, with pytest-xdist workers, is a different test on each worker)."""
    if fixturedef.scope != "session" or not _running:
        return (yield)
    started = time.perf_counter()
    try:
        return (yield)
    finally:
        _running[-1].stash[_SHARED] = _running[-1].stash.get(_SHARED, 0.0) + time.perf_counter() - started


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    if "spark" in getattr(item, "fixturenames", ()) and item.get_closest_marker("slow") is None:
        pytest.fail(f"{item.nodeid} uses the spark fixture but is not marked slow: mark it @pytest.mark.slow", pytrace=False)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    report.marked_slow = item.get_closest_marker("slow") is not None
    report.finalises_session = call.when == "teardown" and item.stash.get(_LAST, False)
    report.shared_setup = item.stash.get(_SHARED, 0.0) if call.when == "setup" else 0.0
    started = item.stash.get(_SPARK_STARTS, [])
    if started:
        report.outcome = "failed"
        report.longrepr = (f"{item.nodeid} started Spark but is not marked slow: mark it @pytest.mark.slow\n"
                           + "\n".join(f"  command: {command}" for command in started))
        started.clear()
    return report


class _Controller:
    """Times the tests not marked slow, on the controller, from every worker's reports."""

    def __init__(self, config):
        self.config = config
        self.threshold = config.getini("slow_threshold")
        self.durations: dict[str, float] = {}
        self.slowest: list[tuple[str, float]] = []
        self.deselected: set[str] = set()

    def pytest_runtest_logreport(self, report):
        # The last test's teardown finalises every session-scoped fixture (stopping Spark), and a session-scoped
        # fixture's setup is shared by the run: neither is the test's time.
        if not getattr(report, "marked_slow", False) and not getattr(report, "finalises_session", False):
            own = max(0.0, report.duration - getattr(report, "shared_setup", 0.0))
            self.durations[report.nodeid] = self.durations.get(report.nodeid, 0.0) + own

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        new = [nodeid for nodeid in getattr(node, "workeroutput", {}).get("slow_deselected", []) if nodeid not in self.deselected]
        self.deselected.update(new)
        # The controller has no items to pass to pytest_deselected, so it counts the workers' in the terminal summary.
        reporter = self.config.pluginmanager.get_plugin("terminalreporter")
        if new and reporter is not None:
            reporter.stats.setdefault("deselected", []).extend(new)

    def pytest_sessionfinish(self, session):
        self.slowest = sorted(self.durations.items(), key=lambda pair: -pair[1])[:10]
        if session.exitstatus == 0 and any(duration > self.threshold for _, duration in self.slowest):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED

    def pytest_terminal_summary(self, terminalreporter):
        terminalreporter.write_sep("=", "slowest tests not marked slow")
        for nodeid, duration in self.slowest:
            over = f"  over slow_threshold ({self.threshold:g}s)" if duration > self.threshold else ""
            terminalreporter.write_line(f"{duration:.2f}s {nodeid}{over}")
