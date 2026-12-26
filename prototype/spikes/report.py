"""PROTOTYPE (issue #84): the figures of one `spikes.yml` run, put against `criteria.md`.

    python prototype/spikes/report.py <directory holding the run's artifacts>

Prints Markdown: each spike's numbers and verdict, then the lane time of one procedure and of 3,000. Every number the
estimate assumes rather than measures is a constant below.
"""
from __future__ import annotations

import collections
import json
import math
import pathlib
import statistics
import sys

VISIBLE, HOLDOUT = 5, 3                     # seeds per artefact (spec, the limits table)
EXPRESSIONS = 60                            # scalar expressions of InvoiceCustomerOrders, counted roughly by hand
EXTRA_SEEDS = 5                             # extra blind visible seeds a surviving mutant gets
VALIDATOR_INPUTS = 200                      # the validator's input budget: the spec fixes one but does not say it
VALIDATOR_ORIGINAL_RUNS = 3                 # each input runs three times on the original (spec "The final validator")
VALIDATOR_SIZES = {50: 0.80, 500: 0.18, 5000: 0.02}      # share of the validator's inputs at each table size
SAMPLE = 300
ARTEFACTS = 3000
LANES = 16
BUDGET_MINUTES = 57                         # the spec's 1,900 lane-hours over 2,000 artefacts

median = statistics.median


def load(directory: pathlib.Path) -> dict[str, list[dict]]:
    found: dict[str, list[dict]] = collections.defaultdict(list)
    for path in sorted(directory.rglob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if "spike" in data:
            found[data["spike"]].append(data)
    return found


def spread(values: list[float]) -> str:
    return f"{median(values):.1f} s ({min(values):.1f}–{max(values):.1f}, n={len(values)})"


# ---------------------------------------------------------------------------- S2

def tracing(data: dict) -> str:
    by = collections.defaultdict(dict)
    for run in data["runs"]:
        by[(run["iterations"], run["repeat"])][run["mode"]] = run

    def seconds(run: dict, suffix: str) -> float:
        return sum(v for k, v in run["parts"].items() if k.endswith(suffix))

    rows, verdicts = [], {}
    for mode in ("traced", "traced_cached", "traced_stmt"):
        full, execution = collections.defaultdict(list), collections.defaultdict(list)
        for (iterations, _), modes in by.items():
            if "untraced" not in modes or mode not in modes:
                continue
            plain, traced = modes["untraced"], modes[mode]
            base = seconds(plain, "_total")
            full[iterations].append((base + seconds(traced, "_total") + traced["compare"]) / base)
            called = seconds(plain, "_call")
            execution[iterations].append((called + seconds(traced, "_call")) / called)
        for iterations in sorted(full):
            points = next(m[mode]["checkpoints"] for (i, _), m in by.items() if i == iterations and mode in m)
            rows.append(f"| {mode} | {iterations} | {points['target']} | "
                        f"{median(full[iterations]):.2f} ({min(full[iterations]):.2f}–{max(full[iterations]):.2f}) | "
                        f"{median(execution[iterations]):.2f} ({min(execution[iterations]):.2f}–"
                        f"{max(execution[iterations]):.2f}) |")
        if all(max(full[i]) <= 3 and max(execution[i]) <= 3 for i in full):
            verdicts[mode] = "pass"
        elif any(min(full[i]) > 3 for i in full):
            verdicts[mode] = "fail"
        else:
            verdicts[mode] = "unclear"
    verdict = verdicts["traced"]
    if verdict == "pass" and verdicts["traced_stmt"] != "pass":
        verdict = "unclear"
    differences = sum(r["differences"] for r in data["runs"])
    return "\n".join([
        f"## S2 tracing: {verdict}", "",
        f"By placement: {verdicts}. Differences between the sides over {len(data['runs'])} runs: {differences}.", "",
        "| Mode | Iterations | Checkpoints | Full ratio | Execution ratio |", "|---|---|---|---|---|", *rows])


# ---------------------------------------------------------------------------- S4

def mutation(shards: list[dict]) -> tuple[str, dict]:
    mutants = [m for s in shards for m in s["mutants"]]
    paired = collections.defaultdict(dict)
    for s in shards:
        for run in s["paired"]:
            paired[run["mutant"]][run["reload"]] = run["seconds"]
    ratio = median(p["all"] / p["changed"] for p in paired.values() if len(p) == 2) if paired else 1.0
    sample = shards[0]["sample_total"]
    mean = statistics.fmean(m["seconds"] for m in mutants)
    minutes = {"reload changed": mean * sample / 60, "reload all (as built)": mean * ratio * sample / 60}
    verdicts = {k: "pass" if v <= 29 else "fail" if v > 57 else "unclear" for k, v in minutes.items()}
    verdict = verdicts["reload changed"] if len(set(verdicts.values())) == 1 else "unclear"
    survivors = [m for m in mutants if m["killed_by"] is None]
    cold = [c["seconds"] for s in shards for c in s["cold"]]
    by_group = collections.defaultdict(lambda: [0, 0])
    for m in mutants:
        by_group[m["group"]][0] += 1
        by_group[m["group"]][1] += m["killed_by"] is None
    interval = 1.96 * math.sqrt(max(len(survivors), 1) / len(mutants) * (1 - len(survivors) / len(mutants)) / len(mutants))
    lines = [
        f"## S4 mutation: {verdict}", "",
        f"Pool {shards[0]['pool']} mutants; sample {sample}; {len(mutants)} run.",
        f"Seconds per mutant: mean {mean:.1f}, median {median(m['seconds'] for m in mutants):.1f}; "
        f"{3600 / mean:.0f} mutants an hour on one lane ({1 / mean:.4f} a second).",
        "Sample on one lane: " + ", ".join(f"{k} {v:.0f} min ({verdicts[k]})" for k, v in minutes.items()) + ".",
        f"Paired reload all / changed: {ratio:.2f} over {len(paired)} mutants.",
        f"A new process per mutant (today's runner) costs {median(cold):.0f} s each before the mutant's own inputs.",
        f"Survivors on 5 visible + 3 hold-out seeds: {len(survivors)}/{len(mutants)} "
        f"({len(survivors) / len(mutants):.0%} ± {interval:.0%}), equivalent mutants not separated.",
        "Survivors by group: " + ", ".join(f"{g} {s}/{n}" for g, (n, s) in sorted(by_group.items())) + ".",
    ]
    killed = [m for m in mutants if m["killed_by"] is not None]
    per_input = statistics.fmean(m["seconds"] / m["inputs_run"] for m in mutants if m["inputs_run"])
    lines.append(f"Kills on the first input: {sum(m['killed_by'] == 0 for m in killed)}/{len(killed)}. "
                 f"Seconds per mutant per input: {per_input:.1f}.")
    broken = [m for m in mutants if str(m["how"]).startswith("runner failed")]
    lines.append(f"Kills that were the runner failing rather than a difference: {len(broken)}.")
    return "\n".join(lines), {"sample_minutes": mean * sample / 60, "sample": sample,
                              "survival": len(survivors) / len(mutants), "per_input": per_input}


# ---------------------------------------------------------------------------- S5

def validator(data: dict) -> tuple[str, dict]:
    rows, strict, reachable = [], [], []
    for found in data["searches"]:
        total, dead = found["statements"], found["statements_dead"]
        share = found["statements_covered"] / total
        live = found["statements_covered"] / (total - dead)
        branch = found["branches_covered"] / found["branches"]

        def first(denominator: int) -> str:
            return next((str(p["input"]) for p in found["curve"]
                         if p["statements"] / denominator >= 0.95 and p["branches"] / found["branches"] >= 0.90), "never")

        rows.append(f"| {found['seed']} | {'yes' if found['literal_dictionary'] else 'no'} | {share:.1%} | {live:.1%} | "
                    f"{branch:.1%} | {first(total)} | {first(total - dead)} | {found['inputs']} |")
        if found["literal_dictionary"]:
            strict.append(share >= 0.95 and branch >= 0.90)
            reachable.append(live >= 0.95 and branch >= 0.90)

    def judged(passed: list[bool]) -> str:
        return "pass" if all(passed) else "fail" if not any(passed) else "unclear"

    verdict = judged(strict) if judged(strict) == judged(reachable) else "unclear"
    sizes = collections.defaultdict(list)
    for entry in data["sizes"]:
        if "failed" not in entry:
            sizes[entry["rows"]].append(entry)
    per_size = {rows_: median(VALIDATOR_ORIGINAL_RUNS * e["source"] + e["target"] + e["compare"] for e in found)
                for rows_, found in sizes.items()}
    lines = [
        f"## S5 validator coverage: {verdict}", "",
        f"Counting unreachable statements: {judged(strict)}. Leaving them out: {judged(reachable)}.", "",
        "| Generator seed | Literal dictionary | Statements | Reachable statements | Branches | Inputs to threshold | "
        "Inputs to threshold, reachable | Inputs used |", "|---|---|---|---|---|---|---|---|", *rows, "",
        "Missed statements: " + str(sorted({s for f in data["searches"] for s in f["missed_statements"]})) + ".",
        "Seconds per input by rows a table (original once, converted once): " + "; ".join(
            f"{r}: {median(e['source'] for e in f):.0f} s + {median(e['target'] for e in f):.0f} s, "
            f"{sum(e['differences'] > 0 for e in f)} of {len(f)} differ" for r, f in sorted(sizes.items())) + ".",
    ]
    failed = [e for e in data["sizes"] if "failed" in e]
    if failed:
        lines.append("Sizes that could not be run: " + "; ".join(f"{e['rows']}: {e['failed'][:200]}" for e in failed))
    return "\n".join(lines), per_size


# ---------------------------------------------------------------------------- S1 and the estimate

def run_time(data: dict, mutants: dict, per_size: dict) -> str:
    phases = {k: v["median"] for k, v in data["phases"].items()}
    traced = []                                       # one input, both sides, untraced and traced: what layers 4-5 cost
    checkpoint = collections.defaultdict(list)
    for run in data["trace"]:
        plain = sum(v for k, v in run["plain"].items() if k != "checkpoints")
        with_trace = sum(v for k, v in run["target"].items() if k != "checkpoints")
        source = run["source"].get("source_iter_total", 0)
        untraced = phases["source_total"] + plain
        traced.append((untraced, untraced + source + with_trace, run["cached"]))
        if run["checkpoints"]:
            checkpoint["cached" if run["cached"] else "as designed"].append(
                run["target"]["checkpoints"] / run["checkpoints"])
    untraced = median(t[0] for t in traced)
    full = median(t[1] for t in traced if not t[2])
    reload = collections.defaultdict(list)
    for run in data["reload"]:
        reload[run["reload"]].append(run["seconds"])
    expression = median(data["expression"]["seconds_source"]) + median(data["expression"]["seconds_target"])
    inputs = [i["seconds"] for i in data["inputs"]]
    target_phase = {p: median(i["target"][p] for i in data["inputs"])
                    for p in ("load", "session_open", "call", "session_close", "observe")}

    setup = sum(phases[p] for p in ("extract_lower_generate_write", "source_setup", "target_setup"))
    validator_input = sum(share * per_size.get(rows, max(per_size.values())) for rows, share in VALIDATOR_SIZES.items())
    survivors = mutants["survival"] * mutants["sample"]
    parts = {
        "Setup (extract, lower, generate, open both sandboxes)": setup,
        "Layer 2, static check": phases["static_check"],
        f"Layer 3, {EXPRESSIONS} expression checks": EXPRESSIONS * expression,
        f"Layers 4 and 5, {VISIBLE + HOLDOUT} inputs, fully traced": (VISIBLE + HOLDOUT) * full,
        f"Layer 6, mutation sample of {mutants['sample']}": mutants["sample_minutes"] * 60,
        f"Layer 6, {EXTRA_SEEDS} extra seeds for each survivor": survivors * EXTRA_SEEDS * mutants["per_input"],
        f"Final validator, {VALIDATOR_INPUTS} inputs": VALIDATOR_INPUTS * validator_input,
    }
    total = sum(parts.values()) / 60
    verdict = "pass" if total <= BUDGET_MINUTES else "fail" if total > 3 * BUDGET_MINUTES else "unclear"
    hours = total * ARTEFACTS / 60
    lines = [
        f"## S1 run time: {verdict}", "",
        f"Per input, both sides, untraced: {spread(inputs)}. Target phases: "
        + ", ".join(f"{k} {v:.1f} s" for k, v in target_phase.items()) + ".",
        f"Per input, both sides, untraced and traced: {full:.1f} s against {untraced:.1f} s untraced.",
        "Per checkpoint, Spark side: " + ", ".join(f"{k} {median(v):.2f} s" for k, v in checkpoint.items()) + ".",
        "Reload " + ", ".join(f"{k}: {spread(v)}" for k, v in reload.items()) + ".",
        f"One expression check, both sides: {expression:.2f} s.", "",
        "| Part | Lane-minutes |", "|---|---|",
        *[f"| {k} | {v / 60:.1f} |" for k, v in parts.items()], f"| **Total** | **{total:.0f}** |", "",
        f"One procedure: {total / 60:.1f} lane-hours. {ARTEFACTS} procedures like it: {hours:,.0f} lane-hours, "
        f"{hours / LANES / 24:.0f} days on {LANES} lanes.",
    ]
    return "\n".join(lines)


def z3_report(data: dict) -> str:
    lines = ["## S3 Z3", ""]
    for name, label in (("chosen", "The list fixed before the run"), ("chosen_data", "Without catalog predicates")):
        counts = collections.Counter(r["status"] for r in data[name])
        short = counts["unmodelled"] + counts["partly"]
        verdict = "pass" if short <= 3 else "fail" if counts["unmodelled"] > 3 else "unclear"
        seconds = [g["seconds"] for r in data[name] for g in r.get("goals", {}).values()]
        lines.append(f"- {label}: **{verdict}**. {dict(counts)}; solve time median {median(seconds) * 1000:.0f} ms, "
                     f"most {max(seconds) * 1000:.0f} ms.")
    return "\n".join(lines)


def host(data: dict) -> str:
    rows = collections.defaultdict(list)
    for level in data["levels"]:
        rows[level["lanes"]].append(level)
    lines = ["## S6 host", "", f"{data['host']}", "", "| Lanes | Inputs an hour | Seconds per input | "
             "Lowest memory available (MiB) | Failed |", "|---|---|---|---|---|"]
    for lanes, found in sorted(rows.items()):
        good = [f for f in found if "failed" not in f]
        lines.append(f"| {lanes} | " + (
            ", ".join(f"{f['inputs_per_hour']:.0f}" for f in good) + " | "
            + ", ".join(f"{f['per_input']['median']:.0f}" for f in good) if good else "- | -")
            + f" | {min(f['memory_available_lowest_mib'] for f in found)} | {len(found) - len(good)} |")
    return "\n".join(lines)


def main() -> None:
    found = load(pathlib.Path(sys.argv[1]))
    mutants, per_size = None, None
    sections = []
    if "tracing" in found:
        sections.append(tracing(found["tracing"][0]))
    if "z3" in found:
        sections.append(z3_report(found["z3"][0]))
    if "mutation" in found:
        text, mutants = mutation(found["mutation"])
        sections.append(text)
    if "validator" in found:
        text, per_size = validator(found["validator"][0])
        sections.append(text)
    if "run_time" in found and mutants and per_size:
        sections.insert(0, run_time(found["run_time"][0], mutants, per_size))
    if "host" in found:
        sections.append(host(found["host"][0]))
    print("\n\n".join(sections))


if __name__ == "__main__":
    main()
