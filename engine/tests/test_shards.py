"""Sharding the slow tests: `gate_plugin`'s `--shard`, `--shard-durations` and `--record-durations`, judged through inner
pytest runs, and `sandbox/engine-tests.sh --shard` / `--not-slow`, judged by running the script with a fake `docker`,
`python`, `pyright` and `git` on PATH. The numbers in the names are the acceptance criteria."""
import collections
import json
import os
import pathlib
import re
import subprocess
import sys

import pytest

pytest_plugins = ["pytester"]

TESTS = pathlib.Path(__file__).resolve().parent
ROOT = TESTS.parents[1]
SCRIPT = ROOT / "sandbox" / "engine-tests.sh"
XDIST = ("-n", "2", "--dist", "loadfile")


@pytest.fixture
def inner(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> pytest.Pytester:
    """A pytester whose subprocess runs can load `-p gate_plugin`."""
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [str(TESTS), os.environ.get("PYTHONPATH", "")])))
    return pytester


def run(pytester: pytest.Pytester, *args: str) -> pytest.RunResult:
    return pytester.runpytest_subprocess("-p", "no:cacheprovider", "-p", "gate_plugin", *args)


def text_of(result: pytest.RunResult) -> str:
    return result.stdout.str() + "\n" + result.stderr.str()


def ran(output: str) -> list[str]:
    """The node ids `-v` reports as passed, with or without xdist, repeats included."""
    return [match.group(0) for line in output.splitlines() if "PASSED" in line
            if (match := re.search(r"[\w./-]+\.py::[\w:.\[\]-]+", line))]


def write(pytester: pytest.Pytester, files: dict[str, str]) -> None:
    pytester.makeini("[pytest]\n")
    for relative, source in files.items():
        path = pytester.path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")


def slow_module(*names: str) -> str:
    return "import pytest\n\npytestmark = pytest.mark.slow\n" + "".join(f"\ndef {name}():\n    pass\n" for name in names)


MIXED = {
    "tests/a/test_alpha.py": "import pytest\n\n@pytest.mark.slow\ndef test_al_one():\n    pass\n\n"
                             "def test_al_quick():\n    pass\n\n@pytest.mark.slow\ndef test_al_two():\n    pass\n",
    "tests/b/test_beta.py": "import pytest\n\n@pytest.mark.slow\nclass TestBeta:\n    def test_x(self):\n        pass\n\n"
                            "    def test_y(self):\n        pass\n\n@pytest.mark.slow\n"
                            "@pytest.mark.parametrize('n', [7, 8, 9])\ndef test_be_param(n):\n    pass\n",
    "tests/test_gamma.py": slow_module("test_ga"),
    "tests/test_delta.py": slow_module("test_de_new"),
    "tests/test_quick_only.py": "def test_qo():\n    pass\n",
}
MIXED_SLOW = [
    "tests/a/test_alpha.py::test_al_one", "tests/a/test_alpha.py::test_al_two",
    "tests/b/test_beta.py::TestBeta::test_x", "tests/b/test_beta.py::TestBeta::test_y",
    "tests/b/test_beta.py::test_be_param[7]", "tests/b/test_beta.py::test_be_param[8]",
    "tests/b/test_beta.py::test_be_param[9]",
    "tests/test_gamma.py::test_ga", "tests/test_delta.py::test_de_new",
]
# Part of the suite only: test_delta, one method and one parameter are absent.
MIXED_DURATIONS = {"tests/a/test_alpha.py::test_al_one": 40.0, "tests/a/test_alpha.py::test_al_two": 2.5,
                   "tests/b/test_beta.py::TestBeta::test_x": 11.0, "tests/b/test_beta.py::test_be_param[7]": 6.0,
                   "tests/b/test_beta.py::test_be_param[8]": 6.0, "tests/test_gamma.py::test_ga": 19.0}


@pytest.mark.parametrize("count, extra", [(3, ()), pytest.param(3, XDIST, marks=pytest.mark.slow), (1, ()),
                                           pytest.param(5, (), marks=pytest.mark.slow)],
                         ids=["three", "three-xdist", "one", "more-shards-than-modules"])
def test_1_every_slow_test_runs_in_exactly_one_shard_and_no_module_is_split(inner: pytest.Pytester, count, extra):
    write(inner, MIXED)
    (inner.path / "durations.json").write_text(json.dumps(MIXED_DURATIONS), encoding="utf-8")

    shards = []
    for k in range(1, count + 1):
        result = run(inner, "-v", f"--shard={k}/{count}", "--shard-durations=durations.json", *extra)
        shards.append(ran(result.stdout.str()))
        # A shard with no module has no test to run, and the contract gives it no exit status.
        if k <= 4:
            assert result.ret == pytest.ExitCode.OK, text_of(result)

    assert collections.Counter(nodeid for shard in shards for nodeid in shard) == collections.Counter(MIXED_SLOW), shards
    modules = [{nodeid.split("::")[0] for nodeid in shard} for shard in shards]
    assert sum(len(found) for found in modules) == 4, modules  # four modules hold slow tests: none is in two shards
    assert sum(1 for found in modules if found) == min(count, 4), modules


@pytest.mark.parametrize("value", ["0/3", "4/3", "1/0", "-1/3", "2", "x/3", "1/2/3", "1.5/3", "/3", "1/", ""])
def test_1_a_bad_shard_is_a_usage_error(inner: pytest.Pytester, value):
    write(inner, {"test_any.py": slow_module("test_a")})

    result = run(inner, f"--shard={value}")

    assert result.ret == pytest.ExitCode.USAGE_ERROR, text_of(result)
    # The option must exist and refuse the value, not be unknown.
    assert "unrecognized arguments" not in text_of(result) and "shard" in text_of(result), text_of(result)


def timed_modules(sizes: dict[str, int], quick: dict[str, int] | None = None) -> dict[str, str]:
    """Modules with `sizes[path]` slow tests test_0.. and `quick[path]` tests not marked slow."""
    return {path: "import pytest\n"
            + "".join(f"\n@pytest.mark.slow\ndef test_{i}():\n    pass\n" for i in range(size))
            + "".join(f"\ndef test_quick{i}():\n    pass\n" for i in range((quick or {}).get(path, 0)))
            for path, size in sizes.items()}


def modules_by_shard(pytester: pytest.Pytester, count: int, *args: str) -> list[set[str]]:
    found = []
    for k in range(1, count + 1):
        result = run(pytester, "-v", f"--shard={k}/{count}", *args)
        assert result.ret == pytest.ExitCode.OK, text_of(result)
        found.append({nodeid.split("::")[0] for nodeid in ran(result.stdout.str())})
    return found


# Weights a 8, b 7, c 6, d 5, e 1: a->1, b->2, c->2 (7 < 8), d->1 (8 < 13), e->1 (13 = 13, the lower number).
GREEDY = ({"test_a.py": 2, "test_b.py": 1, "test_c.py": 1, "test_d.py": 3, "test_e.py": 1}, {"test_e.py": 6},
          {"test_a.py::test_0": 4, "test_a.py::test_1": 4, "test_b.py::test_0": 7, "test_c.py::test_0": 6,
           "test_d.py::test_0": 2, "test_d.py::test_1": 2, "test_d.py::test_2": 1, "test_e.py::test_0": 1,
           "test_e.py::test_quick0": 500},  # not a slow test: it adds nothing to its module
          [{"test_a.py", "test_d.py", "test_e.py"}, {"test_b.py", "test_c.py"}])
# Mean of all five recorded values, stale ones included: 100 / 5 = 20, so q weighs 40 and sits alone.
STALE = ({"test_p.py": 1, "test_q.py": 2, "test_r.py": 1, "test_s.py": 1}, {},
         {"test_p.py::test_0": 10, "test_r.py::test_0": 9, "test_s.py::test_0": 1,
          "test_gone.py::test_0": 50, "test_s.py::test_removed": 30},
         [{"test_q.py"}, {"test_p.py", "test_r.py", "test_s.py"}])
# Nothing recorded: each test weighs 1.0. b 4->1, c 2->2, d 2->2, a 1->1 (4 = 4).
COUNTS = ({"test_a.py": 1, "test_b.py": 4, "test_c.py": 2, "test_d.py": 2}, {}, {},
          [{"test_a.py", "test_b.py"}, {"test_c.py", "test_d.py"}])


@pytest.mark.parametrize("sizes, quick, durations, expected", [GREEDY, STALE, COUNTS],
                         ids=["heaviest-first-to-lightest", "mean-for-unrecorded-and-stale", "nothing-recorded"])
def test_2_modules_are_balanced_by_recorded_seconds(inner: pytest.Pytester, sizes, quick, durations, expected):
    write(inner, timed_modules(sizes, quick))
    (inner.path / "durations.json").write_text(json.dumps(durations), encoding="utf-8")

    assert modules_by_shard(inner, len(expected), "--shard-durations=durations.json") == expected


def test_2_equal_weights_are_taken_in_path_order(inner: pytest.Pytester):
    paths = ["a/test_d.py", "b/test_a.py", "c/test_c.py", "d/test_b.py"]
    write(inner, timed_modules(dict.fromkeys(paths, 1)))
    (inner.path / "durations.json").write_text(json.dumps({f"{path}::test_0": 3.5 for path in paths}), encoding="utf-8")

    # Named in reverse, so collection order is not path order.
    found = modules_by_shard(inner, 3, "--shard-durations=durations.json", *reversed(paths))

    assert found == [{"a/test_d.py", "d/test_b.py"}, {"b/test_a.py"}, {"c/test_c.py"}]


def test_3_without_a_durations_file_every_test_weighs_the_same(inner: pytest.Pytester):
    sizes, quick, _, expected = COUNTS
    write(inner, timed_modules(sizes, {"test_a.py": 9, **quick}))

    assert modules_by_shard(inner, 2) == expected


@pytest.mark.parametrize("content", [None, "{not json", "[1, 2]", "12", '{"test_any.py::test_a": "3"}',
                                     '{"test_any.py::test_a": null}'],
                         ids=["missing", "not-json", "array", "number", "text-seconds", "null-seconds"])
def test_3_a_bad_durations_file_is_a_usage_error(inner: pytest.Pytester, content):
    write(inner, {"test_any.py": slow_module("test_a")})
    if content is not None:
        (inner.path / "secs_9k.json").write_text(content, encoding="utf-8")

    result = run(inner, "--shard=1/1", "--shard-durations=secs_9k.json")

    assert result.ret == pytest.ExitCode.USAGE_ERROR, text_of(result)
    assert "unrecognized arguments" not in text_of(result), text_of(result)


def section(result: pytest.RunResult, title: str) -> list[str]:
    lines = result.stdout.lines
    starts = [i for i, line in enumerate(lines) if re.fullmatch(rf"=+ {re.escape(title)} =+", line)]
    assert len(starts) == 1, result.stdout.str()
    body = []
    for line in lines[starts[0] + 1:]:
        if line.startswith("="):
            break
        if line.strip():
            body.append(line.strip())
    return body


@pytest.mark.parametrize("extra", [(), pytest.param(XDIST, marks=pytest.mark.slow)], ids=["one-process", "xdist"])
def test_4_the_summary_names_the_shard_s_modules_and_seconds(inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, extra):
    write(inner, {"tests/a/test_x.py": slow_module("test_one", "test_two"),
                  "tests/b/test_y.py": slow_module("test_one", "test_new", "test_newer"),
                  "tests/c/test_w.py": slow_module("test_one")})
    # Mean of the four recorded values: 20 / 4 = 5.0, so y weighs 4 + 5 + 5.
    (inner.path / "tests" / "durations.json").write_text(json.dumps({
        "tests/a/test_x.py::test_one": 12.34, "tests/a/test_x.py::test_two": 3.06,
        "tests/b/test_y.py::test_one": 4.0, "tests/c/test_w.py::test_one": 0.6}), encoding="utf-8")
    monkeypatch.chdir(inner.path / "tests")  # module paths are relative to rootdir, not to where pytest starts

    first = run(inner, "--shard=1/2", "--shard-durations=durations.json", *extra)
    second = run(inner, "--shard=2/2", "--shard-durations=durations.json", *extra)

    assert first.ret == pytest.ExitCode.OK, text_of(first)
    assert second.ret == pytest.ExitCode.OK, text_of(second)
    assert section(first, "shard 1/2") == ["tests/a/test_x.py: 15.4s"]
    assert sorted(section(second, "shard 2/2")) == sorted([
        "tests/b/test_y.py: 14.0s", "tests/c/test_w.py: 0.6s", "2 tests with no recorded duration"])


RECORD_CONFTEST = """\
import time

import pytest

@pytest.fixture(scope="session")
def pool():
    time.sleep(0.5)
    yield
    time.sleep(0.5)

@pytest.fixture
def heavy():
    time.sleep(0.15)
    yield
    time.sleep(0.15)
"""

RECORDED = {
    "test_a.py": "import time\n\nimport pytest\n\npytestmark = pytest.mark.slow\n\n"
                 "def test_z_first(pool):\n    time.sleep(0.05)\n\n"
                 "def test_b_phases(heavy):\n    time.sleep(0.15)\n",
    "test_b.py": "import pytest\n\n@pytest.mark.slow\ndef test_fails():\n    assert False\n\n"
                 "def test_unmarked():\n    pass\n",
    "test_c.py": "import time\n\nimport pytest\n\npytestmark = pytest.mark.slow\n\n"
                 "def test_last(pool):\n    time.sleep(0.05)\n",
}


@pytest.mark.slow
@pytest.mark.parametrize("extra", [(), XDIST], ids=["one-process", "xdist"])
def test_5_record_durations_writes_the_slow_tests_own_seconds(inner: pytest.Pytester, extra):
    write(inner, RECORDED)
    inner.makeconftest(RECORD_CONFTEST)
    target = inner.path / "made" / "for" / "it" / "secs.json"

    result = run(inner, "--record-durations=made/for/it/secs.json", *extra)

    assert result.ret == pytest.ExitCode.TESTS_FAILED, text_of(result)
    result.assert_outcomes(passed=4, failed=1)
    text = target.read_text(encoding="utf-8")
    recorded = json.loads(text)
    assert list(recorded) == ["test_a.py::test_b_phases", "test_a.py::test_z_first", "test_b.py::test_fails",
                              "test_c.py::test_last"], text
    assert re.search(r'^[ \t]+"test_a\.py::test_b_phases"', text, re.MULTILINE), text
    assert 0.43 <= recorded["test_a.py::test_b_phases"] < 0.8, recorded  # setup + call + teardown
    # Neither the session fixture's setup nor its teardown, which the process's last test runs.
    assert 0.04 <= recorded["test_a.py::test_z_first"] < 0.45, recorded
    assert 0.04 <= recorded["test_c.py::test_last"] < 0.45, recorded
    assert 0 <= recorded["test_b.py::test_fails"] < 0.45, recorded


def test_5_record_durations_with_a_shard_records_that_shard_only(inner: pytest.Pytester):
    write(inner, timed_modules({"test_a.py": 1, "test_b.py": 2}, {"test_b.py": 1}))

    result = run(inner, "--shard=2/2", "--record-durations=secs.json")

    assert result.ret == pytest.ExitCode.OK, text_of(result)
    assert list(json.loads((inner.path / "secs.json").read_text(encoding="utf-8"))) == ["test_a.py::test_0"]


FAKES = {
    "docker": """\
case "$1" in
    compose)
        while [ $# -gt 0 ] && [ "$1" != sh ]; do shift; done
        cd "$FAKE_WORK" && exec "$@" ;;
esac
exit 0
""",
    "python": """\
if [ "$1 $2" = "-m pytest" ]; then
    if [ -n "$FAKE_REAL_PYTHON" ]; then
        shift 2
        exec "$FAKE_REAL_PYTHON" -m pytest -p no:cacheprovider -p gate_plugin "$@"
    fi
    exit "${FAKE_PYTEST_STATUS:-0}"
fi
""",
    "pyright": "",
    "git": '[ -z "$FAKE_GIT_FAILS" ] || exit 128\ncase "$*" in *merge-base*) echo 0123abc ;; esac\n',
}


def script(tmp_path: pathlib.Path, *args: str, **env: str) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    """Runs engine-tests.sh with the fakes; returns the result and every call the fakes got, as [program, *arguments]."""
    fakes, work, log = tmp_path / "fakes", tmp_path / "work", tmp_path / "calls.log"
    fakes.mkdir(exist_ok=True)
    work.mkdir(exist_ok=True)
    log.write_text("")
    record = r'{ printf "%s" "${0##*/}"; for a; do printf "\t%s" "$a"; done; echo; } >> "$FAKE_LOG"'
    for name, body in FAKES.items():
        # docker's arguments hold the whole container script, so only its subcommand is recorded.
        own = r'printf "docker\t%s\n" "$1" >> "$FAKE_LOG"' if name == "docker" else record
        (fakes / name).write_text("\n".join(["#!/bin/sh", own, body]), encoding="utf-8", newline="\n")
        (fakes / name).chmod(0o755)
    environment = {**os.environ, "PATH": f"{fakes}{os.pathsep}{os.environ['PATH']}", "FAKE_LOG": str(log),
                   "FAKE_WORK": str(work),
                   "PYTHONPATH": os.pathsep.join(filter(None, [str(TESTS), os.environ.get("PYTHONPATH", "")])), **env}
    result = subprocess.run(["sh", str(SCRIPT), *args], cwd=ROOT, env=environment, capture_output=True, text=True,
                            check=False, timeout=60)
    return result, [line.split("\t") for line in log.read_text(encoding="utf-8").splitlines()]


def pytest_arguments(calls: list[list[str]]) -> list[str]:
    [call] = [call for call in calls if call[:3] == ["python", "-m", "pytest"]]
    return call[3:]


def tools_called(calls: list[list[str]]) -> set[str]:
    return {" ".join(call[:3]) if call[0] == "python" else call[0] for call in calls}


def project(tmp_path: pathlib.Path) -> None:
    """The repository as the container sees it: rootdir is engine/, the script's paths are relative to its parent."""
    tests = tmp_path / "work" / "engine" / "tests"
    tests.mkdir(parents=True)
    (tests.parent / "pytest.ini").write_text("[pytest]\n")
    (tests / "test_one.py").write_text(slow_module("test_big") + "\n", encoding="utf-8")
    (tests / "test_two.py").write_text(slow_module("test_mid"), encoding="utf-8")
    (tests / "test_three.py").write_text(slow_module("test_small") + "\n", encoding="utf-8")
    (tests / "test_free.py").write_text("def test_quick():\n    pass\n", encoding="utf-8")
    (tests / "slow_durations.json").write_text(json.dumps({
        "tests/test_one.py::test_big": 1, "tests/test_two.py::test_mid": 5, "tests/test_three.py::test_small": 3}))


def names(output: str) -> list[str]:
    return sorted(nodeid.rpartition("::")[2] for nodeid in ran(output))


# By the recorded seconds: mid (5) alone; small (3) and big (1) together. Without them, big and small would share.
@pytest.mark.parametrize("args, shard, expected", [
    (("--shard", "1/2"), "1/2", ["test_mid"]),
    (("--shard=2/2",), "2/2", ["test_big", "test_small"]),
], ids=["separate-value", "equals"])
def test_6_shard_runs_only_pytest_on_that_shard(tmp_path: pathlib.Path, args, shard, expected):
    project(tmp_path)

    result, calls = script(tmp_path, *args, "--workers", "0", "-v", FAKE_REAL_PYTHON=sys.executable, FAKE_GIT_FAILS="1")

    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert names(result.stdout) == expected, result.stdout
    assert {f"--shard={shard}", "--shard-durations=engine/tests/slow_durations.json"} <= set(pytest_arguments(calls))
    assert not tools_called(calls) & {"git", "pyright", "python -m pyflakes"}, calls


def test_6_shard_passes_other_arguments_and_workers_to_pytest_and_keeps_its_status(tmp_path: pathlib.Path):
    result, calls = script(tmp_path, "--shard", "3/4", "--workers", "2", "--record-durations=out/s.json", "-k", "a or b",
                           FAKE_PYTEST_STATUS="1", FAKE_GIT_FAILS="1")

    assert result.returncode == 1, result.stdout + result.stderr
    arguments = pytest_arguments(calls)
    assert arguments[-3:] == ["--record-durations=out/s.json", "-k", "a or b"], arguments
    assert "--shard=3/4" in arguments, arguments
    assert "-n 2 --dist loadfile" in " ".join(arguments), arguments


def test_6_not_slow_runs_lint_types_and_no_slow_test(tmp_path: pathlib.Path):
    project(tmp_path)

    result, calls = script(tmp_path, "--not-slow", "--workers", "0", "-v",
                           FAKE_REAL_PYTHON=sys.executable, FAKE_GIT_FAILS="1")

    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert names(result.stdout) == ["test_quick"], result.stdout
    assert {"pyright", "python -m pyflakes"} <= tools_called(calls), calls
    assert "git" not in tools_called(calls), calls


@pytest.mark.parametrize("args", [
    ("--all", "--not-slow"), ("--shard", "1/2", "--all"), ("--not-slow", "--shard=2/3"), ("--all", "--shard=1/4"),
    ("--shard",), ("--shard=",), ("--shard", "0/4"), ("--shard=5/4",), ("--shard", "1/0"), ("--shard", "3"),
    ("--shard=a/b",), ("--shard", "1/2/3"), ("--shard=-1/4",), ("--shard", "1/"), ("--shard", "/4"),
], ids=" ".join)
def test_6_conflicting_or_bad_options_exit_2_before_docker(tmp_path: pathlib.Path, args):
    result, calls = script(tmp_path, *args)

    assert result.returncode == 2, result.stdout + result.stderr
    assert result.stderr.startswith("engine-tests:"), result.stderr
    assert calls == []


@pytest.mark.parametrize("args, needs_git", [(("--all",), False), ((), True)], ids=["all", "default"])
def test_6_all_and_the_default_are_unchanged(tmp_path: pathlib.Path, args, needs_git):
    result, calls = script(tmp_path, *args)

    assert result.returncode == 0, result.stdout + result.stderr
    assert {"pyright", "python -m pyflakes", "python -m pytest"} <= tools_called(calls), calls
    assert ("git" in tools_called(calls)) is needs_git, calls
    assert ("python tools/changed_tests.py" in tools_called(calls)) is needs_git, calls
    arguments = pytest_arguments(calls)
    assert arguments[0] == "engine" and arguments[1].startswith("--slow-tests-from="), arguments
    assert arguments[2:] == ["-n", "auto", "--dist", "loadfile"], arguments


def test_6_the_usage_comment_lists_the_new_options():
    comment = []
    for line in SCRIPT.read_text(encoding="utf-8").splitlines():
        if not line.startswith("#"):
            break
        comment.append(line)

    usage = "\n".join(comment)
    assert "engine-tests.sh --not-slow" in usage and "engine-tests.sh --shard" in usage, usage


@pytest.mark.parametrize("args", [
    ("-v", "--shard", "1/4"), ("--all", "-k", "x", "--shard=1/4"), ("-x", "--all"), ("-k", "x", "--not-slow"),
    ("--workers", "2", "-q", "--shard=2/3"), ("--not-slow", "-v", "--all"), ("-v", "-x", "--shard"),
], ids=" ".join)
def test_9_a_mode_option_after_a_pytest_argument_exits_2_before_docker(tmp_path: pathlib.Path, args):
    result, calls = script(tmp_path, *args)

    assert result.returncode == 2, result.stdout + result.stderr
    assert result.stderr.startswith("engine-tests:"), result.stderr
    assert calls == []


def test_9_other_late_arguments_that_only_look_alike_still_reach_pytest(tmp_path: pathlib.Path):
    late = ["-v", "--shard-durations=d.json", "--allow-x", "--not-slower"]

    result, calls = script(tmp_path, "--all", *late)

    assert result.returncode == 0, result.stdout + result.stderr
    assert pytest_arguments(calls)[-4:] == late, calls
