"""PROTOTYPE (issue #84): which spikes a `spikes.yml` run starts, as its job matrix.

All of them, unless some are named: by the dispatch input `only` (space-separated), or after a `+` each in the branch's
name (`spike-run/anything+run-time+z3`).
"""
from __future__ import annotations

import json
import os

PYTHON = "python prototype/spikes/"
JOBS = [
    {"name": "equivalence", "run": PYTHON + "check_equivalence.py"},
    {"name": "run-time", "run": PYTHON + "spike_run_time.py"},
    {"name": "tracing", "run": PYTHON + "spike_tracing.py"},
    *({"name": f"mutation-{i + 1}", "run": PYTHON + "spike_mutation.py", "shard": f"{i}/4"} for i in range(4)),
    {"name": "validator", "run": PYTHON + "spike_validator.py"},
    {"name": "z3", "run": "pip install -q z3-solver==4.15.4.0 && " + PYTHON + "spike_z3.py"},
    {"name": "host", "run": PYTHON + "spike_host.py"},
]


def chosen(only: str, branch: str) -> list[dict]:
    wanted = only.split() or branch.split("+")[1:]
    unknown = set(wanted) - {j["name"] for j in JOBS}
    if unknown:
        raise SystemExit(f"no spike is named {sorted(unknown)}; there are {[j['name'] for j in JOBS]}")
    return [j for j in JOBS if not wanted or j["name"] in wanted]


if __name__ == "__main__":
    print("matrix=" + json.dumps({"include": chosen(os.environ.get("ONLY", ""), os.environ.get("BRANCH", ""))}))
