"""PROTOTYPE (issue #84), S2: tracing overhead on the cursor procedure, at two loop sizes.

Each repeat verifies one input untraced and traced, in an order that alternates, so drift on the runner falls on both.
`criteria.md` says what the ratios are.
"""
from __future__ import annotations

import common
import sides

REPEATS = 5
ITERATIONS = (5, 20)


def main() -> None:
    timings = common.Timings()
    made = sides.open_sides("cursor", timings)
    case, source, target = made.case, made.source, made.target
    result: dict = {"case": case.identity, "runs": []}

    def run(test_input, mode):
        before = {k: len(v) for k, v in timings.items()}
        if mode == "untraced":
            expected = source.observe(test_input)
            actual, answer = target.observe(test_input)
            points = {"source": 0, "target": 0, "bytes": 0}
        else:
            placement, cached = ("stmt", False) if mode == "traced_stmt" else ("iter", mode == "traced_cached")
            expected = source.observe(test_input, mode=placement)
            points = {"source": len(source.checkpoints), "bytes": source.trace_bytes}
            actual, answer = target.observe(test_input, trace=placement, cached=cached)
            points["target"] = answer["checkpoints"]
        parts = {k: sum(v[before.get(k, 0):]) for k, v in timings.items() if len(v) > before.get(k, 0)}
        return expected, actual, parts, points

    try:
        visible, _ = common.seeds(case)
        for iterations in ITERATIONS:
            test_input = common.inputs(case, source, visible[0], 0, "visible", iterations=iterations)
            run(test_input, "untraced")                          # warms both sides; not recorded
            run(test_input, "traced")
            run(test_input, "traced_stmt")                       # so no recorded run carries an instrumentation
            for repeat in range(REPEATS):
                order = ["untraced", "traced", "traced_cached", "traced_stmt"]
                order = order[repeat % 4:] + order[:repeat % 4]
                for mode in order:
                    expected, actual, parts, points = run(test_input, mode)
                    with timings.of("compare"):
                        found = common.differences(case, expected, actual)
                    result["runs"].append({"iterations": iterations, "repeat": repeat, "mode": mode, "parts": parts,
                                           "compare": timings["compare"][-1], "checkpoints": points,
                                           "differences": len(found)})
                    common.write("tracing", result)              # as it goes: a job cut short keeps what it measured
                    print(f"iterations {iterations} repeat {repeat} {mode}: source "
                          f"{sum(v for k, v in parts.items() if k.startswith('source') and k.endswith('_total')):.1f}s, "
                          f"target {sum(v for k, v in parts.items() if k.startswith('target') and k.endswith('_total')):.1f}s,"
                          f" checkpoints {points}", flush=True)
    finally:
        made.close()


if __name__ == "__main__":
    main()
