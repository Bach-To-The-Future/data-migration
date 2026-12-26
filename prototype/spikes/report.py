"""PROTOTYPE (issue #84): the figures of one `spikes.yml` run, put against `criteria.md`.

    python prototype/spikes/report.py <directory holding one run's artifacts>

Prints Markdown: each spike's numbers and verdict, the lane time of one procedure and of 3,000, and what that estimate
assumes rather than measures (the constants below). A spike whose data is incomplete gets no verdict.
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
ARTEFACTS = 3000
LANES = 16
BUDGET_MINUTES = 57                         # the spec's 1,900 lane-hours over 2,000 artefacts
TRACING_REPEATS, TRACING_SIZES = 5, 2
GENERATOR_SEEDS = 3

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


def span(values: list[float]) -> str:
    return f"{median(values):.2f} ({min(values):.2f}–{max(values):.2f})"


def equivalence(found: list[dict]) -> str:
    cases = {k: v for data in found for k, v in data["cases"].items()}
    bad = not {"cursor", "invoice"} <= cases.keys() or any(v["failures"] for v in cases.values())
    return "\n".join(["## Equivalence check: " + ("NOT PASSED, so no figure below can be trusted" if bad else "passed"), "",
                      ", ".join(f"{k}: {v['failures']} failures on {v['seeds']} seeds" for k, v in sorted(cases.items()))
                      or "No result."])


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
        per_point = {"source": [], "target": []}
        for (iterations, _), modes in sorted(by.items()):
            if "untraced" not in modes or mode not in modes:
                continue
            plain, traced = modes["untraced"], modes[mode]
            base = seconds(plain, "_total")
            full[iterations].append((base + seconds(traced, "_total") + traced["compare"]) / base)
            called = seconds(plain, "_call")
            execution[iterations].append((called + seconds(traced, "_call")) / called)
            # The original: how much longer its traced run took. The generated side times its checkpoints itself.
            extra = sum(v for k, v in traced["parts"].items() if k.startswith("source") and k.endswith("_total"))
            per_point["source"].append((extra - plain["parts"]["source_total"]) / traced["checkpoints"]["source"])
            spent = sum(v for k, v in traced["parts"].items() if k.startswith("target") and k.endswith("_checkpoints"))
            per_point["target"].append(spent / traced["checkpoints"]["target"])
        for iterations in sorted(full):
            points = next(m[mode]["checkpoints"] for (i, _), m in by.items() if i == iterations and mode in m)
            rows.append(f"| {mode} | {iterations} | {points['source']} / {points['target']} | {span(full[iterations])} | "
                        f"{span(execution[iterations])} | {median(per_point['source']):.3f} / "
                        f"{median(per_point['target']):.3f} |")
        if len(full) < TRACING_SIZES or any(len(v) < TRACING_REPEATS for v in full.values()):
            verdicts[mode] = "incomplete"
        elif all(max(full[i]) <= 3 and max(execution[i]) <= 3 for i in full):
            verdicts[mode] = "pass"
        elif any(min(full[i]) > 3 for i in full):
            verdicts[mode] = "fail"
        else:
            verdicts[mode] = "unclear"
    verdict = verdicts["traced"]
    if verdict == "pass" and verdicts["traced_stmt"] == "fail":
        verdict = "unclear"
    differences = sum(r["differences"] for r in data["runs"])
    if differences:
        verdict = f"unclear (the sides differed {differences} times)"
    size = max(r["checkpoints"]["bytes"] for r in data["runs"])
    return "\n".join([
        f"## S2 tracing: {verdict}", "",
        f"By placement: {verdicts}. Differences between the sides over {len(data['runs'])} runs: {differences}.", "",
        "| Mode | Iterations | Checkpoints (source / target) | Full ratio | Execution ratio | Seconds a checkpoint |",
        "|---|---|---|---|---|---|", *rows, "",
        f"Checkpoint contents (up to {size / 1024:.0f} KiB an input from SQL Server) are collected but not compared between "
        "the sides, which the tool has yet to build, so the ratios leave that comparison out."])


# ---------------------------------------------------------------------------- S4

def mutation(shards: list[dict]) -> tuple[str, dict]:
    mutants = [m for s in shards for m in s["mutants"]]
    paired = collections.defaultdict(dict)
    for s in shards:
        for run in s["paired"]:
            paired[run["mutant"]][run["reload"]] = run["seconds"]
    pairs = [p for p in paired.values() if len(p) == 2]
    ratio = sum(p["all"] for p in pairs) / sum(p["changed"] for p in pairs) if pairs else None
    sample = shards[0]["sample_total"]
    mean = statistics.fmean(m["seconds"] for m in mutants)
    minutes = {"skipping reloads where it can": mean * sample / 60}
    if ratio is not None:
        minutes["reloading everything (as built)"] = mean * ratio * sample / 60
    verdicts = {k: "pass" if v <= 29 else "fail" if v > 57 else "unclear" for k, v in minutes.items()}
    verdict = verdicts["skipping reloads where it can"] if len(set(verdicts.values())) == 1 else "unclear"
    survivors = [m for m in mutants if m["killed_by"] is None]
    cold = [c["seconds"] for s in shards for c in s["cold"]]
    by_group = collections.defaultdict(lambda: [0, 0])
    for m in mutants:
        by_group[m["group"]][0] += 1
        by_group[m["group"]][1] += m["killed_by"] is None
    share = len(survivors) / len(mutants)
    interval = 1.96 * math.sqrt(share * (1 - share) / len(mutants))
    killed = [m for m in mutants if m["killed_by"] is not None]
    per_input = statistics.fmean(m["seconds"] / m["inputs_run"] for m in mutants if m["inputs_run"])
    broken = [m for m in mutants if str(m["how"]).startswith("runner failed")]
    lines = [
        f"## S4 mutation: {verdict}", "",
        f"Pool {shards[0]['pool']} mutants; sample {sample}; {len(mutants)} run, by {len(shards)} jobs.",
        f"Seconds per mutant: mean {mean:.1f}, median {median(m['seconds'] for m in mutants):.1f}; "
        f"{3600 / mean:.0f} mutants an hour on one lane ({1 / mean:.4f} a second). Per mutant per input: {per_input:.1f} s.",
        "Sample on one lane: " + ", ".join(f"{k} {v:.0f} min ({verdicts[k]})" for k, v in minutes.items()) + ".",
        "A reload is skipped only when the same input runs twice running, which is mostly the first input after a mutant "
        "it killed. " + (f"Over {len(pairs)} mutants run both ways, reloading everything took {ratio:.2f} times as long."
                         if ratio is not None else
                         "No mutant was run both ways; the run-time spike's reload figures compare the two."),
        f"A new process running one mutant on one input (today's runner starts one a verification): "
        f"{median(cold):.0f} s." if cold else "No cold-process sample.",
        f"Survivors on {VISIBLE} visible + {HOLDOUT} hold-out seeds: {len(survivors)}/{len(mutants)} "
        f"({share:.0%} ± {interval:.0%}), equivalent mutants not separated.",
        "Survivors by group: " + ", ".join(f"{g} {s}/{n}" for g, (n, s) in sorted(by_group.items())) + ".",
        f"Kills on the first input: {sum(m['killed_by'] == 0 for m in killed)}/{len(killed)}. "
        f"Kills that were the runner failing rather than a difference: {len(broken)}.",
    ]
    return "\n".join(lines), {"sample_minutes": mean * sample / 60, "sample": sample, "survival": share,
                              "per_input": per_input}


# ---------------------------------------------------------------------------- S5

def validator(data: dict) -> tuple[str, dict]:
    rows, strict, reachable, rejected = [], [], [], 0
    for found in data["searches"]:
        total, dead = found["statements"], found["statements_dead"]
        share = found["statements_covered"] / total
        live = found["statements_covered"] / (total - dead)
        branch = found["branches_covered"] / found["branches"]
        rejected += found["errors"].get("rejected", 0)

        def first(denominator: int) -> str:
            return next((str(p["input"]) for p in found["curve"]
                         if p["statements"] / denominator >= 0.95 and p["branches"] / found["branches"] >= 0.90), "never")

        rows.append(f"| {found['seed']} | {'yes' if found['literal_dictionary'] else 'no'} | {share:.1%} | {live:.1%} | "
                    f"{branch:.1%} | {first(total)} | {first(total - dead)} | {found['inputs']} | "
                    f"{found['errors'].get('rejected', 0)} |")
        if found["literal_dictionary"]:
            strict.append(share >= 0.95 and branch >= 0.90)
            reachable.append(live >= 0.95 and branch >= 0.90)

    def judged(passed: list[bool]) -> str:
        if len(passed) < GENERATOR_SEEDS:
            return "incomplete"
        return "pass" if all(passed) else "fail" if not any(passed) else "unclear"

    verdict = judged(strict) if judged(strict) == judged(reachable) else "unclear"
    sizes = collections.defaultdict(list)
    for entry in data["sizes"]:
        if "failed" not in entry:
            sizes[entry["rows"]].append(entry)
    per_size = {rows_: median(e["generate"] + VALIDATOR_ORIGINAL_RUNS * e["source"] + e["target"] + e["compare"]
                              for e in found) for rows_, found in sizes.items()}
    lines = [
        f"## S5 validator coverage: {verdict}", "",
        f"Counting unreachable statements: {judged(strict)}. Leaving them out: {judged(reachable)}.", "",
        "| Generator seed | Literal dictionary | Statements | Reachable statements | Branches | Inputs to threshold | "
        "Inputs to threshold, reachable | Inputs used | Rejected by the database |", "|---|---|---|---|---|---|---|---|---|",
        *rows, "",
        "Missed statements: " + str(sorted({s for f in data["searches"] for s in f["missed_statements"]})) + ".",
        "Seconds per input by rows a table (generate; original once; generated side once): " + "; ".join(
            f"{r}: {median(e['generate'] for e in f):.0f} + {median(e['source'] for e in f):.0f} + "
            f"{median(e['target'] for e in f):.0f} s, {sum(e['differences'] > 0 for e in f)} of {len(f)} differ"
            for r, f in sorted(sizes.items())) + ".",
    ]
    if rejected:
        lines.append(f"First rejection: {next(f['errors']['first rejection'] for f in data['searches'] if 'first rejection' in f['errors'])}")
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
        untraced = phases["source_total"] + plain + phases["compare"]
        traced.append((untraced, untraced + source + with_trace + phases["compare"], run["cached"]))
        if run["checkpoints"]:
            checkpoint["generated side, cached" if run["cached"] else "generated side"].append(
                run["target"]["checkpoints"] / run["checkpoints"])
            checkpoint["original"].append((source - phases["source_total"]) / run["source_checkpoints"])
    untraced = median(t[0] for t in traced)
    full = median(t[1] for t in traced if not t[2])
    reload = collections.defaultdict(list)
    for run in data["reload"]:
        reload[run["reload"]].append(run["seconds"])
    expression = median(data["expression"]["seconds_source"]) + median(data["expression"]["seconds_target"])
    inputs = [i["seconds"] for i in data["inputs"]]
    differing = sum(i["differences"] > 0 for i in data["inputs"])
    target_phase = {p: median(i["target"][p] for i in data["inputs"])
                    for p in ("load", "session_open", "call", "session_close", "observe")}

    broken_down = [i for i in data["inputs"] if "within" in i]
    within = {k: median(i["within"].get(k, 0.0) for i in broken_down) for k in ("writes", "state_table")} \
        if broken_down else {}
    setup = sum(phases[p] for p in ("extract_lower_generate_write", "source_setup", "target_setup"))
    absent = [rows for rows in VALIDATOR_SIZES if rows not in per_size]
    validator_input = sum(share * per_size.get(rows, max(per_size.values())) for rows, share in VALIDATOR_SIZES.items())
    survivors = mutants["survival"] * mutants["sample"]
    parts = {
        "Setup (extract, lower, generate, open both sandboxes)": setup,
        "Layer 2, static check": phases["static_check"],
        f"Layer 3, {EXPRESSIONS} expression checks": EXPRESSIONS * expression,
        f"Layers 4 and 5, {VISIBLE + HOLDOUT} inputs, generated and fully traced": (VISIBLE + HOLDOUT) * (
            phases["generate_input"] + full),
        f"Layer 6, mutation sample of {mutants['sample']}": mutants["sample_minutes"] * 60,
        f"Layer 6, {EXTRA_SEEDS} extra seeds for each survivor": survivors * EXTRA_SEEDS * mutants["per_input"],
        f"Final validator, {VALIDATOR_INPUTS} inputs": VALIDATOR_INPUTS * validator_input,
    }
    total = sum(parts.values()) / 60
    verdict = "pass" if total <= BUDGET_MINUTES else "fail" if total > 3 * BUDGET_MINUTES else "unclear"
    if absent and verdict != "fail":
        verdict = "unclear"
    hours = total * ARTEFACTS / 60
    lines = [
        f"## S1 run time: {verdict}", "",
        f"Per input, both sides, untraced: {spread(inputs)}; {differing} of {len(inputs)} differed. Generated side: "
        + ", ".join(f"{k} {v:.1f} s" for k, v in target_phase.items()) + ".",
        f"Per input, both sides, untraced and traced: {full:.1f} s against {untraced:.1f} s untraced.",
        *([f"Of the call's {target_phase['call']:.0f} s: {within['writes']:.0f} s in the support library's write "
           f"statements and {within['state_table']:.0f} s in its state table (which the first figure may contain); "
           f"{median(i['jobs'] for i in broken_down):.0f} Spark jobs."] if within else []),
        "Seconds a checkpoint: " + ", ".join(f"{k} {median(v):.2f}" for k, v in checkpoint.items()) + ".",
        "Reload " + ", ".join(f"{k}: {spread(v)}" for k, v in reload.items()) + ".",
        f"One expression check, both sides: {expression:.2f} s.", "",
        "| Part | Lane-minutes |", "|---|---|",
        *[f"| {k} | {v / 60:.1f} |" for k, v in parts.items()], f"| **Total** | **{total:.0f}** |", "",
        *([f"Table sizes {absent} could not be measured: the largest measured size stands in, so the validator's share "
           "is a lower bound.", ""] if absent else []),
        f"One procedure: {total / 60:.1f} lane-hours. {ARTEFACTS} procedures like it: {hours:,.0f} lane-hours, "
        f"{hours / LANES / 24:.0f} days on {LANES} lanes.", "",
        "Assumed, not measured:",
        f"- {EXPRESSIONS} scalar expressions in this procedure, one batch each like the one measured.",
        f"- The validator takes {VALIDATOR_INPUTS} inputs, {', '.join(f'{v:.0%} at {k} rows' for k, v in VALIDATOR_SIZES.items())}, "
        f"each run {VALIDATOR_ORIGINAL_RUNS} times on the original.",
        "- Mutants and extra seeds run in one long-lived process, skipping reloads where they can.",
        f"- All {ARTEFACTS} procedures cost what this one does, which is at the 90th percentile in length, so the total "
        "leans high on that count.",
        f"- Lanes scale evenly to {LANES}; only up to 4 on one runner were measured.",
        "- The parts come from different jobs, some from different runs, and runners differ by about 35%.",
        "- Layer 1's code checks cost nothing. No LLM step, repair, candidates, retries or unit-level checks are counted, "
        "so the total leans low on those.",
    ]
    return "\n".join(lines)


def z3_report(data: dict) -> str:
    def judged(rows: list[dict]) -> str:
        counts = collections.Counter(r["status"] for r in rows)
        seconds = [g["seconds"] for r in rows for g in r.get("goals", {}).values()]
        short = counts["unmodelled"] + counts["partly"]
        verdict = "pass" if short <= 3 else "fail" if counts["unmodelled"] > 3 else "unclear"
        return (f"**{verdict}**. {dict(counts)}; solve time median {median(seconds) * 1000:.0f} ms, "
                f"most {max(seconds) * 1000:.0f} ms.")

    return "\n".join(["## S3 Z3", "", f"- The list fixed before the run, which decides the verdict: {judged(data['chosen'])}",
                      "- For information only, a list drawn up afterwards without the catalog predicates, against the same "
                      f"thresholds: {judged(data['chosen_data'])}"])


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
    sections = [equivalence(found.get("equivalence", []))]
    if "tracing" in found:
        sections.append(tracing(found["tracing"][0]))
    if "z3" in found:
        sections.append(z3_report(found["z3"][0]))
    if "mutation" in found and any(s["mutants"] for s in found["mutation"]):
        text, mutants = mutation(found["mutation"])
        sections.append(text)
    if "validator" in found:
        text, per_size = validator(found["validator"][0])
        sections.append(text)
    missing = [name for name, there in (("run_time", "run_time" in found), ("mutation", mutants), ("validator", per_size))
               if not there]
    sections.insert(1, f"## S1 run time: not computable, missing {', '.join(missing)}" if missing
                    else run_time(found["run_time"][0], mutants, per_size))
    if "host" in found:
        sections.append(host(found["host"][0]))
    print("\n\n".join(sections))


if __name__ == "__main__":
    main()
