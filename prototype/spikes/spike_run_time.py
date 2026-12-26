"""PROTOTYPE (issue #84), S1: the 150-line procedure through every layer built so far, timed per layer, per input, per
checkpoint, and one expression check as a prototype of layer 3."""
from __future__ import annotations

import random
import time

import common
import sides
from migrt.core.testing.inputs import empty_input

REPEATS = 3


def main() -> None:
    timings = common.Timings()
    made = sides.open_sides("invoice", timings)
    case, source, target = made.case, made.source, made.target
    result: dict = {"case": case.identity, "manual_items_generated": case.manual_items, "tables_target": len(case.used),
                    "tables_source": len(source.tables.tables), "inputs": [], "reload": [], "trace": []}
    try:
        visible, holdout = common.seeds(case)
        chosen = [(s, "visible") for s in visible] + [(s, "holdout") for s in holdout]
        made_inputs = []
        for index, (seed, role) in enumerate(chosen):
            with timings.of("generate_input"):
                made_inputs.append(common.inputs(case, source, seed, index, role))

        empty = empty_input(source.tables)
        empty.arguments.update({case.definition.table_parameter: "", "@PackedByPersonID": "1",
                                "@InvoicedByPersonID": "1"})
        for _ in range(REPEATS):
            with timings.of("static_check"):
                source.observe(empty)
                target.observe(empty)

        for repeat in range(2):
            for index, test_input in enumerate(made_inputs):
                started = time.perf_counter()
                expected = source.observe(test_input)
                source_seconds = time.perf_counter() - started
                actual, answer = target.observe(test_input)
                with timings.of("compare"):
                    found = common.differences(case, expected, actual)
                result["inputs"].append({
                    "index": index, "repeat": repeat, "seconds": time.perf_counter() - started,
                    "source_seconds": source_seconds, "target": answer["timings"],
                    "within": answer["within"], "jobs": answer["jobs"],
                    "error": expected.error.number if expected.error else None, "differences": len(found)})

        # Reloading every table, as built, against reloading only what the last run wrote. Alternating, same input.
        target.observe(made_inputs[0])
        for repeat in range(REPEATS * 2):
            for reload in (("all", "changed") if repeat % 2 == 0 else ("changed", "all")):
                _, answer = target.observe(made_inputs[0], reload=reload)
                result["reload"].append({"reload": reload, "seconds": sum(answer["timings"].values())
                                         - answer["timings"]["checkpoints"], "load": answer["timings"]["load"]})

        # Per checkpoint: the same inputs traced, checkpoint contents collected afresh or kept until written.
        for repeat in range(REPEATS):
            for index in (0, 1, 4):                               # two happy paths and the error path
                test_input = made_inputs[index]
                expected = source.observe(test_input)
                _, plain = target.observe(test_input)
                before = {k: len(v) for k, v in timings.items()}
                source.observe(test_input, mode="iter")
                source_parts = {k: timings[k][before.get(k, 0):] for k in timings if k.startswith("source_iter")}
                order = (False, True) if repeat % 2 == 0 else (True, False)
                for cached in order:
                    _, traced = target.observe(test_input, trace="iter", cached=cached)
                    result["trace"].append({
                        "index": index, "repeat": repeat, "cached": cached, "checkpoints": traced["checkpoints"],
                        "source_checkpoints": len(source.checkpoints), "source_bytes": source.trace_bytes,
                        "target_bytes": traced["trace_bytes"], "target": traced["timings"], "plain": plain["timings"],
                        "source": {k: sum(v) for k, v in source_parts.items()},
                        "error": expected.error.number if expected.error else None})

        result["expression"] = expression_check(case, source, target)
    finally:
        made.close()
    # Setting both sides up again, twice more, for the spread of the once-per-verification costs.
    for _ in range(2):
        again = sides.open_sides("invoice", timings)
        again.close()
    result["phases"] = {k: common.summary(v) for k, v in timings.items()}
    common.write("run_time", result)


def expression_check(case, source, target) -> dict:
    """One row-level expression of the procedure over 200 random tuples on each side (spec "Expression checks")."""
    rng = random.Random(1)
    tuples = [(rng.randint(-1000, 1000), f"{rng.randint(-10**6, 10**6) / 100:.2f}", rng.choice(["0.000", "10.000", "15.000"]))
              for _ in range(200)]
    found: dict = {"tuples": len(tuples), "seconds_source": [], "seconds_target": []}
    values = ",".join(f"({q}, {p}, {t})" for q, p, t in tuples)
    for _ in range(REPEATS):
        started = time.perf_counter()
        with source._scratch.connect() as conn:
            conn.query("CREATE TABLE #e (q int NULL, p decimal(18,2) NULL, t decimal(18,3) NULL)")
            conn.query(f"INSERT INTO #e VALUES {values}")
            conn.query("SELECT ROUND(q * p * t / 100.0, 2) AS v FROM #e")
        found["seconds_source"].append(time.perf_counter() - started)
        found["seconds_target"].append(target._call({"op": "expression", "rows": tuples})["seconds"])
    return found


if __name__ == "__main__":
    main()
