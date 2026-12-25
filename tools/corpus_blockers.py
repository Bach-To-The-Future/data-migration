"""How far the corpus procedures and triggers are from generating whole: the numbers every ticket report quotes before and after.

It measures the **development corpus**: the release hold-out is never generated, and nothing is printed about it (issue #38,
ADR 0027). Only `--release-review` reaches the hold-out, for release reviewers: what it prints goes in no ticket, pull
request or CI log.

For each procedure and trigger of the development corpus it generates the artefact and lists what still stops it, and
prints:

- the root blockers remaining: one for each (procedure, kind of construct) pair, with the cascades collapsed (a statement the
  generator handles that is refused only because a scope barrier made its scope uncertain is not a blocker of its own: the
  barrier is);
- the procedures with at most 1 and at most 3 blockers left, and how many generate whole, against the ceiling (a
  procedure with dynamic SQL or a schema change, or that only configures the server, is manual work for good, so it is never
  whole);
- how many of the whole ones are runnable (everything each runs, directly or further down, is whole too: `core/run_plan.py`
  says what runs), and for each that is not, what it runs and what is left in it; of a held-out dependency only that there is
  one;
- the table by waiting ticket: the procedures each ticket stops, the ones it is the only remaining ticket for, and the ones
  finishing it alone would make runnable; and below it the pair of tickets that together would make the most runnable;
- with `--full`, the table by kind of construct and the table by procedure;
- for the benchmark half, how many artefacts of each converted type (views, functions, procedures, triggers and batch
  scripts) generate whole: counts only, the early proxy for the first experiment's precondition (issue #73).

Each artefact is generated with the project it belongs to, as a run does: a read of a corpus view and a call to a corpus function are
imports, so they do not count as blockers (`--alone` measures every artefact by itself, as the tool first did).

A statement reports only its first failure, so what is counted is the construct that failed plus every kind with no
generation beneath it. It is a lower bound: a gap hidden by a decline (a type, a collation) shows up when the shallower ones
are fixed, and the total can rise. So the numbers of procedures that finishing tickets would make runnable are the most
it can give.

    run in the sandbox toolbox (it extracts the corpus from the sandbox SQL Server):
        docker compose -f sandbox/docker-compose.yml --profile tools run --no-deps --rm -T tools \\
            python tools/corpus_blockers.py [--full] [--alone] [--json before.json] [--compare before.json]
                [--release-review {hold-out,all}]

`--json PATH` writes the measurement; `--compare PATH` prints each headline number against an earlier one, cut to the same
artefacts (an earlier measurement of the whole corpus is cut to the development corpus, or the difference between the two
would be the hold-out's figures). A ticket report
quotes the output before and after, with both how many are whole and how many of those are runnable, and
`engine/tests/test_corpus_blockers.py` pins the numbers.
"""
from __future__ import annotations

import argparse
import collections
import dataclasses
import functools
import itertools
import json
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "corpus" / "tools"))
import membership                                                       # noqa: E402  (found on the path just added)

BATCHES = ROOT / "corpus" / "sample" / "artefacts" / "batches"
BATCH_DATABASE = "RetailSample"
CONVERTED_TYPES = ("view", "function", "stored_procedure", "trigger", "batch")       # the manifest's words
MEASURED = {"development": "the development corpus (the release hold-out is left out)", "hold-out": "the release hold-out",
            "all": "the whole corpus, with the release hold-out"}
DATABASES = ["RetailSample", "AdventureWorks2022", "WideWorldImporters"]
# manual work for good: such a procedure is never whole. `server_configuration` is a whole procedure that only configures the server.
FOR_GOOD = frozenset({"dynamic_sql_execution", "schema_change", "server_configuration"})
NO_TICKET = "none"
CAVEAT = ("caveat: lower bound. A statement reports only its first failure, so a gap hidden under it (a type, a collation, a "
          "deeper construct) shows up when the shallower ones are fixed, and the total can rise.")


class MeasurementError(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class Behind:                                               # what one procedure runs
    kinds: frozenset[str] = frozenset()                     # blocker kinds left in the artefacts it runs
    held_out: bool = False                                  # it runs a held-out artefact


@dataclasses.dataclass(frozen=True)
class Measurement:
    blockers: dict[str, frozenset[str]]      # procedure or trigger -> the kinds of construct that still stop it
    tickets: dict[str, tuple[str, ...]]      # kind -> the tickets it waits for (`none` where no ticket has taken it)
    scope: str = "development"               # whose artefacts these are (membership.SCOPES)
    benchmark: dict[str, tuple[int, int]] | None = None    # converted type -> (whole, all) in the benchmark half
    runnable: int | None = None              # how many of the whole ones are runnable; None where not recorded
    # the rows of "Whole but not runnable": procedure, what it runs, its kind, what is left in it. They are not saved.
    not_runnable: tuple[tuple[str, str, str, str], ...] = dataclasses.field(default=(), compare=False)
    # procedure -> Behind; one that is absent runs nothing left; None where not recorded
    behind: dict[str, Behind] | None = dataclasses.field(default_factory=dict)
    # the procedures with a blocker, in them or in what they run, refused with no ticket: the kind's ticket is another's
    unticketed: frozenset[str] = frozenset()


@dataclasses.dataclass(frozen=True)
class TicketRow:
    ticket: str
    procedures: int       # procedures it stops
    only: int             # procedures it is the only remaining ticket for
    gains: int | None     # procedures finishing it alone would make runnable; None where not recorded


@dataclasses.dataclass(frozen=True)
class Summary:
    procedures: int
    root_blockers: int
    at_most_1: int
    at_most_3: int
    whole: int
    ceiling: int
    by_ticket: list[TicketRow]
    by_kind: list[tuple[str, tuple[str, ...], int, int]]       # kind, tickets, procedures it stops, procedures it alone stops
    runnable: int | None


def tickets_of(kind: str, tickets: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    return tickets.get(kind) or (NO_TICKET,)


def ticket_order(ticket: str) -> tuple[bool, int]:
    return (ticket == NO_TICKET, 0 if ticket == NO_TICKET else int(ticket.removeprefix("#")))


def needs_of(m: Measurement) -> list[tuple[frozenset[str], bool]]:
    """For each procedure, the tickets of every kind left in it and in what it runs, and whether it is never gained: no set
    of tickets makes it runnable."""
    found = []
    for name, own in m.blockers.items():
        behind = (m.behind or {}).get(name, Behind())
        kinds = own | behind.kinds
        needs = frozenset(t for kind in kinds for t in tickets_of(kind, m.tickets))
        found.append((needs, behind.held_out or name in m.unticketed or bool(kinds & FOR_GOOD) or NO_TICKET in needs))
    return found


def gainable_of(needs: list[tuple[frozenset[str], bool]]) -> collections.Counter[frozenset[str]]:
    """How many procedures need exactly each set of tickets, of those some set of tickets can gain."""
    return collections.Counter(tickets for tickets, never in needs if not never)


def best_pair(m: Measurement) -> str:
    if m.behind is None:
        return "best pair: not recorded"
    every = needs_of(m)
    gainable = gainable_of(every)
    open_tickets = sorted({t for needs, _ in every for t in needs} - {NO_TICKET}, key=ticket_order)
    pairs = [(gainable[frozenset({a})] + gainable[frozenset({b})] + gainable[frozenset({a, b})], gainable[frozenset({a, b})],
              a, b) for a, b in itertools.combinations(open_tickets, 2)]
    # the first of the equals has the lower numbers
    gain, both, a, b = max(pairs, key=lambda pair: pair[:2], default=(0, 0, "", ""))
    if not gain:
        return "best pair: none, no two tickets would make a procedure runnable"
    return (f"best pair: {a} and {b} would make {gain} procedures runnable, {both} of them needing both "
            f"({sum(pair[0] == gain for pair in pairs)} pairs make {gain})")


def summarise(m: Measurement) -> Summary:
    blockers = m.blockers
    per_kind: dict[str, list[int]] = collections.defaultdict(lambda: [0, 0])
    for kinds in blockers.values():
        for kind in kinds:
            per_kind[kind][0] += 1
            per_kind[kind][1] += len(kinds) == 1
    stopped: dict[str, int] = collections.Counter()
    only: dict[str, int] = collections.Counter()
    for kinds in blockers.values():
        waiting = {t for kind in kinds for t in tickets_of(kind, m.tickets)}
        for t in waiting:
            stopped[t] += 1
        if len(waiting) == 1:
            only[next(iter(waiting))] += 1
    every = needs_of(m)
    gainable = gainable_of(every)
    rows = sorted((TicketRow(t, stopped[t], only[t], None if m.behind is None else gainable[frozenset({t})])
                   for t in {t for needs, _ in every for t in needs}),
                  key=lambda r: (-(r.gains or 0), -r.only, -r.procedures, ticket_order(r.ticket)))
    kinds = sorted(((k, tickets_of(k, m.tickets), n, s) for k, (n, s) in per_kind.items()), key=lambda r: (-r[2], r[0]))
    return Summary(
        procedures=len(blockers), root_blockers=sum(len(k) for k in blockers.values()),
        at_most_1=sum(len(k) <= 1 for k in blockers.values()), at_most_3=sum(len(k) <= 3 for k in blockers.values()),
        whole=sum(not k for k in blockers.values()), ceiling=sum(not (k & FOR_GOOD) for k in blockers.values()),
        by_ticket=rows, by_kind=kinds, runnable=m.runnable)


def headline(s: Summary) -> list[str]:
    return [f"procedures and triggers measured: {s.procedures}",
            f"root blockers remaining: {s.root_blockers}",
            f"procedures with at most 1 left: {s.at_most_1}; at most 3 left: {s.at_most_3}",
            f"whole: {s.whole} of {s.procedures} (ceiling {s.ceiling}: the rest hold dynamic SQL or a schema change, or only configure the server)",
            "runnable: not recorded" if s.runnable is None else
            f"runnable: {s.runnable} of the {s.whole} whole (everything it runs is whole too)"]


def benchmark_whole(whole: dict[str, bool], members) -> dict[str, tuple[int, int]]:
    """How many artefacts of each converted type in the benchmark half generate whole, of how many there are. Every one of them
    has to have been generated: one that was not is an error, never counted as not whole."""
    found = {membership.name_of(members.entry_of(identity)).casefold(): is_whole for identity, is_whole in whole.items()}
    expected = [e for e in members.entries if e["set"] == membership.BENCHMARK and e["type"] in CONVERTED_TYPES]
    missing = sum(membership.name_of(e).casefold() not in found for e in expected)
    if missing:
        raise MeasurementError(f"{missing} artefact(s) of the benchmark half were not generated")
    return {t: (sum(found[membership.name_of(e).casefold()] for e in expected if e["type"] == t),
                sum(e["type"] == t for e in expected)) for t in CONVERTED_TYPES}


def proxy_lines(benchmark: dict[str, tuple[int, int]]) -> list[str]:
    return ["Benchmark half: whole artefacts by converted type (the early proxy for #73; counts only)", "",
            "| type | whole | of |", "|---|---|---|",
            *[f"| {t} | {benchmark[t][0]} | {benchmark[t][1]} |" for t in CONVERTED_TYPES if t in benchmark],
            f"| all converted types | {sum(w for w, _ in benchmark.values())} | {sum(n for _, n in benchmark.values())} |"]


def report(m: Measurement, *, full: bool = False) -> str:
    s = summarise(m)
    banner = [] if m.scope == "development" else [membership.RELEASE_REVIEW_BANNER, ""]
    proxy = [] if m.benchmark is None else ["", *proxy_lines(m.benchmark)]
    lines = [*banner, *headline(s), f"measured: {MEASURED[m.scope]}", *proxy, "", CAVEAT, "", "By waiting ticket", "",
             "| ticket | procedures it stops | only remaining ticket for | would make runnable |", "|---|---|---|---|"]
    lines += [f"| {r.ticket} | {r.procedures} | {r.only} | {'not recorded' if r.gains is None else r.gains} |"
              for r in s.by_ticket]
    lines += ["", "the blocker lists are lower bounds (clearing one blocker can reveal another behind it), so each count of "
              "procedures gained is the most that finishing can give", "", best_pair(m)]
    if m.not_runnable:
        lines += ["", "Whole but not runnable", "", "| procedure | it runs | kind | left in it |", "|---|---|---|---|"]
        lines += [f"| {p} | {run} | {kind} | {left} |" for p, run, kind, left in m.not_runnable]
    if full:
        lines += ["", "By kind of construct", "",
                  "| blocker kind | waiting ticket | procedures it stops | procedures it alone stops |", "|---|---|---|---|"]
        lines += [f"| {k} | {', '.join(t)} | {n} | {only} |" for k, t, n, only in s.by_kind]
        lines += ["", "By procedure", "", "| procedure | distinct blockers | blockers |", "|---|---|---|"]
        for name, kinds in sorted(m.blockers.items(), key=lambda kv: (len(kv[1]), kv[0])):
            lines.append(f"| {name} | {len(kinds)} | {', '.join(sorted(kinds))} |")
    return "\n".join(lines) + "\n"


def on_the_basis_of(before: Measurement, scope: str, members) -> Measurement:
    """An earlier measurement as one of the same artefacts as a measurement of `scope`. One of the whole corpus can be cut to any
    scope; otherwise the two have to be of the same one."""
    if before.scope == scope:
        return before
    if before.scope != "all":
        raise MeasurementError(f"the two measurements are of different artefacts: {before.scope} and {scope}")
    kept = {p: k for p, k in before.blockers.items() if members.within(p, scope)}
    return Measurement(kept, before.tickets, scope, behind=None)      # what a procedure runs depends on the scope


def compare(before: Measurement, after: Measurement) -> str:
    if before.scope != after.scope:
        raise MeasurementError(f"the two measurements are of different artefacts: {before.scope} and {after.scope}")
    a, b = summarise(before), summarise(after)
    pairs = [("root blockers remaining", a.root_blockers, b.root_blockers),
             ("procedures with at most 1 left", a.at_most_1, b.at_most_1),
             ("procedures with at most 3 left", a.at_most_3, b.at_most_3), ("whole", a.whole, b.whole),
             ("runnable", *("not recorded" if n is None else n for n in (a.runnable, b.runnable)))]
    return "\n".join(f"{name}: {x} -> {y}" for name, x, y in pairs) + "\n"


# ---------------------------------------------------------------- measuring the corpus

def blockers_of(artefact, generated) -> set[str]:
    """The kinds of construct that stop one generated artefact: each manual item's own node, and every kind with no generation
    beneath the statement it replaced. A node of a kind the generator handles that is refused only because a scope barrier made
    its scope uncertain is the barrier's cascade, not a blocker of its own."""
    sys.path[:0] = [str(ROOT / "engine" / "src")]
    from migrt.targets.pyspark import generator, untranslatable

    handled = generator.handled_kinds()
    nodes = {n.id: n for n in artefact.nodes()}
    kinds: set[str] = set()
    for item in generated.manual_items:
        node, replaced = nodes[item.node], nodes[item.replaces]
        if node.attrs.get("configures_server"):        # one decision covers all of it: nothing beneath is waited for
            kinds.add(untranslatable.SERVER_CONFIGURATION)
            continue
        if not ("scope_may_be_stale" in node.attrs and node.kind in handled):
            kinds.add(untranslatable.label(node))
        kinds |= {untranslatable.label(n) for n in replaced.walk() if n.kind not in handled
                  and untranslatable.label(n) != untranslatable.label(node)}
    return kinds


def extract_corpus():
    """The three corpus databases from the sandbox SQL Server, with the sample's batch scripts from their folder."""
    sys.path[:0] = [str(ROOT / "engine" / "src")]
    from migrt.sources.sqlserver import extractor, folders

    address = extractor.ServerAddress(os.environ.get("MSSQL_HOST", "sqlserver"), 1433, "migration_extractor",
                                      os.environ["MIGRT_EXTRACTOR_PASSWORD"])
    return extractor.extract(address, DATABASES, folder_inputs=(folders.FolderInput(BATCHES, BATCH_DATABASE),))


def measure(snapshot, project: bool = True, scope: str = "development", members=None) -> Measurement:
    """Generate every procedure and trigger of a corpus snapshot that is in `scope`, as the engine does, and list what stops each.
    With `project`, each one is generated with the others that a run generates, so a view or a function it reads or calls is an
    import: the project holds every artefact, but nothing outside `scope` is generated. A measurement of the development corpus
    also generates every converted artefact of its benchmark half, and counts the whole ones (the snapshot needs the batch
    scripts: `extract_corpus`). Whatever a whole procedure or trigger runs is generated too, to say whether it is runnable;
    in the development scope a held-out artefact is never generated, and what it runs is never followed."""
    members = members or membership.Membership.load()
    sys.path[:0] = [str(ROOT / "engine" / "src"), str(ROOT / "engine" / "tests")]
    from generation_helpers import names_for         # the recorded name rules for a snapshot, with no control database

    from migrt import engine
    from migrt.core import run_plan
    from migrt.core.catalog import CatalogReader
    from migrt.core.differences import Catalogue
    from migrt.sources.sqlserver import differences as source_differences, lowering, names, statement_effects
    from migrt.targets.pyspark import differences as target_differences, generator, untranslatable

    reader = CatalogReader(snapshot, names.resolve)
    catalogue = Catalogue(source_differences.half(), target_differences.half())
    in_project = {o.identity: o.kind for o in snapshot.objects if o.kind in engine.GENERATED_KINDS
                  and reader.value(o.identity, "extractable")} if project else {}
    def withheld(identity: str) -> bool:
        held = members.held_out(identity)       # one the manifest does not know raises, in every scope
        return held and scope == "development"

    closing = engine.closing_calls(snapshot, in_project)

    @functools.cache
    def build(identity: str):
        with members.withheld(identity):
            artefact = lowering.lower_source_with_tree(reader, identity)[0]
            dependencies = generator.Dependencies(
                kinds={dep: reader.kind_of(dep) for dep in artefact.dependencies if snapshot.has(dep)},
                generated={i for i, k in in_project.items() if k in engine.CALLABLE_KINDS and i != identity},
                closing=closing.get(identity, frozenset()))
            return artefact, generator.generate(
                artefact, snapshot.id, "0.0.0", catalogue, names_for(snapshot, {identity: snapshot.get(identity).kind}),
                dependencies, statement_effects.effect)

    @functools.cache
    def examine(identity: str) -> tuple[frozenset[str], frozenset[str]]:
        """What is left in one artefact, and what it runs directly."""
        if reader.kind_of(identity).startswith("clr_"):
            return frozenset({"clr_code"}), frozenset()
        if not reader.value(identity, "extractable"):
            return frozenset({"unreadable_text"}), frozenset()
        artefact, generated = build(identity)
        record_waits(identity, artefact, generated)
        with members.withheld(identity):
            return (frozenset(blockers_of(artefact, generated)),
                    run_plan.runs_directly(reader, identity, artefact.dependencies,
                                           may_read=lambda view: not withheld(view)))

    def record_waits(identity: str, artefact, generated) -> None:
        handled = generator.handled_kinds()
        nodes = {n.id: n for n in artefact.nodes()}
        for item in generated.manual_items:
            node = nodes[item.node]
            waits[untranslatable.label(node)] |= set(item.waits_for)
            cascade = "scope_may_be_stale" in node.attrs and node.kind in handled         # as `blockers_of` leaves it out
            if not cascade and not item.waits_for and not untranslatable.waits_for_kind(node.kind, handled):
                unticketed.add(identity)

    artefacts = sorted((o for o in snapshot.objects if o.kind in engine.GENERATED_KINDS), key=lambda o: o.identity)
    blockers: dict[str, frozenset[str]] = {}
    waits: dict[str, set[str]] = collections.defaultdict(set)
    unticketed: set[str] = set()             # artefacts with a blocker refused with no ticket
    whole: dict[str, bool] = {}
    for o in artefacts:
        measured = o.kind in ("procedure", "trigger") and members.within(o.identity, scope)
        proxied = scope == "development" and members.set_of(o.identity) == membership.BENCHMARK
        if not measured and not proxied:
            continue
        if o.kind != "query_batch" and not reader.value(o.identity, "extractable"):
            if proxied:
                whole[o.identity] = False           # it is manual work, so it is not whole
            continue
        artefact, generated = build(o.identity)
        if proxied:
            whole[o.identity] = not generated.manual_items
        if not measured:
            continue
        found = blockers_of(artefact, generated)
        blockers[o.identity] = frozenset(found)
        record_waits(o.identity, artefact, generated)
    runnable = 0
    behind: dict[str, Behind] = {}
    not_runnable: list[tuple[str, str, str, str]] = []
    never: set[str] = set()                  # procedures that run, or are, an artefact with such a blocker
    for name, kinds in blockers.items():
        run = sorted(run_plan.everything_run(name, lambda i: () if withheld(i) else examine(i)[1]))
        seen = [i for i in run if not withheld(i)]
        rows = [(name, i, reader.kind_of(i), ", ".join(sorted(examine(i)[0]))) for i in seen if examine(i)[0]]
        held = len(seen) < len(run)
        left = frozenset(k for i in seen for k in examine(i)[0])
        if unticketed & {name, *seen}:
            never.add(name)
        if left or held:
            behind[name] = Behind(left, held)
        if kinds:
            continue
        if held:
            rows.append((name, "blocked by a held-out dependency", "", ""))
        runnable += not rows
        not_runnable += rows
    handled = generator.handled_kinds()
    tickets: dict[str, tuple[str, ...]] = {}
    for kind in {k for kinds in [*blockers.values(), *(b.kinds for b in behind.values())] for k in kinds}:
        known = set(waits.get(kind, ())) or set(untranslatable.waits_for_kind(kind, handled))
        tickets[kind] = tuple(sorted(known)) or (NO_TICKET,)
    return Measurement(blockers, tickets, scope, benchmark_whole(whole, members) if scope == "development" else None,
                       runnable, tuple(not_runnable), behind, frozenset(never))


def to_json(m: Measurement) -> str:
    return json.dumps({"blockers": {p: sorted(k) for p, k in sorted(m.blockers.items())},
                       "tickets": {k: list(t) for k, t in sorted(m.tickets.items())},
                       "scope": m.scope, "benchmark": m.benchmark, "runnable": m.runnable,
                       "unticketed": sorted(m.unticketed),
                       "behind": None if m.behind is None else
                       {p: {"kinds": sorted(b.kinds), "held_out": b.held_out} for p, b in m.behind.items()}},
                      indent=1, sort_keys=True)


def from_json(text: str) -> Measurement:
    data = json.loads(text)
    benchmark = data.get("benchmark")
    behind = data.get("behind")
    return Measurement({p: frozenset(k) for p, k in data["blockers"].items()}, {k: tuple(t) for k, t in data["tickets"].items()},
                       data.get("scope", "all"),        # a file that does not say was written when everything was measured
                       None if benchmark is None else {t: (v[0], v[1]) for t, v in benchmark.items()},
                       data.get("runnable"),
                       behind=None if behind is None else
                       {p: Behind(frozenset(b["kinds"]), b["held_out"]) for p, b in behind.items()},
                       unticketed=frozenset(data.get("unticketed", ())))


def arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("--full", action="store_true", help="also print the tables by kind and by procedure")
    parser.add_argument("--alone", action="store_true", help="generate each artefact by itself, not with the project it belongs to")
    parser.add_argument("--json", type=pathlib.Path, help="write the measurement here")
    parser.add_argument("--compare", type=pathlib.Path, help="print the headline numbers against an earlier --json file")
    parser.add_argument("--release-review", choices=membership.RELEASE_REVIEW_SCOPES,
                        help="release reviewers only: measure the release hold-out, or the whole corpus")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = arguments(argv)
    members = membership.Membership.load()
    measured = measure(extract_corpus(), project=not args.alone, scope=args.release_review or "development", members=members)
    if args.json:
        args.json.write_text(to_json(measured) + "\n", encoding="utf-8")
    print(report(measured, full=args.full), end="")
    if args.compare:
        earlier = on_the_basis_of(from_json(args.compare.read_text(encoding="utf-8")), measured.scope, members)
        print("\nAgainst " + str(args.compare) + "\n\n" + compare(earlier, measured), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
