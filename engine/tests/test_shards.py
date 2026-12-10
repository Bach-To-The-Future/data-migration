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
# Part of the suite only: test_delta, one method and one parameter are absent. Beyond it: a test and a module that are
# not collected, and a module key for one that is.
MIXED_DURATIONS = {"tests/a/test_alpha.py::test_al_one": 40.0, "tests/a/test_alpha.py::test_al_two": 2.5,
                   "tests/b/test_beta.py::TestBeta::test_x": 11.0, "tests/b/test_beta.py::test_be_param[7]": 6.0,
                   "tests/b/test_beta.py::test_be_param[8]": 6.0, "tests/test_gamma.py::test_ga": 19.0,
                   "tests/b/test_beta.py": 4.0, "tests/test_gone.py::test_x": 80.0, "tests/test_gone.py": 3.0,
                   "tests/a/test_alpha.py::test_al_removed": 7.0}
KEPT_BY_LISTING = ["tests/a/test_alpha.py::test_al_one", "tests/a/test_alpha.py::test_al_two",
                   "tests/test_gamma.py::test_ga"]


@pytest.mark.parametrize("count, extra, durations, listed", [
    (3, (), MIXED_DURATIONS, False),
    pytest.param(3, XDIST, MIXED_DURATIONS, False, marks=pytest.mark.slow),
    (1, (), MIXED_DURATIONS, False),
    (2, (), {}, False),
    (2, (), None, False),
    (2, (), MIXED_DURATIONS, True),
    pytest.param(11, (), MIXED_DURATIONS, False, marks=pytest.mark.slow),
], ids=["three", "three-xdist", "one", "two-nothing-recorded", "two-no-durations-file", "two-slow-tests-from",
        "more-shards-than-tests"])
def test_1_every_slow_test_runs_in_exactly_one_shard(inner: pytest.Pytester, count, extra, durations, listed):
    write(inner, MIXED)
    args = []
    if durations is not None:
        (inner.path / "durations.json").write_text(json.dumps(durations), encoding="utf-8")
        args.append("--shard-durations=durations.json")
    if listed:
        (inner.path / "keep.txt").write_text("tests/a/test_alpha.py\ntests/test_gamma.py\n", encoding="utf-8")
        args.append("--slow-tests-from=keep.txt")

    shards = []
    for k in range(1, count + 1):
        result = run(inner, "-v", f"--shard={k}/{count}", *args, *extra)
        shards.append(ran(result.stdout.str()))
        if shards[-1]:  # a shard with no test has no test to run, and the contract gives it no exit status
            assert result.ret == pytest.ExitCode.OK, text_of(result)

    expected = KEPT_BY_LISTING if listed else MIXED_SLOW
    assert collections.Counter(nodeid for shard in shards for nodeid in shard) == collections.Counter(expected), shards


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


def shard_contents(pytester: pytest.Pytester, count: int, *args: str) -> list[set[str]]:
    found = []
    for k in range(1, count + 1):
        result = run(pytester, "-v", f"--shard={k}/{count}", *args)
        assert result.ret == pytest.ExitCode.OK, text_of(result)
        found.append(set(ran(result.stdout.str())))
    return found


# Weights: f::test_0 2 and f::test_1 10 recorded; f::test_2 the mean of its file's recorded slow tests, (2 + 10) / 2 = 6
# (not f::test_gone, which is not collected, nor f::test_quick0, which is not slow); g::test_0 7 recorded; h::test_0, in
# a file with nothing recorded, the mean of every recorded collected slow test, (2 + 10 + 7) / 3 = 6.33 (not test_gone's,
# nor the module keys). Every s(f) is 0. In order: f1 10, g0 7, h0 6.33, f2 6, f0 2.
# f1 -> 1 [10, 0]; g0 -> 2 (7 < 17) [10, 7]; h0 -> 2 (13.33 < 16.33) [10, 13.33]; f2 -> 1 (16 < 19.33) [16, 13.33];
# f0 -> 2 (15.33 < 18).
FILE_MEAN = ({"test_f.py": 3, "test_g.py": 1, "test_h.py": 1}, {"test_f.py": 1},
             {"test_f.py::test_0": 2, "test_f.py::test_1": 10, "test_f.py::test_gone": 100,
              "test_f.py::test_quick0": 500, "test_g.py::test_0": 7, "test_gone.py::test_0": 1000,
              "test_f.py": 0.0, "test_g.py": 0.0, "test_gone.py": 50},
             [{"test_f.py::test_1", "test_f.py::test_2"}, {"test_g.py::test_0", "test_h.py::test_0", "test_f.py::test_0"}])
# No test recorded, so each weighs 1.0; s(a) = 2.5, s(b) = 0. In node id order: a0 -> 1 (3.5 = 3.5, the lower number)
# [3.5, 0]; b0 -> 2 (1 < 4.5); b1 -> 2 (2 < 4.5); b2 -> 2 (3 < 4.5); b3 -> 2 (4 < 4.5). Had a test weighed 2.5, b2 would go
# to shard 1.
MODULE_KEY_ONLY = ({"test_a.py": 1, "test_b.py": 4}, {"test_a.py": 2}, {"test_a.py": 2.5},
                   [{"test_a.py::test_0"}, {"test_b.py::test_0", "test_b.py::test_1", "test_b.py::test_2",
                                            "test_b.py::test_3"}])
# No durations file: each test weighs 1.0 and no module has setup. In node id order a0 -> 1, b0 -> 2, b1 -> 1, b2 -> 2,
# b3 -> 1 (each a tie or the lighter shard).
NO_FILE = ({"test_a.py": 1, "test_b.py": 4}, {"test_a.py": 9}, None,
           [{"test_a.py::test_0", "test_b.py::test_1", "test_b.py::test_3"}, {"test_b.py::test_0", "test_b.py::test_2"}])


@pytest.mark.parametrize("sizes, quick, durations, expected", [FILE_MEAN, MODULE_KEY_ONLY, NO_FILE],
                         ids=["unrecorded-from-own-file-then-all", "nothing-recorded-but-setup", "no-durations-file"])
def test_2_a_test_weighs_its_recorded_or_estimated_seconds(inner: pytest.Pytester, sizes, quick, durations, expected):
    write(inner, timed_modules(sizes, quick))
    args = []
    if durations is not None:
        (inner.path / "durations.json").write_text(json.dumps(durations), encoding="utf-8")
        args.append("--shard-durations=durations.json")

    assert shard_contents(inner, len(expected), *args) == expected


@pytest.mark.parametrize("content", [None, "{not json", "[1, 2]", "12", '{"test_any.py::test_a": "3"}',
                                     '{"test_any.py::test_a": null}', '{"test_any.py::test_a": true}',
                                     '{"test_any.py": -1}', '{"test_any.py": Infinity}'],
                         ids=["missing", "not-json", "array", "number", "text-seconds", "null-seconds", "true-seconds",
                              "negative-module-setup", "infinite-module-setup"])
def test_2_a_bad_durations_file_is_a_usage_error(inner: pytest.Pytester, content):
    write(inner, {"test_any.py": slow_module("test_a")})
    if content is not None:
        (inner.path / "secs_9k.json").write_text(content, encoding="utf-8")

    result = run(inner, "--shard=1/1", "--shard-durations=secs_9k.json")

    assert result.ret == pytest.ExitCode.USAGE_ERROR, text_of(result)
    assert "unrecognized arguments" not in text_of(result), text_of(result)


# a::test_0 10 with s(a) 8, b::test_0 12, c::test_0 4. In order b, a, c: b -> 1 [12, 0]; a -> 2 (0 + 10 + 8 = 18 < 30)
# [12, 18]; c -> 1 (16 < 22). Without a's setup in shard 2's load, c would go to shard 2 (14 < 16).
STEER = ({"test_a.py": slow_module("test_0"), "test_b.py": slow_module("test_0"), "test_c.py": slow_module("test_0")},
         {"test_a.py::test_0": 10, "test_a.py": 8, "test_b.py::test_0": 12, "test_c.py::test_0": 4},
         [{"test_b.py::test_0", "test_c.py::test_0"}, {"test_a.py::test_0"}])
# o::test_0 12; big::test_0 and big::test_1 5 each, s(big) 10; p::test_0 3. o -> 1 [12, 0]; big0 -> 2 (15 < 27) [12, 15];
# big1 -> 2 (15 + 5 = 20 < 27: the setup is counted once per shard) [12, 20]; p -> 1 (15 < 23).
ONCE = ({"test_o.py": slow_module("test_0"), "test_big.py": slow_module("test_0", "test_1"),
         "test_p.py": slow_module("test_0")},
        {"test_o.py::test_0": 12, "test_big.py::test_0": 5, "test_big.py::test_1": 5, "test_big.py": 10,
         "test_p.py::test_0": 3},
        [{"test_o.py::test_0", "test_p.py::test_0"}, {"test_big.py::test_0", "test_big.py::test_1"}])
# Six tests of 10 in one file with s 1, and s::test_0 5. big0 -> 1 [11, 0, 0]; big1 -> 2; big2 -> 3 [11, 11, 11];
# big3 -> 1 (21 each, the lowest); big4 -> 2; big5 -> 3 [21, 21, 21]; s0 -> 1 (26 each, the lowest).
SPREAD = ({"tests/heavy/test_big.py": slow_module(*(f"test_{i}" for i in range(6))),
           "tests/test_s.py": slow_module("test_0")},
          {**{f"tests/heavy/test_big.py::test_{i}": 10 for i in range(6)}, "tests/heavy/test_big.py": 1,
           "tests/test_s.py::test_0": 5},
          [{"tests/heavy/test_big.py::test_0", "tests/heavy/test_big.py::test_3", "tests/test_s.py::test_0"},
           {"tests/heavy/test_big.py::test_1", "tests/heavy/test_big.py::test_4"},
           {"tests/heavy/test_big.py::test_2", "tests/heavy/test_big.py::test_5"}])
# All weigh 3, defined (so collected) as y::test_c, z::test_b, z::test_a. By node id: y::test_c -> 1; z::test_a -> 2;
# z::test_b -> 1 (6 = 6, the lower number).
NODE_ID_ORDER = ({"test_y.py": slow_module("test_c"), "test_z.py": slow_module("test_b", "test_a")},
                 {"test_y.py::test_c": 3, "test_z.py::test_b": 3, "test_z.py::test_a": 3},
                 [{"test_y.py::test_c", "test_z.py::test_b"}, {"test_z.py::test_a"}])


@pytest.mark.parametrize("files, durations, expected", [STEER, ONCE, SPREAD, NODE_ID_ORDER],
                         ids=["setup-steers-later-tests", "setup-once-per-shard", "a-heavy-file-spread-over-three",
                              "equal-weights-by-node-id"])
def test_3_each_test_goes_to_the_shard_it_loads_least(inner: pytest.Pytester, files, durations, expected):
    write(inner, files)
    (inner.path / "durations.json").write_text(json.dumps(durations), encoding="utf-8")

    assert shard_contents(inner, len(expected), "--shard-durations=durations.json") == expected


RECORD_CONFTEST = """\
import time

import pytest

@pytest.fixture(scope="session")
def pool():
    time.sleep(0.5)
    yield
    time.sleep(0.5)

@pytest.fixture(scope="package")
def bundle():
    time.sleep(0.4)
    yield

@pytest.fixture
def heavy():
    time.sleep(0.15)
    yield
    time.sleep(0.15)
"""

RECORDED = {
    "test_a.py": """\
import time

import pytest

pytestmark = pytest.mark.slow

@pytest.fixture(scope="module")
def table():
    time.sleep(0.4)
    yield

@pytest.fixture(scope="session")
def local_session():
    time.sleep(0.3)
    yield

def test_first(table, local_session, pool):
    time.sleep(0.1)

def test_second(table):
    time.sleep(0.2)

class TestGroup:
    @pytest.fixture(scope="class")
    def group(self):
        time.sleep(0.25)
        yield

    def test_in_class(self, group):
        time.sleep(0.05)
""",
    "test_b.py": "import time\n\nimport pytest\n\n@pytest.mark.slow\ndef test_phases(heavy):\n    time.sleep(0.15)\n\n"
                 "def test_unmarked():\n    pass\n\n@pytest.mark.slow\ndef test_fails():\n    assert False\n",
    "test_c.py": "import time\n\nimport pytest\n\npytestmark = pytest.mark.slow\n\n"
                 "def test_last(pool, bundle):\n    time.sleep(0.05)\n",
    "sub/test_d.py": "import time\n\nimport pytest\n\npytestmark = pytest.mark.slow\n\n"
                     "@pytest.fixture(scope='module', params=[1, 2])\ndef conn(request):\n    time.sleep(0.2)\n"
                     "    yield request.param\n\ndef test_uses(conn):\n    pass\n",
    "test_e.py": "def test_plain():\n    pass\n",
}


@pytest.mark.slow
@pytest.mark.parametrize("extra", [(), XDIST], ids=["one-process", "xdist"])
def test_4_record_durations_writes_each_slow_test_and_each_module_s_shared_setup(inner: pytest.Pytester, extra):
    write(inner, RECORDED)
    inner.makeconftest(RECORD_CONFTEST)
    target = inner.path / "made" / "for" / "it" / "secs.json"

    result = run(inner, "--record-durations=made/for/it/secs.json", *extra)

    assert result.ret == pytest.ExitCode.TESTS_FAILED, text_of(result)
    result.assert_outcomes(passed=9, failed=1)
    text = target.read_text(encoding="utf-8")
    recorded = json.loads(text)
    assert list(recorded) == [
        "sub/test_d.py", "sub/test_d.py::test_uses[1]", "sub/test_d.py::test_uses[2]",
        "test_a.py", "test_a.py::TestGroup::test_in_class", "test_a.py::test_first", "test_a.py::test_second",
        "test_b.py", "test_b.py::test_fails", "test_b.py::test_phases",
        "test_c.py", "test_c.py::test_last"], text
    assert re.search(r'^  "test_a\.py": ', text, re.MULTILINE) and text.endswith("}\n"), text
    # Each test: setup, call and teardown, less the setup of module, class and session fixtures (pool from conftest,
    # local_session from the module itself) and of the conftest's package fixture.
    assert 0.09 <= recorded["test_a.py::test_first"] < 0.35, recorded  # 0.1, not + 0.4 table + 0.3 + 0.5
    assert 0.19 <= recorded["test_a.py::test_second"] < 0.35, recorded
    assert 0.04 <= recorded["test_a.py::TestGroup::test_in_class"] < 0.25, recorded  # 0.05, not + 0.25 group
    assert 0.43 <= recorded["test_b.py::test_phases"] < 0.8, recorded  # function fixture: 0.15 + 0.15 + 0.15
    assert 0 <= recorded["test_b.py::test_fails"] < 0.3, recorded
    assert 0.04 <= recorded["test_c.py::test_last"] < 0.35, recorded  # 0.05, not + 0.5 pool + 0.4 bundle
    assert 0 <= recorded["sub/test_d.py::test_uses[1]"] < 0.15, recorded
    assert 0 <= recorded["sub/test_d.py::test_uses[2]"] < 0.15, recorded
    # Each module: its shared setup. a: table 0.4 + local_session 0.3 + group 0.25 = 0.95 (not pool, from conftest);
    # d: the module fixture set up twice, 0.2 + 0.2; b and c: none (c's pool and bundle are defined elsewhere).
    assert 0.9 <= recorded["test_a.py"] < 1.3, recorded
    assert 0.38 <= recorded["sub/test_d.py"] < 0.7, recorded
    assert recorded["test_b.py"] == 0.0 and recorded["test_c.py"] == 0.0, recorded


def test_4_record_durations_with_a_shard_records_that_shard_only(inner: pytest.Pytester):
    # Nothing recorded, so each test weighs 1: a0 -> 1, b0 -> 2, b1 -> 1.
    write(inner, timed_modules({"test_a.py": 1, "test_b.py": 2}, {"test_b.py": 1}))

    result = run(inner, "--shard=2/2", "--record-durations=secs.json")

    assert result.ret == pytest.ExitCode.OK, text_of(result)
    recorded = json.loads((inner.path / "secs.json").read_text(encoding="utf-8"))
    assert recorded.keys() == {"test_b.py", "test_b.py::test_0"}, recorded
    assert recorded["test_b.py"] == 0.0, recorded


THRESHOLD_FILES = {
    "conftest.py": "import time\n\nimport pytest\n\n@pytest.fixture(scope='package')\ndef bundle():\n"
                   "    time.sleep(0.4)\n    yield\n",
    "test_q.py": """\
import time

import pytest

@pytest.fixture(scope="module")
def mod():
    time.sleep(0.4)
    yield

@pytest.fixture(scope="session")
def here():
    time.sleep(0.4)
    yield

def test_pkg(bundle):
    pass

def test_here(here):
    pass

def test_mod(mod):
    pass
""",
}


def test_4_a_test_not_marked_slow_is_judged_less_session_setup_only(inner: pytest.Pytester):
    write(inner, THRESHOLD_FILES)
    inner.makeini("[pytest]\nslow_threshold = 0.25\n")

    result = run(inner)

    assert result.ret == pytest.ExitCode.TESTS_FAILED, text_of(result)
    result.assert_outcomes(passed=3)
    lines = section(result, "slowest tests not marked slow")
    over = sorted(name for line in lines if "over slow_threshold" in line for name in re.findall(r"test_q\.py::\w+", line))
    # A package fixture's 0.4 s and a module fixture's 0.4 s count; a session fixture's does not.
    assert over == ["test_q.py::test_mod", "test_q.py::test_pkg"], lines
    assert any("test_q.py::test_here" in line for line in lines), lines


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


# x: test_one 12.3 and test_two 3.1 recorded, test_three the file's mean 7.7; s(x) 1.2. y: test_one 4.0, test_new its
# file's mean 4.0. w: nothing recorded, so each test the mean of all, (12.3 + 3.1 + 4.0) / 3 = 6.467. Stale keys ignored.
# In order: x_one 12.3, x_three 7.7, w_one 6.467, w_two 6.467, y_new 4, y_one 4, x_two 3.1.
# x_one -> 1 (13.5 each) [13.5, 0]; x_three -> 2 (8.9 < 21.2) [13.5, 8.9]; w_one -> 2 (15.367 < 19.967);
# w_two -> 1 (19.967 < 21.833) [19.967, 15.367]; y_new -> 2 (19.367 < 23.967); y_one -> 2 (23.367 < 23.967)
# [19.967, 23.367]; x_two -> 1 (23.067 < 26.467) [23.067, 23.367].
# Shard 1: x 12.3 + 3.1 + 1.2 = 16.6 (2 of 3), w 6.467 (1 of 2); w_two unrecorded, in a file with none.
# Shard 2: x 7.7 + 1.2 = 8.9 (1 of 3), y 8.0, w 6.467 (1 of 2); x_three, y_new and w_one unrecorded, w_one in a file
# with none.
SUMMARY = ({"tests/a/test_x.py": slow_module("test_one", "test_two", "test_three"),
            "tests/b/test_y.py": slow_module("test_one", "test_new"),
            "tests/c/test_w.py": slow_module("test_one", "test_two")},
           {"tests/a/test_x.py::test_one": 12.3, "tests/a/test_x.py::test_two": 3.1, "tests/a/test_x.py": 1.2,
            "tests/b/test_y.py::test_one": 4.0, "tests/a/test_x.py::test_gone": 99, "tests/gone.py": 7},
           {"1/2": ["estimated 23.1s; every shard: 23.1s, 23.4s",
                    "tests/a/test_x.py: 16.6s, 2 of 3 tests",
                    "tests/c/test_w.py: 6.5s, 1 of 2 tests",
                    "1 tests with no recorded duration, 1 of them in files with none recorded"],
            "2/2": ["estimated 23.4s; every shard: 23.1s, 23.4s",
                    "tests/a/test_x.py: 8.9s, 1 of 3 tests",
                    "tests/b/test_y.py: 8.0s",
                    "tests/c/test_w.py: 6.5s, 1 of 2 tests",
                    "3 tests with no recorded duration, 1 of them in files with none recorded"]})
# One shard. r: 3.5 + s 0.5 = 4.0; q: test_0 2.0 and test_1 its file's mean 2.0 = 4.0. Equal, so by path.
EQUAL_FILES = ({"tests/b/test_q.py": slow_module("test_0", "test_1"), "tests/a/test_r.py": slow_module("test_0")},
               {"tests/b/test_q.py::test_0": 2.0, "tests/a/test_r.py::test_0": 3.5, "tests/a/test_r.py": 0.5},
               {"1/1": ["estimated 8.0s; every shard: 8.0s", "tests/a/test_r.py: 4.0s", "tests/b/test_q.py: 4.0s",
                        "1 tests with no recorded duration"]})
# One test of 0.3 over two shards: it goes to shard 1 (a tie), shard 2 stays empty; nothing unrecorded.
ONE_TEST = ({"tests/test_one.py": slow_module("test_0")}, {"tests/test_one.py::test_0": 0.3},
            {"1/2": ["estimated 0.3s; every shard: 0.3s, 0.0s", "tests/test_one.py: 0.3s"]})


@pytest.mark.parametrize("case, extra", [(SUMMARY, ()), pytest.param(SUMMARY, XDIST, marks=pytest.mark.slow),
                                         (EQUAL_FILES, ()), (ONE_TEST, ())],
                         ids=["two-shards", "two-shards-xdist", "equal-files-by-path", "an-empty-shard"])
def test_5_the_summary_names_the_shard_s_load_files_and_unrecorded_tests(inner: pytest.Pytester,
                                                                        monkeypatch: pytest.MonkeyPatch, case, extra):
    files, durations, expected = case
    write(inner, files)
    (inner.path / "tests" / "durations.json").write_text(json.dumps(durations), encoding="utf-8")
    monkeypatch.chdir(inner.path / "tests")  # module paths are relative to rootdir, not to where pytest starts

    for shard, lines in expected.items():
        result = run(inner, f"--shard={shard}", "--shard-durations=durations.json", *extra)

        assert result.ret == pytest.ExitCode.OK, text_of(result)
        assert section(result, f"shard {shard}") == lines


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


@pytest.mark.parametrize("args", [
    ("--shard", "2/3", "--shard-durations=mine.json", "-v"),
    ("--shard=2/3", "--workers", "0", "-v", "--shard-durations", "other/mine.json"),
], ids=["equals", "separate-value"])
def test_6_shard_passes_the_caller_s_durations_file_alone(tmp_path: pathlib.Path, args):
    result, calls = script(tmp_path, *args, FAKE_GIT_FAILS="1")

    assert result.returncode == 0, result.stdout + result.stderr
    arguments = pytest_arguments(calls)
    given = [arg for arg in args if arg.startswith("--shard-durations")]
    assert [arg for arg in arguments if arg.startswith("--shard-durations")] == given, arguments
    assert not any("slow_durations.json" in arg for arg in arguments), arguments
    assert "--shard=2/3" in arguments, arguments
    if "--shard-durations" in args:
        assert arguments[arguments.index("--shard-durations") + 1] == "other/mine.json", arguments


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
