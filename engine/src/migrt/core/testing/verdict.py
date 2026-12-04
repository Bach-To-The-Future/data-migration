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
NOT_RECONCILED = "Not reconciled"

PASSED, LAYER_FAILED, NOT_RUN, NOT_BUILT = "passed", "failed", "not run", "not built"

# The default seed counts (spec "Reconciliation", Seeds), versioned through the fingerprint.
VISIBLE_SEEDS, HOLDOUT_SEEDS = 5, 3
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

    def to_json(self) -> str:
        return json.dumps({"artefact": self.artefact, "snapshot": self.snapshot, "outcome": self.outcome,
                           "reason": self.reason, "inputs": list(self.inputs),
                           "layers": [layer.to_json() for layer in self.layers], "fingerprint": self.fingerprint,
                           "definition": self.definition,
                           "seeds": {k: list(v) for k, v in self.seeds.items()}, "ran_on": self.ran_on,
                           "evidence": self.evidence, "notes": list(self.notes),
                           "manual_items": list(self.manual_items)}, sort_keys=True, ensure_ascii=False, indent=2)

    @staticmethod
    def from_json(text: str) -> "Verdict":
        data = json.loads(text)
        return Verdict(data["artefact"], data["snapshot"], data["outcome"], data["reason"],
                       tuple(Layer.from_json(layer) for layer in data["layers"]), data["fingerprint"], data["definition"],
                       {role: tuple(values) for role, values in data["seeds"].items()}, data["ran_on"], data["evidence"],
                       tuple(data["notes"]), tuple(data["manual_items"]), tuple(data["inputs"]))


def definition(catalogue_versions: dict) -> dict:
    """The test definition (independence rule 9). What is not built yet is recorded as None or empty, so building it
    changes the fingerprint."""
    return {
        "generator": generator.VERSION,
        "rows_per_table": generator.ROWS,
        "seed_counts": {"visible": VISIBLE_SEEDS, "holdout": HOLDOUT_SEEDS},
        "lesson_test_inputs": hashlib.sha256(b"[]").hexdigest(),
        "comparison_rules": comparison.VERSION,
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
