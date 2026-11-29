"""The release hold-out and the two halves of the development corpus (spec, "The release hold-out"; issue #38; ADR 0027).

THE SELECTION IS MADE ONCE. It was made from the corpus of issue #38 by the rule below and is kept in
`corpus/membership.json`. The manifest takes each artefact's set from that record, never from running the rule again, so a
corpus that grows cannot move an artefact that already has a set.

The rule, over the artefacts of the manifest, each named `database.name`:

- The release hold-out, from the public corpus: for each artefact type on its own, order the names by the SHA-256 of
  "release-hold-out", a line feed and the name, all case-folded, and take the first third, rounded to the nearest whole
  number.
- Everything else is the development corpus. For each artefact type on its own, order the names by the SHA-256 of
  "tuning-benchmark", a line feed and the name: the first half is the tuning half and the rest the benchmark half, so an odd
  one goes to the benchmark half.

Measurement tools and corpus-wide tests ask `Membership` which artefacts they may look at. An artefact the manifest does not
know is refused, never taken for a development one.

    python corpus/tools/membership.py select     the one selection: refuses if the record exists

Standard library only: it runs on the host and in the sandbox toolbox.
"""
from __future__ import annotations

import collections
import contextlib
import functools
import hashlib
import json
import pathlib
import re
import sys

CORPUS = pathlib.Path(__file__).resolve().parents[1]
RECORD = CORPUS / "membership.json"
MANIFEST = CORPUS / "manifest.json"

HOLD_OUT, TUNING, BENCHMARK = "release_hold_out", "tuning", "benchmark"
SETS = (BENCHMARK, HOLD_OUT, TUNING)
# What a tool may measure. Only release review uses anything but the first.
DEVELOPMENT, HOLD_OUT_SCOPE, ALL = "development", "hold-out", "all"
SCOPES = (DEVELOPMENT, HOLD_OUT_SCOPE, ALL)
RELEASE_REVIEW_SCOPES = (HOLD_OUT_SCOPE, ALL)
RELEASE_REVIEW_BANNER = ("RELEASE REVIEW: this output includes the release hold-out. It is for release reviewers only: do not "
                         "put it in a ticket, a pull request or a CI log.")
WITHHELD = "release hold-out"
MANIFEST_NOTE = ("Each artefact's set (release_hold_out, or the tuning or benchmark half of the development corpus) comes "
                 "from corpus/membership.json.")
ABOUT = ("The release hold-out and the two halves of the development corpus, selected once (issue #38, ADR 0027) by the rule "
         "in corpus/tools/membership.py. Do not edit, and do not run the selection again.")


# A held-out artefact is searched for in a text by its schema and name. By its bare name too only where that cannot be mistaken
# for a table or a column: the naming prefixes of routines, views and triggers, and names with an underscore.
DISTINCT_NAME = re.compile(r"^(usp|ufn|udf|usf|fn|tr[A-Z]|v[A-Z]|[iud]{1,3}[A-Z])|_")
WITHHELD_REPORT = ("This test failed, and its output names an artefact of the release hold-out, so all of it is withheld "
                   "(release review only). A failure there is fixed only once it is reproduced on a development artefact.")


class MembershipError(Exception):
    pass


def name_of(entry: dict) -> str:
    return f"{entry['database']}.{entry['name']}"


def _by_hash(label: str, names: list[str]) -> list[str]:
    return sorted(names, key=lambda n: hashlib.sha256(f"{label}\n{n}".casefold().encode("utf-8")).hexdigest())


def _by_type(entries: list[dict]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = collections.defaultdict(list)
    for e in entries:
        out[e["type"]].append(name_of(e))
    return out


def _distinct(entries: list[dict]) -> None:
    twice = [n for n, c in collections.Counter(name_of(e).casefold() for e in entries).items() if c > 1]
    if twice:
        raise MembershipError(f"{len(twice)} name(s) are used by two artefacts with the same name: a set is recorded by name")


def select(entries: list[dict]) -> dict[str, str]:
    """The rule: each artefact's set, by name."""
    _distinct(entries)
    chosen: dict[str, str] = {}
    for names in _by_type([e for e in entries if e["corpus"] == "public"]).values():
        for name in _by_hash("release-hold-out", names)[:(len(names) + 1) // 3]:
            chosen[name] = HOLD_OUT
    for names in _by_type([e for e in entries if name_of(e) not in chosen]).values():
        ordered = _by_hash("tuning-benchmark", names)
        for i, name in enumerate(ordered):
            chosen[name] = TUNING if i < len(ordered) // 2 else BENCHMARK
    return chosen


def select_once(entries: list[dict], path: pathlib.Path = RECORD) -> None:
    """Run the rule and keep what it chose. The selection is made once: an existing record is never overwritten."""
    chosen = select(entries)
    record = {"about": ABOUT, "sets": {s: sorted((n for n, found in chosen.items() if found == s), key=str.casefold)
                                       for s in SETS}}
    try:
        with path.open("x", encoding="utf-8", newline="\n") as out:
            out.write(json.dumps(record, indent=2, ensure_ascii=False) + "\n")
    except FileExistsError:
        raise MembershipError(f"{path.name} exists: the selection is made once") from None


def read_record(path: pathlib.Path = RECORD) -> dict[str, str]:
    sets = json.loads(path.read_text(encoding="utf-8"))["sets"]
    out = {name: s for s, names in sets.items() for name in names}
    if len(out) != sum(len(names) for names in sets.values()) or set(sets) != set(SETS):
        raise MembershipError(f"{path.name} does not give each artefact exactly one of {', '.join(SETS)}")
    return out


def assign(entries: list[dict], record: dict[str, str]) -> None:
    """Give each manifest entry its set from the record, which must hold exactly the corpus's artefacts."""
    names = {name_of(e) for e in entries}
    new, gone = names - record.keys(), record.keys() - names
    if new:
        raise MembershipError(f"{len(new)} artefact(s) are not in the record: the hold-out is enlarged, and the record "
                              "changed, only by an explicit decision (ADR 0027)")
    if gone:
        raise MembershipError(f"{len(gone)} artefact(s) in the record are no longer in the corpus")
    for e in entries:
        e["set"] = record[name_of(e)]


class Membership:
    """Which artefacts a tool or a test may look at, looked up by catalog identity: `database.schema.name`, or
    `batch:<file>` for a batch script."""

    def __init__(self, entries: list[dict]):
        self.entries = entries
        self._named = {name_of(e).casefold(): e for e in entries}
        self._batches = {e["name"].casefold(): e for e in entries if e["type"] == "batch"}

    @classmethod
    def load(cls, manifest: pathlib.Path = MANIFEST) -> Membership:
        return cls(json.loads(manifest.read_text(encoding="utf-8"))["artefacts"])

    def entry_of(self, identity: str) -> dict:
        if identity.startswith("batch:"):
            found = self._batches.get(pathlib.PurePosixPath(identity[len("batch:"):]).stem.casefold())
        else:
            found = self._named.get(identity.casefold())
        if found is None:
            raise MembershipError(f"{identity} is not in the manifest, so its set is unknown")
        return found

    def set_of(self, identity: str) -> str:
        return self.entry_of(identity)["set"]

    def held_out(self, identity: str) -> bool:
        return self.set_of(identity) == HOLD_OUT

    def within(self, identity: str, scope: str) -> bool:
        if scope not in SCOPES:
            raise MembershipError(f"unknown scope {scope!r}")
        return scope == ALL or self.held_out(identity) == (scope == HOLD_OUT_SCOPE)

    @functools.cached_property
    def _held_out_patterns(self) -> list[re.Pattern]:
        out = []
        for e in self.entries:
            if e["set"] != HOLD_OUT:
                continue
            schema, _, name = e["name"].rpartition(".")
            written = [rf"\[?{re.escape(schema)}\]?\.\[?{re.escape(name)}\]?"] if schema else []
            if len(name) >= 8 and DISTINCT_NAME.search(name):
                written.append(re.escape(name))
            out += [re.compile(rf"(?<![A-Za-z0-9_]){w}(?![A-Za-z0-9_])", re.IGNORECASE) for w in written]
        return out

    def mentions_held_out(self, text: str) -> bool:
        return any(p.search(text) for p in self._held_out_patterns)

    def withhold(self, report) -> None:
        """Take all the detail out of a failing test's report if any of it names a held-out artefact."""
        text = "\n".join([str(report.longrepr), *(content for _, content in report.sections)])
        if self.mentions_held_out(text):
            report.longrepr, report.sections = WITHHELD_REPORT, []

    def shown(self, found: dict) -> dict:
        """What a corpus-wide test may print of the failures it found, by identity: the development corpus's as they are, and of
        the hold-out only how many there were."""
        out = {identity: detail for identity, detail in found.items() if not self.held_out(identity)}
        if len(out) != len(found):
            out[WITHHELD] = f"{len(found) - len(out)} more failed; details withheld (release review only)"
        return out

    @contextlib.contextmanager
    def withheld(self, identity: str):
        """Run work on one artefact: if it is held out, an error says only what type of error it was."""
        try:
            yield
        except Exception as failed:
            if not self.held_out(identity):
                raise
            raise AssertionError(f"an artefact of the {WITHHELD} raised {type(failed).__name__}; details withheld "
                                 "(release review only)") from None


def main(argv: list[str]) -> int:
    if argv != ["select"]:
        print(__doc__)
        return 2
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    select_once(manifest["artefacts"])
    assign(manifest["artefacts"], read_record())
    if MANIFEST_NOTE not in manifest["about"]:
        manifest["about"] += " " + MANIFEST_NOTE
    MANIFEST.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    counts = collections.Counter((e["set"], e["type"]) for e in manifest["artefacts"])
    for (set_, type_), count in sorted(counts.items()):
        print(f"{set_:18} {type_:18} {count}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
