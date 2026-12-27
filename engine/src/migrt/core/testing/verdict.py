"""The verdict (glossary "Verdict"; spec "The testing module", Verdict outcomes and independence rule 9): a result for each
layer, one outcome, the evidence, and the fingerprint of the test definition it was reached under. Nobody changes a
verdict (ADR 0006); one whose fingerprint does not match the tool's pinned definition is invalid.

"Not reconciled" is also the outcome of a verdict in which nothing failed while a layer, or something a layer needs for
the artefact (a type the generator cannot draw, a table the sandbox cannot build yet), is not built: without every layer,
nothing can be "Reconciled", and the verdict says what each missing part waits for.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json

from . import comparison, generator

RECONCILED = "Reconciled"
FAILED = "Failed"
NOT_TESTABLE = "Not testable: contains manual work"
NOT_RECONCILABLE_LOCALLY = "Not reconcilable locally"
BLOCKED_BY_DEFECT = "Blocked by a testing-module defect"
BLOCKED_BY_DEPENDENCY = "Blocked by a dependency"
NOT_RECONCILED = "Not reconciled"

PASSED, LAYER_FAILED, NOT_RUN, NOT_BUILT = "passed", "failed", "not run", "not built"

# The default seed counts (spec "Reconciliation", Seeds), versioned through the fingerprint.
VISIBLE_SEEDS, HOLDOUT_SEEDS = 5, 3
AFFECTED_ROWS = (0, 1, 5)                    # how many rows a trigger's statement affects
# The tool's thresholds (spec "The testing module", Thresholds); the surviving-mutant threshold is calibrated later.
THRESHOLDS = {"statement_coverage": 0.95, "branch_coverage": 0.90, "surviving_mutants": None}


@dataclasses.dataclass(frozen=True)
class Layer:
    number: int
    name: str
    status: str
    notes: tuple[dict, ...] = ()               # what the layer could not do fully, each {"text", ...}
    waits_for: tuple[str, ...] = ()            # for a layer not built: what builds it

    def to_json(self) -> dict:
        return {"number": self.number, "name": self.name, "status": self.status, "notes": list(self.notes),
                "waits_for": list(self.waits_for)}

    @staticmethod
    def from_json(data: dict) -> "Layer":
        return Layer(data["number"], data["name"], data["status"], tuple(data["notes"]), tuple(data["waits_for"]))


@dataclasses.dataclass(frozen=True)
class Verdict:
    """A verdict is its own record: with the snapshot it was reached on, the seeds and the digest of each input they
    gave, it can be run again and must give the same inputs and the same verdict."""
    artefact: str
    snapshot: str                              # the catalog snapshot the slice and the original came from
    outcome: str
    reason: str
    layers: tuple[Layer, ...]
    fingerprint: str
    definition: dict
    seeds: dict                                # {"visible": (...), "holdout": (...)}: recorded here, not fingerprinted
    ran_on: dict
    evidence: dict | None = None
    notes: tuple[dict, ...] = ()               # degradations: listed with the verdict, each {"text", ...}
    manual_items: tuple[str, ...] = ()
    inputs: tuple[dict, ...] = ()              # each input run, in order: {"seed", "role", "sha256" of its document}
    # The versions it ran on, by component, as each runner reports its own side; None where a version is not known.
    # Not part of the test definition: an environment is where a verification ran, not what it checked.
    environment: dict = dataclasses.field(default_factory=dict)
    # What it was told about what the artefact runs: identity -> the supplied outcome that counted, else None.
    dependencies: dict[str, str | None] = dataclasses.field(default_factory=dict)
    # A run of an artefact that stays "Blocked by a dependency", which counts for nothing: "outcome", "reason", "layers",
    # "notes", "evidence" and "inputs". None where it was not run so.
    information: dict | None = None

    def to_json(self) -> str:
        return json.dumps({"artefact": self.artefact, "snapshot": self.snapshot, "outcome": self.outcome,
                           "reason": self.reason, "inputs": list(self.inputs),
                           "layers": [layer.to_json() for layer in self.layers], "fingerprint": self.fingerprint,
                           "definition": self.definition,
                           "seeds": {k: list(v) for k, v in self.seeds.items()}, "ran_on": self.ran_on,
                           "evidence": self.evidence, "notes": list(self.notes),
                           "manual_items": list(self.manual_items), "environment": self.environment,
                           "dependencies": self.dependencies, "information": self.information},
                          sort_keys=True, ensure_ascii=False, indent=2)

    @staticmethod
    def from_json(text: str) -> "Verdict":
        data = json.loads(text)
        return Verdict(data["artefact"], data["snapshot"], data["outcome"], data["reason"],
                       tuple(Layer.from_json(layer) for layer in data["layers"]), data["fingerprint"], data["definition"],
                       {role: tuple(values) for role, values in data["seeds"].items()}, data["ran_on"], data["evidence"],
                       tuple(data["notes"]), tuple(data["manual_items"]), tuple(data["inputs"]),
                       data.get("environment", {}), data.get("dependencies", {}),
                       data.get("information"))


def passes_built_layers(found: Verdict) -> bool:
    """Whether nothing built speaks against the artefact: it is "Reconciled", or every layer in the verdict, or in the run
    for information of a blocked one, is passed or not built, with nothing else keeping it from "Reconciled"."""
    outcome, statuses = found.outcome, [layer.status for layer in found.layers]
    if outcome == BLOCKED_BY_DEPENDENCY and found.information:
        outcome, statuses = found.information["outcome"], [layer["status"] for layer in found.information["layers"]]
    return found.outcome == RECONCILED or (outcome == NOT_RECONCILED
                                           and all(status in (PASSED, NOT_BUILT) for status in statuses))


# The rules that decide an outcome before anything runs: manual work, what cannot run locally, what is waited for, and what is
# run for information all the same.
DECIDED_BEFORE_RUNNING = 2


def definition(catalogue_versions: dict) -> dict:
    """The test definition (independence rule 9). What is not built yet is recorded as None or empty, so building it
    changes the fingerprint."""
    return {
        "generator": generator.VERSION,
        "rows_per_table": generator.ROWS,
        "affected_rows": list(AFFECTED_ROWS),
        "seed_counts": {"visible": VISIBLE_SEEDS, "holdout": HOLDOUT_SEEDS},
        "lesson_test_inputs": hashlib.sha256(b"[]").hexdigest(),
        "comparison_rules": comparison.VERSION,
        "decided_before_running": DECIDED_BEFORE_RUNNING,
        "tolerance_catalogue": dict(sorted(catalogue_versions.items())),
        "mutation_operators": None,
        "thresholds": THRESHOLDS,
        "domain_profiles": {},
        "business_rules": None,
        "invariants": [],
        "edge_case_pool": None,
        "tie_free_seed_counts": {"visible": 0, "holdout": 0},
        "solver": None,
    }


def fingerprint(defined: dict) -> str:
    return hashlib.sha256(json.dumps(defined, sort_keys=True).encode("utf-8")).hexdigest()


def pinned_fingerprint(catalogue_versions: dict) -> str:
    """The fingerprint of the definition this version of the tool pins."""
    return fingerprint(definition(catalogue_versions))


def is_valid(found: Verdict, catalogue_versions: dict) -> bool:
    return found.fingerprint == pinned_fingerprint(catalogue_versions)


# ---------------------------------------------------------------- running a verdict again

class RerunDefect(Exception):
    """A verdict run again in an identical environment reached another result: a defect in the testing module, since the
    same definition, seeds and versions must give the same verdict."""


@dataclasses.dataclass(frozen=True)
class Rerun:
    """How a verdict run again compares with its record: every version that differs, every one not known, whether the
    result changed, and a statement saying so in words."""
    differences: tuple[dict, ...]              # each {"component", "recorded", "current"}
    unknown: tuple[str, ...]                   # components with no known version on one side or both
    outcome_changed: bool
    statement: str

    @property
    def identical_environment(self) -> bool:
        return not self.differences and not self.unknown

    def to_json(self) -> dict:
        return {"differences": list(self.differences), "unknown": list(self.unknown),
                "outcome_changed": self.outcome_changed, "identical_environment": self.identical_environment,
                "statement": self.statement}


def environment_differences(recorded: dict, current: dict) -> tuple[tuple[dict, ...], tuple[str, ...]]:
    """The components whose versions differ, and those whose version is not known on one side or both."""
    differences, unknown = [], []
    for component in sorted(set(recorded) | set(current)):
        before, after = recorded.get(component), current.get(component)
        if before is None or after is None:
            unknown.append(component)
        elif before != after:
            differences.append({"component": component, "recorded": before, "current": after})
    return tuple(differences), tuple(unknown)


def _result(found: Verdict) -> tuple:
    return found.outcome, found.layers, found.inputs, found.evidence, found.information


def compare_rerun(record: Verdict, again: Verdict, environment: dict | None = None) -> Rerun:
    """Compare a verdict run again with its record. `environment` is the one the re-run ran in, by default the one its
    verdict records. Raises RerunDefect when the result changed although every version is known and the same."""
    differences, unknown = environment_differences(record.environment,
                                                   again.environment if environment is None else environment)
    changed = _result(record) != _result(again)
    named = "; ".join(f"{d['component']} {d['recorded']} -> {d['current']}" for d in differences)
    environment_text = (f"the environment differed: {named}" if differences else "the environment was the same")
    if unknown:
        environment_text += (f"; versions not known: {', '.join(unknown)}, so the environment cannot be called "
                             "identical")
    if changed and not differences and not unknown:
        raise RerunDefect(f"{record.artefact} run again in an identical environment reached another result "
                          f"({record.outcome}, layers {[l.status for l in record.layers]} -> {again.outcome}, layers "
                          f"{[l.status for l in again.layers]}): a defect in the testing module")
    if changed:
        statement = f"The result differs from the record ({record.outcome} -> {again.outcome}), and {environment_text}."
    else:
        statement = f"The same result as the record, and {environment_text}."
    return Rerun(differences, unknown, changed, statement)
