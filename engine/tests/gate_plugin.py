"""The `slow` marker for the engine's suite. A test that needs Spark (the `spark` fixture, or a process that starts
spark-submit or the PySpark runner) must be marked slow; `--slow-tests-from=FILE` keeps only the slow tests of the
listed test modules; the terminal summary lists the slowest tests not marked slow and fails the session if any took
longer than `slow_threshold`; and `-n auto` starts as many pytest-xdist workers as the cores and memory allow.
`--shard=K/N` keeps only the slow tests of shard K, split test by test and balanced by `--shard-durations=FILE`: a
test weighs its recorded seconds (unrecorded, the mean of its file's recorded tests, or of every recorded test), and a
module's shared setup (module- and class-scoped fixtures, and session- or package-scoped ones the module defines) counts
once in each shard the module lands in. `--record-durations=FILE` writes such a file from the slow tests that ran: each
test's own seconds under its node id, and each module's shared setup under its path."""
import json
import math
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
# start does not yet show: the sandbox's SQL Server growing to its 4 GB limit.
# At 4 GiB, two workers filled a 12 GB VM; at 6 GiB, two workers lost CI's 16 GB runner.
WORKER_MEMORY = 8 * 1024**3
_KEEP = pytest.StashKey[object]()  # "all" or the set of listed module paths
_SPARK_STARTS = pytest.StashKey[list]()
_SHARD = pytest.StashKey[tuple[int, int]]()  # (K, N)
_RECORDED = pytest.StashKey[dict]()  # node id or module path -> seconds, from --shard-durations
_SHARD_LINES = pytest.StashKey[list]()  # the shard's section of the terminal summary
_SHARED = pytest.StashKey[float]()  # seconds a test's phase spent setting up session-scoped fixtures
_FIXTURES = pytest.StashKey[float]()  # ... setting up fixtures of any scope wider than function
_MODULE = pytest.StashKey[float]()  # ... setting up its module's shared fixtures
_LAST = pytest.StashKey[bool]()  # the process's last test, whose teardown finalises the session-scoped fixtures
_running: list[pytest.Item] = []  # tests in their setup, call or teardown, innermost last


def default_workers(cores: int, memory_bytes: int) -> int:
    return max(1, min(cores, memory_bytes // WORKER_MEMORY))


@pytest.hookimpl(optionalhook=True, tryfirst=True)  # before pytest-xdist's own answer
def pytest_xdist_auto_num_workers(config) -> int:
    meminfo = pathlib.Path("/proc/meminfo").read_text()
    available = next(int(line.split()[1]) * 1024 for line in meminfo.splitlines() if line.startswith("MemAvailable:"))
    return default_workers(len(os.sched_getaffinity(0)), available)


def _read_durations(file: pathlib.Path) -> dict[str, float]:
    try:
        durations = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise pytest.UsageError(f"--shard-durations: cannot read {file}: {error}") from error
    if not isinstance(durations, dict) or not all(type(s) in (int, float) and 0 <= s < math.inf for s in durations.values()):
        raise pytest.UsageError(f"--shard-durations: {file} is not a JSON object of test node id or module path -> seconds")
    return durations


def _shard(config, items) -> set:
    """The items of shard K: tests, heaviest first, each go to the shard where it adds least, counting its module's
    shared setup once in each shard the module lands in."""
    number, count = config.stash[_SHARD]
    recorded = config.stash[_RECORDED]
    modules: dict[str, list] = {}
    for item in items:
        modules.setdefault(item.nodeid.split("::")[0], []).append(item)
    known = [recorded[item.nodeid] for item in items if item.nodeid in recorded]
    mean = sum(known) / len(known) if known else 1.0
    weights = {}
    for tests in modules.values():
        own = [recorded[item.nodeid] for item in tests if item.nodeid in recorded]
        for item in tests:
            weights[item] = recorded.get(item.nodeid, sum(own) / len(own) if own else mean)
    setup = {path: recorded.get(path, 0.0) for path in modules}
    loads = [0.0] * count
    held: list[dict[str, float]] = [{} for _ in range(count)]  # module path -> seconds, per shard
    kept = set()
    for item in sorted(items, key=lambda item: (-weights[item], item.nodeid)):
        path = item.nodeid.split("::")[0]
        costs = [weights[item] + (0.0 if path in held[k] else setup[path]) for k in range(count)]
        k = min(range(count), key=lambda k: (loads[k] + costs[k], k))
        loads[k] += costs[k]
        held[k][path] = held[k].get(path, 0.0) + costs[k]
        if k == number - 1:
            kept.add(item)
    mine = held[number - 1]
    lines = [f"estimated {loads[number - 1]:.1f}s; every shard: " + ", ".join(f"{load:.1f}s" for load in loads)]
    for path in sorted(mine, key=lambda path: (-mine[path], path)):
        share = sum(item in kept for item in modules[path])
        part = f", {share} of {len(modules[path])} tests" if share < len(modules[path]) else ""
        lines.append(f"{path}: {mine[path]:.1f}s{part}")
    unrecorded = [item for item in kept if item.nodeid not in recorded]
    if unrecorded:
        bare = sum(all(test.nodeid not in recorded for test in modules[item.nodeid.split("::")[0]]) for item in unrecorded)
        lines.append(f"{len(unrecorded)} tests with no recorded duration"
                     + (f", {bare} of them in files with none recorded" if bare else ""))
    config.stash[_SHARD_LINES] = lines
    if hasattr(config, "workeroutput"):  # the controller prints them
        config.workeroutput["shard_lines"] = lines
    return kept


def pytest_addoption(parser):
    parser.addoption("--slow-tests-from", metavar="FILE",
                     help="keep only the slow tests of the test modules FILE lists, one per line ('all' keeps every one)")
    parser.addoption("--shard", metavar="K/N", help="keep only the slow tests of shard K of N")
    parser.addoption("--shard-durations", metavar="FILE",
                     help="JSON object, test node id -> seconds and test module path -> seconds of its shared setup, that "
                          "--shard balances by (without it every test weighs 1)")
    parser.addoption("--record-durations", metavar="FILE", help="write that JSON for the slow tests that ran")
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
    shard = config.getoption("shard")
    if shard is not None:
        match = re.fullmatch(r"([0-9]+)/([0-9]+)", shard)
        if match is None or not 1 <= int(match[1]) <= int(match[2]):
            raise pytest.UsageError(f"--shard takes K/N with 1 <= K <= N, not {shard!r}")
        config.stash[_SHARD] = (int(match[1]), int(match[2]))
    durations = config.getoption("shard_durations")
    config.stash[_RECORDED] = {} if durations is None else _read_durations(config.invocation_params.dir / durations)
    if not hasattr(config, "workerinput"):
        config.pluginmanager.register(_Controller(config), "gate_plugin_controller")


def pytest_collection_modifyitems(config, items):
    keep = config.stash.get(_KEEP, "all")
    dropped = set()
    if keep != "all":
        dropped = {item for item in items if item.get_closest_marker("slow") and item.path.resolve() not in keep}
    if _SHARD in config.stash:
        kept = _shard(config, [item for item in items if item.get_closest_marker("slow") and item not in dropped])
        dropped = set(items) - kept
    deselected = [item for item in items if item in dropped]
    if deselected:
        items[:] = [item for item in items if item not in dropped]
        config.hook.pytest_deselected(items=deselected)
        if hasattr(config, "workeroutput"):  # the controller reports what the workers deselected
            config.workeroutput["deselected"] = [item.nodeid for item in deselected]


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
    """Times each shared fixture's setup: it is not the time of the test that happens to set it up first (which, with
    pytest-xdist workers, is a different test on each worker). A session- or package-scoped one is shared by the whole
    run; a module- or class-scoped one, or a session- or package-scoped one the test module defines, is its module's.
    A test not marked slow leaves out only session-scoped setup: package-scoped setup counts against slow_threshold."""
    if fixturedef.scope == "function" or not _running:
        return (yield)
    item = _running[-1]
    started = time.perf_counter()
    try:
        return (yield)
    finally:
        took = time.perf_counter() - started
        item.stash[_FIXTURES] = item.stash.get(_FIXTURES, 0.0) + took
        if fixturedef.scope == "session":
            item.stash[_SHARED] = item.stash.get(_SHARED, 0.0) + took
        if fixturedef.scope in ("module", "class") or fixturedef.baseid == item.nodeid.split("::")[0]:
            item.stash[_MODULE] = item.stash.get(_MODULE, 0.0) + took


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    if "spark" in getattr(item, "fixturenames", ()) and item.get_closest_marker("slow") is None:
        pytest.fail(f"{item.nodeid} uses the spark fixture but is not marked slow: mark it @pytest.mark.slow", pytrace=False)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    report.marked_slow = item.get_closest_marker("slow") is not None
    report.finalises_session = call.when == "teardown" and item.stash.get(_LAST, False)
    report.shared_setup = item.stash.get(_SHARED, 0.0)  # of this phase
    report.fixture_setup = item.stash.get(_FIXTURES, 0.0)
    report.module_setup = item.stash.get(_MODULE, 0.0)
    item.stash[_SHARED] = item.stash[_FIXTURES] = item.stash[_MODULE] = 0.0
    started = item.stash.get(_SPARK_STARTS, [])
    if started:
        report.outcome = "failed"
        report.longrepr = (f"{item.nodeid} started Spark but is not marked slow: mark it @pytest.mark.slow\n"
                           + "\n".join(f"  command: {command}" for command in started))
        started.clear()
    return report


class _Controller:
    """Times the tests, on the controller, from every worker's reports."""

    def __init__(self, config):
        self.config = config
        self.threshold = config.getini("slow_threshold")
        self.durations: dict[str, float] = {}  # of the tests not marked slow
        self.slow_durations: dict[str, float] = {}
        self.module_setup: dict[str, float] = {}  # module path -> seconds of its shared setup
        self.slowest: list[tuple[str, float]] = []
        self.deselected: set[str] = set()

    def pytest_runtest_logreport(self, report):
        # The last test's teardown finalises every session-scoped fixture (stopping Spark), and a session-scoped
        # fixture's setup is shared by the run: neither is the test's time. A slow test's time also leaves out
        # package-scoped setup and its module's shared setup, which is recorded under the module's path.
        slow = getattr(report, "marked_slow", False)
        own = max(0.0, report.duration - getattr(report, "fixture_setup" if slow else "shared_setup", 0.0))
        if getattr(report, "finalises_session", False):
            own = 0.0
        module = report.nodeid.split("::")[0]
        self.module_setup[module] = self.module_setup.get(module, 0.0) + getattr(report, "module_setup", 0.0)
        durations = self.slow_durations if slow else self.durations
        durations[report.nodeid] = durations.get(report.nodeid, 0.0) + own

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        output = getattr(node, "workeroutput", {})
        if "shard_lines" in output:  # every worker splits alike
            self.config.stash[_SHARD_LINES] = output["shard_lines"]
        new = [nodeid for nodeid in output.get("deselected", []) if nodeid not in self.deselected]
        self.deselected.update(new)
        # The controller has no items to pass to pytest_deselected, so it counts the workers' in the terminal summary.
        reporter = self.config.pluginmanager.get_plugin("terminalreporter")
        if new and reporter is not None:
            reporter.stats.setdefault("deselected", []).extend(new)

    def pytest_sessionfinish(self, session):
        self.slowest = sorted(self.durations.items(), key=lambda pair: -pair[1])[:10]
        if session.exitstatus == 0 and any(duration > self.threshold for _, duration in self.slowest):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        record = self.config.getoption("record_durations")
        if record is not None:
            file = self.config.invocation_params.dir / record
            file.parent.mkdir(parents=True, exist_ok=True)
            modules = {nodeid.split("::")[0] for nodeid in self.slow_durations}
            recorded = self.slow_durations | {module: self.module_setup.get(module, 0.0) for module in modules}
            file.write_text(json.dumps(recorded, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def pytest_terminal_summary(self, terminalreporter):
        if _SHARD in self.config.stash:
            terminalreporter.write_sep("=", "shard {}/{}".format(*self.config.stash[_SHARD]))
            for line in self.config.stash.get(_SHARD_LINES, []):
                terminalreporter.write_line(line)
        terminalreporter.write_sep("=", "slowest tests not marked slow")
        for nodeid, duration in self.slowest:
            over = f"  over slow_threshold ({self.threshold:g}s)" if duration > self.threshold else ""
            terminalreporter.write_line(f"{duration:.2f}s {nodeid}{over}")
