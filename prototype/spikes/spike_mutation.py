"""PROTOTYPE (issue #84), S4: mutants per second on the P90 procedure.

Each mutant runs on the visible seeds and stops at its first kill; survivors run on the hold-out seeds too (spec "The
inner checks"). The original's observations are taken once per input. First a paired comparison on a subset: reloading
every table per run, as the runner is built, against reloading only what the last run wrote. Then the sample.
"""
from __future__ import annotations

import collections
import os
import random
import time

import common
import mutate
import sides

SAMPLE = 300                     # the spec's sample per artefact
PAIRED = 24
BUDGET_SECONDS = float(os.environ.get("SPIKE_MUTATION_BUDGET", 3 * 3600))
# "i/n": this job takes every n-th mutant of the order, from the i-th, so n jobs cover the sample between them. Each
# slice stays stratified, and each job is one lane. The paired comparison is the first job's.
SHARD, SHARDS = (int(v) for v in (os.environ.get("SPIKE_SHARD") or "0/1").split("/"))


def main() -> None:
    timings = common.Timings()
    made = sides.open_sides("invoice", timings)
    case, source, target = made.case, made.source, made.target
    result: dict = {"case": case.identity, "paired": [], "mutants": [], "cold": []}
    try:
        visible, holdout = common.seeds(case)
        chosen = [(s, "visible") for s in visible] + [(s, "holdout") for s in holdout]
        made_inputs = [common.inputs(case, source, seed, i, role) for i, (seed, role) in enumerate(chosen)]
        expected = [source.observe(t) for t in made_inputs]
        baseline = []
        for test_input, want in zip(made_inputs, expected):
            actual, _ = target.observe(test_input)
            baseline.append(len(common.differences(case, want, actual)))
        result["baseline_differences"] = baseline
        assert not any(baseline), "the unmutated conversion differs, so no kill would mean anything"

        package = case.out / "mutants"
        package.mkdir()
        (package / "__init__.py").write_text("", encoding="utf-8")
        all_mutants = mutate.mutants(case.module_source, case.function)
        result["pool"] = len(all_mutants)
        result["pool_by_group"] = collections.Counter(g for g, _, _ in all_mutants)
        order = _stratified(all_mutants, random.Random(84))[:SAMPLE]
        for number, (_, _, text) in enumerate(all_mutants):
            (package / f"m{number}.py").write_text(text, encoding="utf-8")

        def run(number: int, reload: str) -> dict:
            nonlocal target
            started = time.perf_counter()
            ran, killed_by, how = 0, None, None
            for at, (test_input, want) in enumerate(zip(made_inputs, expected)):
                try:
                    actual, _ = target.observe(test_input, reload=reload, module=f"mutants.m{number}")
                except (RuntimeError, OSError) as failed:     # the mutant broke the runner: it is dead, and said so
                    ran, killed_by, how = ran + 1, at, "runner failed: " + str(failed)[:200]
                    if target.ended():                        # the process died with it: the next mutant needs one
                        target.close()
                        made.target = target = sides.Target(case, source.sequences, timings)
                    break
                ran += 1
                found = common.differences(case, want, actual)
                if found:
                    killed_by, how = at, found[0].to_json()["kind"] if "kind" in found[0].to_json() else "differs"
                    break
            group, what, _ = all_mutants[number]
            return {"mutant": number, "group": group, "what": what, "inputs_run": ran, "killed_by": killed_by,
                    "how": how, "seconds": time.perf_counter() - started, "reload": reload}

        result["shard"], result["shards"], result["sample_total"] = SHARD, SHARDS, len(order)
        for at, number in enumerate(order[:PAIRED] if SHARD == 0 else []):
            for reload in (("all", "changed") if at % 2 == 0 else ("changed", "all")):
                result["paired"].append(run(number, reload))

        order = order[SHARD::SHARDS]
        started = time.perf_counter()
        for number in order:
            if time.perf_counter() - started > BUDGET_SECONDS:
                break
            found = run(number, "changed")
            result["mutants"].append(found)
            print(f"{len(result['mutants'])}/{len(order)} {found['what']}: killed by {found['killed_by']} "
                  f"in {found['seconds']:.1f}s", flush=True)
            result["sample_seconds"] = time.perf_counter() - started
            common.write("mutation", result)                    # as it goes: a job cut short keeps what it measured
        result["sample_size"] = len(order)
        result["sample_seconds"] = time.perf_counter() - started

        # A process of its own per mutant, as the runner is built today (one process per verification).
        for _ in range(3):
            fresh = common.Timings()
            started = time.perf_counter()
            other = sides.Target(case, source.sequences, fresh)
            try:
                other.observe(made_inputs[0], module=f"mutants.m{order[0]}")
            finally:
                other.close()
            result["cold"].append({"seconds": time.perf_counter() - started, "setup": fresh["target_setup"][0]})
    finally:
        made.close()
    result["phases"] = {k: common.summary(v) for k, v in timings.items()}
    common.write("mutation", result)


def _stratified(all_mutants: list, rng: random.Random) -> list[int]:
    """Every mutant's number, in an order whose every prefix is stratified by operator group (spec "Mutation testing")."""
    groups: dict[str, list[int]] = collections.defaultdict(list)
    for number, (group, _, _) in enumerate(all_mutants):
        groups[group].append(number)
    keyed = []
    for members in groups.values():
        rng.shuffle(members)
        keyed += [((i + rng.random()) / len(members), n) for i, n in enumerate(members)]
    return [n for _, n in sorted(keyed)]


if __name__ == "__main__":
    main()
