"""The result of CI's required check, from the results of the jobs it needs.

python3 tools/ci_aggregate.py [JOBS_FILE], with NEEDS set to GitHub's toJSON(needs). JOBS_FILE lists the run's jobs,
one {"name": ..., "conclusion": ...} per line, so that a failure names the shard that failed."""
import json
import os
import pathlib
import sys

REQUIRED_JOBS = ("toolbox-image", "checks", "slow-tests")


def offences(needs: dict) -> list[str]:
    docs_only = ((needs.get("plan") or {}).get("outputs") or {}).get("docs-only") == "true"
    found = []
    for name in dict.fromkeys(("plan", *REQUIRED_JOBS, *needs)):  # and any other job needed
        result = (needs.get(name) or {}).get("result", "missing")
        allowed = ("success", "skipped") if docs_only and name != "plan" else ("success",)
        if result not in allowed:
            found.append(f"{name}: {result}")
    return found


def main(argv: list[str]) -> int:
    try:
        found = offences(json.loads(os.environ["NEEDS"]))
    except (KeyError, ValueError, AttributeError) as error:
        found = [f"NEEDS is unreadable ({type(error).__name__}: {error}), so no job's result is known"]
    jobs = []
    if argv:
        try:
            lines = pathlib.Path(argv[0]).read_text(encoding="utf-8").splitlines()
            jobs = [(job["name"], job["conclusion"]) for job in map(json.loads, filter(str.strip, lines))]
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"The list of the run's jobs is missing or unreadable: {error}")
    if not found:
        print("Every job needed succeeded, or was skipped because every change is docs.")
        return 0
    for line in found:
        print(line)
    for name, conclusion in jobs:
        if name != "build-and-check" and conclusion not in ("success", "skipped"):
            print(f"job {name}: {conclusion}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
