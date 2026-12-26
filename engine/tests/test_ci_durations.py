"""`tools/ci_durations.py` fixes the slow tests' durations once per CI run (`pick`) and refreshes them from what the shards
measured (`merge`); `.github/workflows/sandbox.yml` wires it through GitHub's Actions cache. The tool is stdlib-only and
run with the runner's `python3`, so it is judged as a process without site packages; the workflow is read as text and
split into jobs by the two-space-indented keys under `jobs:`."""
import json
import pathlib
import re
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "ci_durations.py"
WORKFLOW = ROOT / ".github" / "workflows" / "sandbox.yml"

CACHE_KEY = "slow-durations-${{ github.run_id }}-${{ github.run_attempt }}"


# --- the tool, as a process ---------------------------------------------------------------------------------------

def run_tool(cwd: pathlib.Path, *args: str) -> tuple[int, str]:
    result = subprocess.run([sys.executable, "-I", "-S", str(TOOL), *args], cwd=cwd, capture_output=True, text=True,
                            check=False, timeout=30)
    output = result.stdout + result.stderr
    assert "Traceback" not in output, output
    return result.returncode, output


def warnings(output: str) -> list[str]:
    return [line for line in output.splitlines() if line.startswith("::warning::")]


def other_lines(output: str) -> list[str]:
    return [line for line in output.splitlines() if line.strip() and not line.startswith("::warning::")]


def has_number(text: str, number: int) -> bool:
    return re.search(rf"(?<![\d.]){number}(?![\d.])", text) is not None


def write(path: pathlib.Path, text: str) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def read_json(path: pathlib.Path):
    assert path.exists(), f"{path} was not written"
    return json.loads(path.read_text(encoding="utf-8"))


CACHED = {"tests/test_alpha.py": 12.5, "tests/test_alpha.py::test_one[x-1]": 0.75, "tests/test_beta.py::test_two": 3}
SEED = {"tests/test_gamma.py": 1.0, "tests/test_gamma.py::test_a": 2.25, "tests/test_gamma.py::test_b": 0,
        "tests/test_delta.py": 40.0, "tests/test_delta.py::test_c[a::b]": 7.125}

INVALID = [
    pytest.param("this is not json", id="not-json"),
    pytest.param("", id="empty-file"),
    pytest.param('[["tests/test_alpha.py", 1.0]]', id="a-list"),
    pytest.param('"tests/test_alpha.py"', id="a-string"),
    pytest.param("4.5", id="a-number"),
    pytest.param('{"tests/test_alpha.py": true}', id="bool-value"),
    pytest.param('{"tests/test_alpha.py": -0.5}', id="negative-value"),
    pytest.param('{"tests/test_alpha.py": NaN}', id="nan-value"),
    pytest.param('{"tests/test_alpha.py": Infinity}', id="infinite-value"),
    pytest.param('{"tests/test_alpha.py": "1.5"}', id="string-value"),
    pytest.param('{"tests/test_alpha.py": null}', id="null-value"),
    pytest.param('{"tests/test_alpha.py": {"call": 1.0}}', id="object-value"),
    pytest.param('{"tests/test_alpha.py": 1.0, "tests/test_beta.py": -1}', id="one-bad-value-among-good"),
]


@pytest.mark.parametrize("cached", [
    pytest.param(CACHED, id="floats-and-ints"),
    pytest.param({}, id="empty-object-is-valid"),
    pytest.param({"tests/test_zero.py": 0, "tests/test_zero.py::test_z": 0.0, "tests/test_big.py": 123456789},
                 id="zero-and-large"),
])
def test_1_pick_copies_a_valid_cached_file(tmp_path, cached):
    write(tmp_path / "c.json", json.dumps(cached))
    write(tmp_path / "s.json", json.dumps(SEED))
    code, output = run_tool(tmp_path, "pick", "c.json", "s.json", "out.json")
    assert code == 0, output
    assert read_json(tmp_path / "out.json") == cached
    lines = other_lines(output)
    assert len(lines) == 1, output
    assert "cache" in lines[0].lower() or "c.json" in lines[0], output
    assert has_number(lines[0], len(cached)), output


def test_1_pick_falls_to_a_valid_seed_when_nothing_is_cached(tmp_path):
    write(tmp_path / "s.json", json.dumps(SEED))
    code, output = run_tool(tmp_path, "pick", "c.json", "s.json", "out.json")
    assert code == 0, output
    assert read_json(tmp_path / "out.json") == SEED
    lines = other_lines(output)
    assert len(lines) == 1, output
    assert "seed" in lines[0].lower() or "s.json" in lines[0], output
    assert has_number(lines[0], 5), output
    # The seed is nobody's to maintain, so balancing by it is never silent.
    assert warnings(output), output


@pytest.mark.parametrize("cached_text", INVALID)
def test_1_pick_warns_and_falls_to_the_seed_when_the_cached_file_is_invalid(tmp_path, cached_text):
    write(tmp_path / "c.json", cached_text)
    write(tmp_path / "s.json", json.dumps(SEED))
    code, output = run_tool(tmp_path, "pick", "c.json", "s.json", "out.json")
    assert code == 0, output
    assert read_json(tmp_path / "out.json") == SEED
    assert warnings(output), output
    lines = other_lines(output)
    assert len(lines) == 1, output
    assert has_number(lines[0], 5), output


@pytest.mark.parametrize("cached_text, seed_text", [
    pytest.param(None, '{"tests/test_gamma.py": -2}', id="no-cache-invalid-seed"),
    pytest.param("{not json", "[1, 2]", id="invalid-cache-invalid-seed"),
    pytest.param('{"tests/test_alpha.py": false}', '{"tests/test_gamma.py": NaN}', id="bool-cache-nan-seed"),
    pytest.param(None, None, id="no-cache-no-seed"),
])
def test_1_pick_writes_an_empty_object_and_warns_when_neither_is_valid(tmp_path, cached_text, seed_text):
    if cached_text is not None:
        write(tmp_path / "c.json", cached_text)
    if seed_text is not None:
        write(tmp_path / "s.json", seed_text)
    code, output = run_tool(tmp_path, "pick", "c.json", "s.json", "out.json")
    assert code == 0, output
    assert read_json(tmp_path / "out.json") == {}
    assert warnings(output), output
    lines = other_lines(output)
    assert len(lines) == 1, output
    assert has_number(lines[0], 0), output


# --- merge ----------------------------------------------------------------------------------------------------------

def make_root(tmp_path: pathlib.Path) -> pathlib.Path:
    root = tmp_path / "engine"
    write(root / "tests" / "test_keep.py", "")
    write(root / "tests" / "sub" / "test_deep.py", "")
    return root


BASE = {
    "tests/test_keep.py": 2.5,
    "tests/test_keep.py::test_a[1]": 1.25,
    "tests/test_keep.py::test_b[a::b]": 0.75,
    "tests/sub/test_deep.py::test_d": 3.5,
    "tests/test_gone.py": 4.0,
    "tests/test_gone.py::test_g": 6.0,
    "tests/sub/test_gone2.py::test_x": 1.0,
}
MEASURED = [
    {"tests/test_keep.py::test_a[1]": 0.5, "tests/test_new.py::test_n": 9.5, "tests/test_keep.py::test_c": 1.0},
    {"tests/test_keep.py::test_c": 2.0, "tests/test_new.py": 0.125, "tests/test_gone.py::test_g": 0.25},
    {"tests/test_keep.py::test_c": 1.5, "tests/test_new.py::test_n": 3.0},
]
MERGED = {
    "tests/sub/test_deep.py::test_d": 3.5,
    "tests/test_gone.py::test_g": 0.25,
    "tests/test_keep.py": 2.5,
    "tests/test_keep.py::test_a[1]": 0.5,
    "tests/test_keep.py::test_b[a::b]": 0.75,
    "tests/test_keep.py::test_c": 2.0,
    "tests/test_new.py": 0.125,
    "tests/test_new.py::test_n": 9.5,
}
MERGED_TEXT = """{
  "tests/sub/test_deep.py::test_d": 3.5,
  "tests/test_gone.py::test_g": 0.25,
  "tests/test_keep.py": 2.5,
  "tests/test_keep.py::test_a[1]": 0.5,
  "tests/test_keep.py::test_b[a::b]": 0.75,
  "tests/test_keep.py::test_c": 2.0,
  "tests/test_new.py": 0.125,
  "tests/test_new.py::test_n": 9.5
}
"""


def test_2_merge_keeps_existing_base_entries_and_lets_the_largest_measured_value_win(tmp_path):
    root = make_root(tmp_path)
    write(tmp_path / "base.json", json.dumps(BASE))
    measured = [str(write(tmp_path / f"m{i}" / "slow-durations.json", json.dumps(m))) for i, m in enumerate(MEASURED)]
    code, output = run_tool(tmp_path, "merge", "base.json", str(root), "out/merged.json", *measured)
    assert code == 0, output
    assert read_json(tmp_path / "out" / "merged.json") == MERGED
    assert (tmp_path / "out" / "merged.json").read_bytes() == MERGED_TEXT.encode("utf-8")


def test_2_merge_with_the_measured_files_in_another_order_gives_the_same_result(tmp_path):
    root = make_root(tmp_path)
    write(tmp_path / "base.json", json.dumps(BASE))
    measured = [str(write(tmp_path / f"m{i}.json", json.dumps(m))) for i, m in enumerate(MEASURED)]
    code, output = run_tool(tmp_path, "merge", "base.json", str(root), "merged.json", *reversed(measured))
    assert code == 0, output
    assert read_json(tmp_path / "merged.json") == MERGED


def test_2_merge_prints_how_many_entries_it_measured_and_how_many_it_kept(tmp_path):
    root = make_root(tmp_path)
    write(tmp_path / "base.json", json.dumps({
        "tests/test_keep.py": 1.0, "tests/sub/test_deep.py::test_d": 1.0,
        "tests/test_old1.py": 1.0, "tests/test_old2.py::t": 1.0, "tests/sub/test_old3.py": 1.0}))
    write(tmp_path / "m1.json", json.dumps({"tests/test_new.py": 1.0, "tests/test_new.py::t1": 1.0}))
    write(tmp_path / "m2.json", json.dumps({"tests/test_new.py::t2": 1.0, "tests/test_new.py::t3": 1.0}))
    code, output = run_tool(tmp_path, "merge", "base.json", str(root), "merged.json", "m1.json", "m2.json")
    assert code == 0, output
    assert len(read_json(tmp_path / "merged.json")) == 6
    text = "\n".join(other_lines(output))
    assert has_number(text, 4), output
    assert has_number(text, 2), output


@pytest.mark.parametrize("base_text", [None, *INVALID[:3], pytest.param(
    '{"tests/test_keep.py": 1.0, "tests/sub/test_deep.py::test_d": -3}', id="one-bad-value-among-kept")])
def test_2_merge_counts_a_missing_or_invalid_base_as_empty_and_warns(tmp_path, base_text):
    root = make_root(tmp_path)
    if base_text is not None:
        write(tmp_path / "base.json", base_text)
    write(tmp_path / "m1.json", json.dumps({"tests/test_keep.py::test_q": 0.5}))
    code, output = run_tool(tmp_path, "merge", "base.json", str(root), "merged.json", "m1.json")
    assert code == 0, output
    assert read_json(tmp_path / "merged.json") == {"tests/test_keep.py::test_q": 0.5}
    assert warnings(output), output


@pytest.mark.parametrize("bad_text", INVALID)
def test_2_merge_skips_an_invalid_measured_file_and_warns(tmp_path, bad_text):
    root = make_root(tmp_path)
    write(tmp_path / "base.json", json.dumps({"tests/test_keep.py": 2.0, "tests/test_alpha.py": 9.0}))
    write(tmp_path / "bad.json", bad_text)
    write(tmp_path / "good.json", json.dumps({"tests/test_keep.py::test_z": 1.5}))
    code, output = run_tool(tmp_path, "merge", "base.json", str(root), "merged.json", "bad.json", "good.json")
    assert code == 0, output
    assert read_json(tmp_path / "merged.json") == {"tests/test_keep.py": 2.0, "tests/test_keep.py::test_z": 1.5}
    assert warnings(output), output


def test_2_merge_with_no_measured_file_writes_the_kept_base(tmp_path):
    root = make_root(tmp_path)
    write(tmp_path / "base.json", json.dumps(BASE))
    code, output = run_tool(tmp_path, "merge", "base.json", str(root), "merged.json")
    assert code == 0, output
    assert read_json(tmp_path / "merged.json") == {
        "tests/sub/test_deep.py::test_d": 3.5, "tests/test_keep.py": 2.5,
        "tests/test_keep.py::test_a[1]": 1.25, "tests/test_keep.py::test_b[a::b]": 0.75}
    assert (tmp_path / "merged.json").read_text(encoding="utf-8").endswith("}\n")


# --- the workflow, as text ------------------------------------------------------------------------------------------

def workflow_text() -> str:
    """The workflow without its full-line comments."""
    text = WORKFLOW.read_text(encoding="utf-8").replace("\r\n", "\n")
    return "\n".join(line for line in text.split("\n") if not line.lstrip().startswith("#"))


def top_level(text: str) -> str:
    return text.split("\njobs:\n", 1)[0]


def workflow_jobs() -> dict[str, str]:
    lines = workflow_text().split("\n")
    start = lines.index("jobs:")
    jobs: dict[str, list[str]] = {}
    current = None
    for line in lines[start + 1:]:
        match = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if match:
            current = match.group(1)
            jobs[current] = []
        elif line and not line.startswith(" "):
            break
        elif current is not None:
            jobs[current].append(line)
    return {name: "\n".join(body) for name, body in jobs.items()}


def job_header(job: str) -> str:
    return re.split(r"^    steps:\s*$", job, maxsplit=1, flags=re.M)[0]


def job_steps(job: str) -> list[str]:
    parts = re.split(r"^    steps:\s*$", job, maxsplit=1, flags=re.M)
    if len(parts) < 2:
        return []
    steps: list[list[str]] = []
    for line in parts[1].split("\n"):
        if re.match(r"^      - ", line):
            steps.append([line])
        elif steps:
            steps[-1].append(line)
    return ["\n".join(step) for step in steps]


def flat(text: str) -> str:
    """One line, with shell line continuations joined and double quotes as single."""
    return " ".join(text.replace("\\\n", " ").replace('"', "'").split())


def bare(text: str) -> str:
    return re.sub(r"\s+", "", text).replace('"', "").replace("'", "")


def scalar(step: str, key: str) -> str | None:
    """The value of the first `key:` in the text, folded to one line when it is a block scalar."""
    match = re.search(rf"^([ \t]*(?:- )?){re.escape(key)}:[ \t]*(.*?)[ \t]*$", step, flags=re.M)
    if match is None:
        return None
    value = match.group(2)
    if value in ("|", ">", "|-", ">-", "|+", ">+"):
        indent = len(match.group(1))
        block = []
        for line in step[match.end():].split("\n")[1:]:
            if line.strip() and len(line) - len(line.lstrip()) <= indent:
                break
            block.append(line.strip())
        value = " ".join(part for part in block if part)
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return value


def given(step: str, key: str) -> str | None:
    """The value of `key` among the step's `with:` inputs."""
    parts = re.split(r"^[ \t]+with:[ \t]*$", step, maxsplit=1, flags=re.M)
    return scalar(parts[1], key) if len(parts) == 2 else None


def uses(step: str) -> str:
    return scalar(step, "uses") or ""


def find_steps(steps: list[str], prefix: str) -> list[int]:
    return [i for i, step in enumerate(steps) if uses(step).startswith(prefix)]


def artifact_download(steps: list[str], name: str) -> int:
    found = [i for i in find_steps(steps, "actions/download-artifact@v4") if given(steps[i], "name") == name]
    assert len(found) == 1, f"one download of the artifact {name} expected, found {len(found)}"
    path = given(steps[found[0]], "path")
    assert path is not None and path.rstrip("/") == "run-durations", steps[found[0]]
    return found[0]


def mentions_durations_cache(step: str) -> bool:
    return uses(step).startswith("actions/cache") and ("durations" in step)


def test_3_plan_restores_the_cache_picks_the_durations_and_uploads_them():
    jobs = workflow_jobs()
    steps = job_steps(jobs["plan"])
    plan_step = [i for i, step in enumerate(steps) if scalar(step, "id") == "plan"]
    assert len(plan_step) == 1

    restores = find_steps(steps, "actions/cache/restore@v4")
    assert len(restores) == 1, "plan restores the cache once"
    restore = steps[restores[0]]
    assert given(restore, "path") == ".durations-cache", restore
    assert bare(given(restore, "key") or "") == bare(CACHE_KEY), restore
    assert re.search(r"restore-keys:\s*(?:[|>][-+]?\s*\n\s*)?['\"]?slow-durations-['\"]?\s*$", restore, flags=re.M), \
        restore

    picks = [i for i, step in enumerate(steps) if "tools/ci_durations.py pick" in flat(step)]
    assert len(picks) == 1
    assert ("python3 tools/ci_durations.py pick .durations-cache/durations.json engine/tests/slow_durations.json "
            "run-durations/durations.json") in flat(steps[picks[0]]), steps[picks[0]]

    uploads = [i for i in find_steps(steps, "actions/upload-artifact@v4") if given(steps[i], "name") == "run-durations"]
    assert len(uploads) == 1
    assert (given(steps[uploads[0]], "path") or "").rstrip("/") == "run-durations", steps[uploads[0]]
    assert given(steps[uploads[0]], "overwrite") == "true", steps[uploads[0]]

    assert plan_step[0] < restores[0] < picks[0] < uploads[0]
    for index in (restores[0], picks[0], uploads[0]):
        condition = flat(scalar(steps[index], "if") or "")
        assert re.search(r"docs-only\s*!=\s*'true'|docs-only\s*==\s*'false'", condition), steps[index]


def test_3_no_other_job_restores_the_cache_or_reads_the_committed_durations():
    jobs = workflow_jobs()
    for name, job in jobs.items():
        for step in job_steps(job):
            if name != "plan":
                assert not (uses(step).startswith("actions/cache/restore") and "durations" in step), (name, step)
                assert not (uses(step).startswith("actions/cache@") and "durations" in step), (name, step)
            if "slow_durations.json" in step:
                assert name == "plan" and "tools/ci_durations.py pick" in flat(step), (name, step)
        assert "slow_durations.json" not in job_header(job), name


def test_4_shards_keep_their_name_and_matrix():
    header = job_header(workflow_jobs()["slow-tests"])
    assert re.search(r"^    name:\s*['\"]?slow tests, shard \$\{\{ matrix\.shard \}\} of \$\{\{ strategy\.job-total \}\}"
                     r"['\"]?\s*$", header, flags=re.M), header
    assert re.search(r"^\s+shard:\s*\[\s*1\s*,\s*2\s*,\s*3\s*,\s*4\s*,\s*5\s*,\s*6\s*,\s*7\s*,\s*8\s*\]\s*$", header, flags=re.M), header


def test_4_each_shard_downloads_the_run_durations_balances_by_them_and_uploads_only_after_passing():
    steps = job_steps(workflow_jobs()["slow-tests"])
    download = artifact_download(steps, "run-durations")

    tests = [i for i, step in enumerate(steps) if scalar(step, "id") == "tests"]
    assert len(tests) == 1
    assert re.search(r"sh sandbox/engine-tests\.sh\s+--shard\s+['\"]?\$\{\{\s*matrix\.shard\s*\}\}/"
                     r"\$\{\{\s*strategy\.job-total\s*\}\}['\"]?\s+--shard-durations=run-durations/durations\.json\s+"
                     r"--record-durations=slow-durations\.json", steps[tests[0]]), steps[tests[0]]
    assert download < tests[0]

    uploads = [i for i in find_steps(steps, "actions/upload-artifact@v4")
               if bare(given(steps[i], "name") or "") == bare("slow-durations-${{ matrix.shard }}")]
    assert len(uploads) == 1
    assert uploads[0] > tests[0]
    condition = scalar(steps[uploads[0]], "if")
    if condition is not None:
        condition = flat(condition)
        assert "always()" not in condition and "||" not in condition, condition
        assert (re.search(r"steps\.tests\.(outcome|conclusion)\s*==\s*'success'", condition)
                or bare(condition) in ("success()", "${{success()}}")), condition


def test_4_a_failed_shard_uploads_what_it_measured_under_a_name_the_refresh_never_merges():
    steps = job_steps(workflow_jobs()["slow-tests"])
    tests = [i for i, step in enumerate(steps) if scalar(step, "id") == "tests"]
    failed = [i for i in find_steps(steps, "actions/upload-artifact@v4")
              if bare(given(steps[i], "name") or "") == bare("failed-shard-durations-${{ matrix.shard }}")]
    assert len(failed) == 1, "a failed shard keeps its measurements for diagnosis"
    assert failed[0] > tests[0]
    condition = flat(scalar(steps[failed[0]], "if") or "")
    assert re.search(r"steps\.tests\.(outcome|conclusion)\s*==\s*'failure'", condition), condition
    assert given(steps[failed[0]], "path") == "slow-durations.json", steps[failed[0]]
    # The refresh downloads slow-durations-*, which this name must never match.
    assert not "failed-shard-durations-1".startswith("slow-durations-")


def test_5_master_runs_merge_the_measured_durations_and_save_them_to_the_cache():
    jobs = workflow_jobs()
    assert "durations" in jobs, "a job with the id durations"
    header = job_header(jobs["durations"])
    needs = re.search(r"^    needs:\s*\[(.*?)\]\s*$", header, flags=re.M)
    assert needs is not None, header
    assert {part.strip() for part in needs.group(1).split(",")} == {"plan", "slow-tests", "build-and-check"}

    condition = flat(scalar(header, "if") or "")
    assert "||" not in condition, condition
    for clause in ("!cancelled()", "github.event_name != 'pull_request'", "github.ref == 'refs/heads/master'",
                   "needs.plan.result == 'success'", "needs.slow-tests.result != 'skipped'"):
        assert clause in condition, (clause, condition)

    steps = job_steps(jobs["durations"])
    checkout = find_steps(steps, "actions/checkout@")
    assert checkout
    base = artifact_download(steps, "run-durations")
    measured = [i for i in find_steps(steps, "actions/download-artifact@v4")
                if given(steps[i], "pattern") == "slow-durations-*"]
    assert len(measured) == 1, "one download of every slow-durations-* artifact"
    merges = [i for i, step in enumerate(steps) if "tools/ci_durations.py merge" in flat(step)]
    assert len(merges) == 1
    assert ("python3 tools/ci_durations.py merge run-durations/durations.json engine .durations-cache/durations.json"
            in flat(steps[merges[0]])), steps[merges[0]]
    saves = find_steps(steps, "actions/cache/save@v4")
    assert len(saves) == 1
    assert given(steps[saves[0]], "path") == ".durations-cache", steps[saves[0]]
    assert bare(given(steps[saves[0]], "key") or "") == bare(CACHE_KEY), steps[saves[0]]
    assert checkout[0] < min(base, measured[0]) and max(base, measured[0]) < merges[0] < saves[0]


def test_5_no_other_job_saves_the_durations_cache():
    jobs = workflow_jobs()
    assert "durations" in jobs
    for name, job in jobs.items():
        if name == "durations":
            continue
        for step in job_steps(job):
            assert not (uses(step).startswith("actions/cache/save") and "durations" in step), (name, step)
            assert not (uses(step).startswith("actions/cache@") and "durations" in step), (name, step)


def test_5_nothing_pushes_to_git_and_the_workflow_reads_contents_only():
    text = workflow_text()
    assert not re.search(r"\bgit\s+push\b", text)
    assert not re.search(r"contents:\s*write", text)
    lines = top_level(text).split("\n")
    start = lines.index("permissions:")
    block = []
    for line in lines[start + 1:]:
        if line and not line.startswith(" "):
            break
        if line.strip():
            block.append(line.strip())
    assert block == ["contents: read"]


def test_6_build_and_check_still_needs_the_same_jobs_and_decides_with_the_aggregator():
    job = workflow_jobs()["build-and-check"]
    header = job_header(job)
    needs = re.search(r"^    needs:\s*\[(.*?)\]\s*$", header, flags=re.M)
    assert needs is not None, header
    assert sorted(part.strip() for part in needs.group(1).split(",")) == \
        ["checks", "plan", "slow-tests", "toolbox-image"]
    assert bare(scalar(header, "if") or "") in ("always()", "${{always()}}"), header
    results = [step for step in job_steps(job) if "python3 tools/ci_aggregate.py" in flat(scalar(step, "run") or "")]
    assert len(results) == 1, job


# --- the jobs' time limits ------------------------------------------------------------------------------------------

def job_limits(name: str) -> list[str]:
    """The job's own `timeout-minutes` values (a step's limit is indented further, and is not the job's)."""
    return re.findall(r"^    timeout-minutes:[ \t]*(\S+)[ \t]*(?:#.*)?$", job_header(workflow_jobs()[name]), flags=re.M)


def test_1_a_shard_job_may_run_for_180_minutes():
    assert job_limits("slow-tests") == ["180"]


@pytest.mark.parametrize("job, minutes", [
    ("plan", "10"), ("toolbox-image", "60"), ("checks", "120"), ("durations", "10"), ("build-and-check", "10")])
def test_2_every_other_job_keeps_its_limit(job, minutes):
    assert job_limits(job) == [minutes]
