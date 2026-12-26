"""The order of layers (spec "The testing module"): cheapest first, stopping at the first failure.

Before them, an artefact without manual work that cannot run in the sandbox, or that runs something not "Reconciled",
gets that outcome, and no runner is opened; a failed code check comes before the second, as the artefact's own
failure. The exception: where every dependency that blocks has passed every built
layer, the artefact is run for information, which the "Blocked by a dependency" verdict records and which counts for
nothing.

1. Code checks: the target's, already run on the generated file; the verdict records their result.
2. Static check: the generated code runs on empty tables built from the catalog; an error there, unless the original
   raises the same one, shows the code is broken. Its result's columns are compared with the original's described shape (names exactly, types through the mapping).
3. Expression checks: not built.
4. End-to-end reconciliation on the visible seeds: each input generated blind, run on both sides, compared.
5. The same on the hold-out seeds.
6. Mutation testing: not built.

Statement tracing, which layer 4 carries in full, is not built either; the verdict notes it. Each side is a runner that
executes and observes, and compares nothing. A runner is opened only when a layer needs it, and closed whatever happens.
"""
from __future__ import annotations

import dataclasses
import hashlib
from typing import Callable, Protocol

from . import comparison, generator, verdict
from .inputs import CatalogSlice, ParameterSpec, TestInput, empty_input
from .observation import Column, Observation, ResultSet

LAYER_NAMES = {1: "code checks", 2: "static check", 3: "expression checks", 4: "reconciliation on visible seeds",
               5: "reconciliation on hold-out seeds", 6: "mutation testing"}
NOT_BUILT = {3: ("#56",), 6: ("#57",)}       # the layers not built yet, and what builds each
NOT_BUILT_NOTES = (
    {"text": "Statement tracing is not built: layers 4 and 5 compare end to end only, and the static check does not "
             "record which statements were reached.", "waits_for": ["#55"]},
    {"text": "Comparison does not compare messages, row counts, row order, the return value, an "
             "error's state or any errors after the first yet, applies no tolerance or exclusion, and shows a row that "
             "differs in one value as one missing and one extra row.",
     "waits_for": ["#54"]},
    {"text": "Expected observations are captured once per input within the verification; storing them in the run "
             "catalog is not built.", "waits_for": ["#67"]},
    {"text": "The hold-out seeds are drawn from the snapshot and the artefact, so a later verdict of the same artefact "
             "draws the same ones; retiring them after a failure and drawing fresh ones is not built.",
     "waits_for": ["#67"]},
)
GENERATOR_WAITS_FOR = ("#53",)
ERROR_ONLY = {"text": "The original raised an error that it carries on after, where the generated code stops: only the "
                      "error was compared, not the result sets or the tables after it."}
OUTPUTS_NOT_COMPARED = {"text": "The original raised an error, so the output parameters of that input were not "
                                "compared."}
UNCOUNTED = {"text": "The original raised an error. The server counts no rows for a failed statement, so what the client "
                     "read for it was not checked against the server."}


class NotReconcilableLocally(Exception):
    """A side cannot run in the sandbox, with the reason; no remote tier is given. `waits_for` is what would build it."""

    def __init__(self, reason: str, waits_for: tuple[str, ...] = ()):
        super().__init__(reason)
        self.waits_for = waits_for


class ClientDisagrees(Exception):
    """The source's client and the server's own count of rows disagree: a defect in the testing module."""


class NotBuilt(Exception):
    """Something the testing module needs for this artefact is not built yet: the verdict is "Not reconciled", and says
    what it waits for."""

    def __init__(self, reason: str, waits_for: tuple[str, ...]):
        super().__init__(reason)
        self.reason, self.waits_for = reason, waits_for


class SourceRunner(Protocol):
    where: str
    environment: dict                                # the versions this side runs on, by component; None if not known

    def accept(self, table: str, rows: list[dict]) -> list[set[str]]: ...

    def observe(self, test_input: TestInput) -> Observation: ...

    def close(self) -> None: ...


class TargetRunner(Protocol):
    where: str
    environment: dict

    def observe(self, test_input: TestInput) -> Observation: ...

    def close(self) -> None: ...


@dataclasses.dataclass(frozen=True)
class Subject:
    """What the testing module is told of one artefact: the code checks' result and manual items of its generated
    file, its original's described shape (None where it could not be described), and its catalog slice."""
    artefact: str
    snapshot: str                                    # the catalog snapshot the slice and the original came from
    layer1_passed: bool
    layer1_failures: tuple[str, ...]
    manual_items: tuple[str, ...]
    shape: tuple[Column, ...] | None
    tables: CatalogSlice
    procedure: bool = False                          # only its first result set has a described shape
    carries_on: frozenset[int] = frozenset()         # errors the original carries on after and the conversion stops at
    unchecked: tuple[dict, ...] = ()                 # notes on what no layer checks about this artefact
    cannot_run: NotReconcilableLocally | None = None    # known before anything runs
    # What it runs and must wait for: identity -> the outcome told for it, None where there is no verdict.
    dependencies: dict[str, str | None] = dataclasses.field(default_factory=dict)
    waiting: tuple[dict, ...] = ()                   # what is not built for those to have a verdict, said where it blocks
    parameters: tuple[ParameterSpec, ...] = ()       # a procedure's, in the order declared
    layers_passed: frozenset[str] = frozenset()      # the dependencies whose verdicts pass every built layer

    @property
    def blocking(self) -> list[str]:
        """What it waits for, each with what is known of it."""
        return [f"{d} has no verdict of this snapshot and test definition" if outcome is None
                else f'{d} has the verdict "{outcome}"'
                for d, outcome in sorted(self.dependencies.items()) if outcome != verdict.RECONCILED]

    @property
    def will_run(self) -> bool:
        """Whether anything runs: nothing blocks, or all that blocks passed every built layer (for information)."""
        blocked = {d for d, outcome in self.dependencies.items() if outcome != verdict.RECONCILED}
        return (self.layer1_passed and not self.manual_items and self.cannot_run is None
                and blocked <= self.layers_passed)


@dataclasses.dataclass(frozen=True)
class Seeds:
    visible: tuple[int, ...]
    holdout: tuple[int, ...]

    @staticmethod
    def recorded(found: verdict.Verdict) -> "Seeds":
        """The seeds a verdict was reached with, from its own record: what running it again uses."""
        return Seeds(tuple(found.seeds["visible"]), tuple(found.seeds["holdout"]))


def seeds_for(key: str, visible: int = verdict.VISIBLE_SEEDS, holdout: int = verdict.HOLDOUT_SEEDS) -> Seeds:
    """The seeds of one verification, drawn from its key (snapshot and artefact) so that a run is reproducible. The
    hold-out ones are never shown to anything that can change the conversion."""
    def draw(role: str, i: int) -> int:
        return int(hashlib.sha256(f"{key}:{role}:{i}".encode("utf-8")).hexdigest()[:12], 16)

    return Seeds(tuple(draw("visible", i) for i in range(visible)), tuple(draw("holdout", i) for i in range(holdout)))


class _Stop(Exception):
    def __init__(self, outcome: str, reason: str, evidence: dict | None = None):
        self.outcome, self.reason, self.evidence = outcome, reason, evidence


def verify(subject: Subject, *, open_source: Callable[[], SourceRunner], open_target: Callable[[], TargetRunner],
           same_type: comparison.SameType, seeds: Seeds, catalogue_versions: dict) -> verdict.Verdict:
    defined = verdict.definition(catalogue_versions)
    statuses: dict[int, str] = {n: verdict.NOT_RUN for n in LAYER_NAMES}
    layer_notes: dict[int, list[dict]] = {n: [] for n in LAYER_NAMES}
    notes: list[dict] = []
    inputs: list[dict] = []
    ran_on: dict[str, str] = {}
    opened: list = []

    def build(outcome: str, reason: str, evidence: dict | None = None) -> verdict.Verdict:
        if opened:                                   # something ran: say what the layers that ran do not cover yet
            notes.extend(n for n in (*NOT_BUILT_NOTES, *subject.unchecked) if n not in notes)
        layers = tuple(verdict.Layer(n, name, statuses[n], tuple(layer_notes[n]), NOT_BUILT.get(n, ()))
                       for n, name in LAYER_NAMES.items())
        environment = {k: v for made in opened for k, v in sorted(made.environment.items())}
        return verdict.Verdict(subject.artefact, subject.snapshot, outcome, reason, layers, verdict.fingerprint(defined),
                               defined, {"visible": seeds.visible, "holdout": seeds.holdout}, ran_on, evidence,
                               tuple(notes), subject.manual_items, tuple(inputs), environment, subject.dependencies)

    def runner(open_it: Callable, side: str):
        made = open_it()
        opened.append(made)
        ran_on[side] = made.where
        return made

    statuses[1] = verdict.PASSED if subject.layer1_passed else verdict.LAYER_FAILED
    failed_checks = None if subject.layer1_passed else {"layer": 1, "failures": list(subject.layer1_failures)}
    if not subject.manual_items and subject.cannot_run is not None:    # no repair would let it run here
        reason = str(subject.cannot_run)
        notes.append({"text": reason, "waits_for": list(subject.cannot_run.waits_for)})
        return build(verdict.NOT_RECONCILABLE_LOCALLY, reason, failed_checks)
    if not subject.layer1_passed:    # its own defect, whatever it also waits for
        return build(verdict.FAILED, "Layer 1, the code checks, failed.", failed_checks)
    if not subject.manual_items and (blocking := subject.blocking):
        notes.extend(subject.waiting)
        reason = "What it runs has not all reached \"Reconciled\": " + "; ".join(blocking) + "."
        if not subject.will_run:
            return build(verdict.BLOCKED_BY_DEPENDENCY, reason)
        run = verify(dataclasses.replace(subject, dependencies={}), open_source=open_source, open_target=open_target,
                     same_type=same_type, seeds=seeds, catalogue_versions=catalogue_versions)
        blocked = build(verdict.BLOCKED_BY_DEPENDENCY,
                        f"{reason} A run was tried for information only, which counts for nothing: {run.reason}")
        information = {"outcome": run.outcome, "reason": run.reason,
                       "layers": [layer.to_json() for layer in run.layers], "notes": list(run.notes),
                       "evidence": run.evidence, "inputs": list(run.inputs)}
        return dataclasses.replace(blocked, information=information, ran_on=run.ran_on, environment=run.environment)
    if subject.manual_items:
        return build(verdict.NOT_TESTABLE, "The generated code holds manual work, so it cannot be reconciled: there is "
                                           "no partial reconciliation.")
    sources: list[SourceRunner] = []

    def original() -> SourceRunner:
        if not sources:
            sources.append(runner(open_source, "source"))
        return sources[0]

    try:
        target = runner(open_target, "target")
        _static_check(subject, target, original, same_type, statuses, layer_notes)
        statuses[3] = verdict.NOT_BUILT
        source = original()
        for layer, role, chosen in ((4, "visible", seeds.visible), (5, "holdout", seeds.holdout)):
            _reconcile(subject, layer, role, chosen, source, target, same_type, statuses, notes, inputs)
        statuses[6] = verdict.NOT_BUILT
    except _Stop as stop:
        return build(stop.outcome, stop.reason, stop.evidence)
    except NotReconcilableLocally as cannot:
        return build(verdict.NOT_RECONCILABLE_LOCALLY, str(cannot))
    except NotBuilt as unbuilt:
        notes.append({"text": unbuilt.reason, "waits_for": list(unbuilt.waits_for)})
        return build(verdict.NOT_RECONCILED, unbuilt.reason)
    finally:
        for made in opened:
            made.close()
    unchecked = (", and the result sets and tables after an error the original carried on from"
                 if ERROR_ONLY in notes else "")
    return build(verdict.NOT_RECONCILED, "Every layer that is built passed, but layers 3 (expression checks) and 6 "
                                         "(mutation testing) are not built, and without them no verdict is Reconciled. "
                                         "Not checked: return value, row counts, row order, messages, errors after the first"
                                         f"{unchecked}.")


def _static_check(subject: Subject, target: TargetRunner, original: Callable[[], SourceRunner],
                  same_type: comparison.SameType, statuses: dict, layer_notes: dict) -> None:
    empty = empty_input(subject.tables)
    if subject.parameters:
        given = _generate(CatalogSlice(()), 0, role="static", accept=lambda table, rows: [set() for _ in rows],
                          parameters=subject.parameters, case=1)      # parameters with a default are left to it
        empty = dataclasses.replace(empty, arguments=given.input.arguments)
    seen = target.observe(empty)
    if seen.error is not None:
        # An error the original procedure raises on the same empty tables is not the generated code being broken.
        expected = _observe_original(original(), empty).error if subject.procedure else None
        if expected is None or (expected.number, expected.severity) != (seen.error.number, seen.error.severity):
            statuses[2] = verdict.LAYER_FAILED
            raise _Stop(verdict.FAILED, "Layer 2, the static check, failed: the generated code raised an error on empty "
                                        "tables.", {"layer": 2, "text": seen.error.text})
        layer_notes[2].append({"text": f"The original raises error {expected.number} on empty tables too."})
    if subject.shape is None:
        layer_notes[2].append({"text": "The original's result shape could not be described, so the static check did "
                                       "not compare the output shape."})
    elif subject.procedure and not (subject.shape and seen.result_sets):
        layer_notes[2].append({"text": "The original has no described result columns, or the generated code gave no "
                                       "result set on empty tables, so the static check did not compare the output "
                                       "shape."})
    else:
        first = seen.result_sets[:1] if subject.procedure else seen.result_sets
        if len(first) < len(seen.result_sets):
            layer_notes[2].append({"text": "Only the first result set has a described shape, so the static check compared "
                                           "the shape of the first result set and no later one."})
        described = Observation(result_sets=(ResultSet(subject.shape, ()),))
        columns_only = Observation(result_sets=tuple(ResultSet(r.columns, ()) for r in first))
        differences = comparison.compare(described, columns_only, same_type=same_type)
        if differences:
            statuses[2] = verdict.LAYER_FAILED
            raise _Stop(verdict.FAILED, "Layer 2, the static check, failed: the output shape differs from the "
                                        "original's.",
                        {"layer": 2, "differences": [d.to_json() for d in differences]})
    statuses[2] = verdict.PASSED


def _generate(tables: CatalogSlice, seed: int, **options) -> generator.Generated:
    try:
        return generator.generate(tables, seed, **options)
    except generator.CannotGenerate as cannot:
        raise NotBuilt(f"The test-data generator cannot make the input: {cannot}", GENERATOR_WAITS_FOR) from None


def _observe_original(source: SourceRunner, test_input: TestInput) -> Observation:
    try:
        return source.observe(test_input)
    except ClientDisagrees as defect:
        raise _Stop(verdict.BLOCKED_BY_DEFECT, f"The source's client disagrees with the server's own count of "
                                               f"rows: {defect}") from None


def _reconcile(subject: Subject, layer: int, role: str, chosen: tuple[int, ...], source: SourceRunner,
               target: TargetRunner, same_type: comparison.SameType, statuses: dict, notes: list[dict],
               inputs: list[dict]) -> None:
    for case, seed in enumerate(chosen):
        made = _generate(subject.tables, seed, role=role, accept=source.accept, parameters=subject.parameters, case=case)
        for note in made.notes:
            if note not in notes:
                notes.append(note)
        inputs.append({"seed": seed, "role": role,
                       "sha256": hashlib.sha256(made.input.to_json().encode("utf-8")).hexdigest()})
        expected = _observe_original(source, made.input)
        actual = target.observe(made.input)
        if subject.procedure and expected.error is not None and UNCOUNTED not in notes:
            notes.append(UNCOUNTED)
        if (expected.error is not None and OUTPUTS_NOT_COMPARED not in notes
                and any(p.output and p.name in made.input.arguments for p in subject.parameters)):
            notes.append(OUTPUTS_NOT_COMPARED)
        compared = (expected, actual)
        if expected.error is not None and expected.error.number in subject.carries_on:
            compared = tuple(dataclasses.replace(o, result_sets=(), after_state={}) for o in compared)
            if ERROR_ONLY not in notes:
                notes.append(ERROR_ONLY)
        differences = comparison.compare(*compared, same_type=same_type)
        if differences:
            statuses[layer] = verdict.LAYER_FAILED
            raise _Stop(verdict.FAILED, f"Layer {layer}, {LAYER_NAMES[layer]}, failed on seed {seed}.",
                        {"layer": layer, "seed": seed, "role": role, "dimension": comparison.leading(differences),
                         "differences": [d.to_json() for d in differences], "input": made.input.to_json(),
                         "expected": expected.to_json(), "actual": actual.to_json()})
    statuses[layer] = verdict.PASSED
