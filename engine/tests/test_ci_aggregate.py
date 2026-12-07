"""`tools/ci_aggregate.py` decides the required check from GitHub's `toJSON(needs)`. It is stdlib-only and run with the
runner's `python3`, so it is judged as a process without site packages."""
import json
import os
import pathlib
import subprocess
import sys

import pytest

TOOL = pathlib.Path(__file__).resolve().parents[2] / "tools" / "ci_aggregate.py"
JOBS = ("toolbox-image", "checks", "slow-tests")


def aggregate(needs: str | None, *args: str) -> tuple[int, str]:
    env = {key: value for key, value in os.environ.items() if key != "NEEDS"}
    if needs is not None:
        env["NEEDS"] = needs
    result = subprocess.run([sys.executable, "-I", "-S", str(TOOL), *args], env=env, capture_output=True, text=True,
                            check=False, timeout=30)
    output = result.stdout + result.stderr
    assert "Traceback" not in output, output
    return result.returncode, output


def needs(plan: str | None = "success", docs_only: str | None = "false", **results: str | None) -> str:
    """Every job succeeded unless said otherwise; a job given as None is left out."""
    jobs: dict = {"plan": {"result": plan, "outputs": {} if docs_only is None else {"docs-only": docs_only}}}
    for job in JOBS:
        result = results.get(job.replace("-", "_"), "success")
        if result is not None:
            jobs[job] = {"result": result, "outputs": {}}
    if plan is None:
        del jobs["plan"]
    return json.dumps(jobs, indent=2)


ALL_SKIPPED = {"toolbox_image": "skipped", "checks": "skipped", "slow_tests": "skipped"}


@pytest.mark.parametrize("text", [
    needs(),
    needs(docs_only="true", **ALL_SKIPPED),
    needs(docs_only="true", toolbox_image="success", checks="skipped", slow_tests="success"),
    needs(docs_only=None),
], ids=["all-succeeded", "docs-only-all-skipped", "docs-only-mixed", "no-docs-only-output"])
def test_7_passes(text):
    status, output = aggregate(text)

    assert status == 0, output


@pytest.mark.parametrize("text, offenders", [
    (needs(checks="failure"), {"checks": "failure"}),
    (needs(slow_tests="cancelled"), {"slow-tests": "cancelled"}),
    (needs(toolbox_image="failure", checks="skipped", slow_tests="skipped"),
     {"toolbox-image": "failure", "checks": "skipped", "slow-tests": "skipped"}),
    (needs(**ALL_SKIPPED), {"toolbox-image": "skipped", "checks": "skipped", "slow-tests": "skipped"}),
    (needs(docs_only=None, checks="skipped"), {"checks": "skipped"}),
    (needs(docs_only="true", checks="failure", slow_tests="cancelled"), {"checks": "failure", "slow-tests": "cancelled"}),
    (needs(plan="failure", docs_only="true", **ALL_SKIPPED), {"plan": "failure"}),
    (needs(plan="skipped"), {"plan": "skipped"}),
    (needs(plan="cancelled", docs_only=None, **ALL_SKIPPED), {"plan": "cancelled"}),
    (needs(slow_tests=None), {"slow-tests": ""}),
    (needs(docs_only="true", checks=None), {"checks": ""}),
    (needs(plan=None), {"plan": ""}),
], ids=["checks-failed", "shards-cancelled", "image-failed", "skipped-not-docs", "no-docs-only-output",
        "docs-only-but-failed", "docs-only-but-plan-failed", "plan-skipped", "plan-cancelled", "shards-missing",
        "docs-only-job-missing", "plan-missing"])
def test_7_fails_and_names_each_offending_job(text, offenders):
    status, output = aggregate(text)

    assert status == 1, output
    for job, result in offenders.items():
        assert any(job in line and result in line for line in output.splitlines()), (job, result, output)


@pytest.mark.parametrize("text", [None, "", "{not json", "[]", "null", '{"plan": "success"}'],
                         ids=["unset", "empty", "not-json", "array", "null", "job-not-an-object"])
def test_7_unreadable_needs_fails(text):
    status, output = aggregate(text)

    assert status == 1, output
    assert output.strip()


def jobs_file(path: pathlib.Path, *jobs: tuple[str, str | None]) -> str:
    path.write_text("".join(json.dumps({"name": name, "conclusion": conclusion}) + "\n" for name, conclusion in jobs),
                    encoding="utf-8")
    return str(path)


RUN_JOBS = (("plan", "success"), ("toolbox-image", "success"), ("checks", "success"),
            ("slow tests, shard 1 of 4", "success"), ("slow tests, shard 2 of 4", "failure"),
            ("slow tests, shard 3 of 4", "timed_out"), ("slow tests, shard 4 of 4", "skipped"))


def test_7_a_failure_names_the_jobs_of_the_run_that_did_not_succeed(tmp_path: pathlib.Path):
    failing = needs(slow_tests="failure")

    status, output = aggregate(failing, jobs_file(tmp_path / "jobs.jsonl", *RUN_JOBS, ("build-and-check", None)))
    without_itself = aggregate(failing, jobs_file(tmp_path / "jobs.jsonl", *RUN_JOBS))

    assert status == 1, output
    assert "slow tests, shard 2 of 4" in output and "slow tests, shard 3 of 4" in output, output
    assert "slow tests, shard 1 of 4" not in output and "slow tests, shard 4 of 4" not in output, output
    assert (status, output) == without_itself  # build-and-check's own entry is never named


def test_7_the_jobs_file_does_not_decide(tmp_path: pathlib.Path):
    status, output = aggregate(needs(), jobs_file(tmp_path / "jobs.jsonl", *RUN_JOBS))

    assert status == 0, output


@pytest.mark.parametrize("content", [None, "gh: Not Found (HTTP 404)\n", "[1]\n", "folder"],
                         ids=["missing", "not-json", "not-objects", "a-folder"])
@pytest.mark.parametrize("text, expected", [(needs(), 0), (needs(checks="failure"), 1)], ids=["passing", "failing"])
def test_7_a_missing_or_unreadable_jobs_file_is_said_and_changes_no_status(tmp_path: pathlib.Path, content, text, expected):
    path = tmp_path / "run-jobs.jsonl"
    if content == "folder":
        path.mkdir()
    elif content is not None:
        path.write_text(content, encoding="utf-8")

    status, output = aggregate(text, str(path))
    _, without = aggregate(text)

    assert status == expected, output
    assert output != without, output


def with_job(text: str, name: str, result: str) -> str:
    return json.dumps({**json.loads(text), name: {"result": result, "outputs": {}}})


@pytest.mark.parametrize("text, result, expected", [
    (needs(), "success", 0),
    (needs(docs_only="true", **ALL_SKIPPED), "skipped", 0),
    (needs(), "failure", 1),
    (needs(), "skipped", 1),
    (needs(), "cancelled", 1),
    (needs(docs_only="true", **ALL_SKIPPED), "failure", 1),
], ids=["succeeded", "skipped-docs-only", "failed", "skipped-not-docs", "cancelled", "failed-docs-only"])
def test_10_an_extra_job_in_needs_is_judged_too(text, result, expected):
    status, output = aggregate(with_job(text, "wheel-smoke", result))

    assert status == expected, output
    if expected:
        assert any("wheel-smoke" in line and result in line for line in output.splitlines()), output
