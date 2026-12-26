"""PROTOTYPE (issue #84): the spikes' own test. Each hand-written module must give what SQL Server gives on every visible
and hold-out seed, and its instrumented copy and traced run what the untraced ones give (the equivalence guard), with
both sides taking the same number of checkpoints. A timing or a mutant kill means nothing otherwise.

    python prototype/spikes/check_equivalence.py [invoice] [cursor]
"""
from __future__ import annotations

import sys

import common
import sides


CHECKED: dict = {}


def check(name: str) -> int:
    made = sides.open_sides(name)
    case, source, target = made.case, made.source, made.target
    failures, seeds_run = 0, 0
    try:
        visible, holdout = common.seeds(case)
        for index, (seed, role) in enumerate([(s, "visible") for s in visible] + [(s, "holdout") for s in holdout]):
            test_input = common.inputs(case, source, seed, index, role)
            expected = source.observe(test_input)
            actual, _ = target.observe(test_input)
            found = common.differences(case, expected, actual)
            traced_source = source.observe(test_input, mode="iter")
            source_points = len(source.checkpoints)
            traced_target, answer = target.observe(test_input, trace="iter")
            guard = [("instrumented", common.differences(case, expected, _as_target(traced_source, actual))),
                     ("traced", common.differences(case, expected, traced_target))]
            error = expected.error.number if expected.error else None
            print(f"{name} {role} {index}: error {error}, checkpoints {source_points}/{answer['checkpoints']}, "
                  f"differences {len(found)}, guard " + ", ".join(f"{k} {len(v)}" for k, v in guard), flush=True)
            for difference in [*found, *guard[0][1], *guard[1][1]][:4]:
                print("   ", str(difference.to_json())[:600])
            if actual.error:
                print("    target error:", actual.error.text[:1500])
            failures += bool(found or guard[0][1] or guard[1][1] or source_points != answer["checkpoints"])
            seeds_run += 1
    finally:
        made.close()
    CHECKED[name] = {"seeds": seeds_run, "failures": failures}
    common.write("equivalence", {"cases": CHECKED})
    return failures


def _as_target(source_observation, like):
    """The instrumented copy's observation in the target's column types, so one comparison serves."""
    import dataclasses

    def typed(found, other):
        return dataclasses.replace(found, columns=other.columns) if len(found.columns) == len(other.columns) else found

    return dataclasses.replace(
        source_observation,
        result_sets=tuple(typed(a, b) for a, b in zip(source_observation.result_sets, like.result_sets)),
        after_state={k: typed(v, like.after_state[k]) for k, v in source_observation.after_state.items()
                     if k in like.after_state})


if __name__ == "__main__":
    sys.exit(min(1, sum(check(n) for n in (sys.argv[1:] or ["cursor", "invoice"]))))
