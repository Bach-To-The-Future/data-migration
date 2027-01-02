"""Capture what generation produces for the whole corpus, and compare two captures byte for byte.

The standard check for a refactor that must not change output (engine/README.md): capture before, change the code,
capture after, compare. A capture holds the development corpus only: the release hold-out is never generated (issue #38,
ADR 0027), so the check does not cover it, and only `--release-review`, for release reviewers, captures it. A capture holds,
for each artefact of the three corpus databases and of the sample's batch scripts that it takes, everything generation
returns for it: the generated file's text, its links and spans, the manual items, assumptions, caveats, settings,
the layer-1 result and the artefact's entry in the report data; or, for an artefact generation fails on, the error.

    capture   runs in the sandbox toolbox (it extracts the corpus from the sandbox SQL Server and reads the batch folder):
        docker compose -f sandbox/docker-compose.yml --profile tools run --no-deps --rm -T tools \\
            python tools/generation_snapshot.py capture .snapshots/before
    compare   needs only the standard library, so it runs anywhere:
        python tools/generation_snapshot.py compare .snapshots/before .snapshots/after

**A capture in which an artefact failed to generate is a failed capture**, unless the failure is one of the expected ones
recorded in `generation_snapshot_expected_failures.json` with the error it gives. So is one that holds nothing, one in
which every artefact failed (expected or not), one in which a recorded failure now generates, and one that did not
finish. So is one that misses a converted artefact the corpus manifest lists in its scope: nothing is generated then.
`capture` says so and exits 1, keeping what it wrote so the errors can be read. A capture starts in an empty
directory.

`compare` exits 0 if the two directories hold the same files with the same bytes, 1 otherwise, naming every file that
differs, is missing from one side or exists only in the other, and 2 if it refuses to compare: either side is a failed
capture, or the two hold different artefacts. Two captures of errors read the same whatever generation does, so they are
never called identical. Capture twice on the same code and compare to check the capture itself is deterministic.
"""
from __future__ import annotations

import argparse
import contextlib
import difflib
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "corpus" / "tools"), str(ROOT / "tools")]
import membership                                                       # noqa: E402  (found on the path just added)
from corpus_blockers import CONVERTED_TYPES, extract_corpus             # noqa: E402

SCOPE_FILE = "scope.txt"          # in each capture: whose artefacts it holds
INDEX = "index.json"
EXPECTED = ROOT / "tools" / "generation_snapshot_expected_failures.json"
SHOWN_LINES = 12          # lines of a text difference shown per file
SHOWN_ERROR = 300         # characters of an unexpected error shown per artefact


class CaptureFailed(Exception):
    pass


class CaptureRefused(Exception):
    pass


def record_name(identity: str) -> str:
    return identity.replace(":", "_").replace("/", "_").replace("\\", "_") + ".json"


def expected_failures(path: pathlib.Path = EXPECTED) -> dict[str, dict[str, str]]:
    found = json.loads(path.read_text(encoding="utf-8"))["expected_failures"]
    for identity, entry in found.items():
        if not entry.get("error") or not entry.get("why"):
            raise ValueError(f"{path.name}: the entry for {identity} must give the `error` it expects and `why` it is expected")
    return found


def problems_of(directory: pathlib.Path, expected: dict[str, dict[str, str]]) -> list[str]:
    """Why the capture in `directory` is a failed one: empty if it is good. Read from what the capture holds, so a capture
    is judged the same when it is made and when it is compared."""
    if not (directory / INDEX).is_file():
        return [f"it has no {INDEX}: the capture did not finish, or this is not a capture"]
    index = json.loads((directory / INDEX).read_text(encoding="utf-8"))
    if not index:
        return ["no artefact was captured"]
    problems = []
    for identity, state in sorted(index.items()):
        record = directory / record_name(identity)
        if not record.is_file():
            problems.append(f"{identity} is listed and has no record in the capture")
        elif state == "generated":
            if identity in expected:
                problems.append(f"{identity} is a recorded expected failure and generated: remove it from the list")
        else:
            error = str(json.loads(record.read_text(encoding="utf-8")).get("error", ""))
            if identity not in expected:
                problems.append(f"{identity} failed to generate, which is not an expected failure: {error[:SHOWN_ERROR]}")
            elif expected[identity]["error"] not in error:
                problems.append(f"{identity} failed with a different error from the expected one: {error[:SHOWN_ERROR]}")
    if "generated" not in index.values():
        problems.insert(0, f"every one of the {len(index)} artefact(s) failed to generate, so the capture shows nothing "
                           "of what generation produces")
    return problems


def chosen(identities: list[str], members, scope: str) -> list[str]:
    return [i for i in identities if members.within(i, scope)]


def missing_from(identities: list[str], members, scope: str) -> list[str]:
    """The converted artefacts the manifest lists in `scope` that none of the catalog `identities` is."""
    found = set()
    for identity in identities:
        with contextlib.suppress(membership.MembershipError):       # one the manifest does not list is `chosen`'s to refuse
            found.add(membership.name_of(members.entry_of(identity)))
    listed = {membership.name_of(e): f"batch:{e['name']}.sql" if e["type"] == "batch" else membership.name_of(e)
              for e in members.entries if e["tier"] == "converted" and e["type"] in CONVERTED_TYPES}
    return sorted(name for name, identity in listed.items() if members.within(identity, scope) and name not in found)


def capture(out: pathlib.Path, scope: str = "development") -> str:
    """Generate every artefact of the corpus in `scope` that the engine generates, and write one JSON file for each to `out`."""
    expected = expected_failures()
    if out.exists() and any(out.iterdir()):
        raise CaptureFailed(f"{out} is not empty: capture into a new or empty directory")
    sys.path[:0] = [str(ROOT / "engine" / "src")]
    import dataclasses

    from migrt import engine
    from migrt.core import name_adjustments
    from migrt.targets.pyspark import names as target_names

    out.mkdir(parents=True, exist_ok=True)
    snapshot = extract_corpus()
    members = membership.Membership.load()
    every = sorted(o.identity for o in snapshot.objects if o.kind in engine.GENERATED_KINDS)
    missing = missing_from(every, members, scope)       # before `chosen`: a renamed batch script is also an unlisted one
    if missing:
        raise CaptureFailed("\n".join(f"{name} is listed in the corpus manifest and is missing from the corpus"
                                      for name in missing))
    project_kinds = engine._project_kinds(snapshot, every)      # the project holds all; only what is in scope is generated
    identities = chosen(every, members, scope)
    closing = engine.closing_calls(snapshot, project_kinds)
    parts = engine._name_parts(snapshot)                        # as a run names them, batch scripts included
    recorded = {key: name_adjustments.extend(target_names.RULES[key[0]], found, {})      # with no control database
                for key, found in target_names.scopes(list(parts.values())).items()}
    names = target_names.Names(recorded, {identity: value[:3] for identity, value in parts.items()})
    differences = engine._differences()

    index = {}
    for identity in identities:
        try:
            with members.withheld(identity):
                built = engine._generate_artefact(snapshot, identity, differences, names, project_kinds, closing)
            record = {"file": dataclasses.asdict(built.file), "layer1": built.layer1.to_json(),
                      "report_item": built.report_item}
            index[identity] = "generated"
        except Exception as failed:      # recorded: a refactor must change neither which artefacts fail nor why
            record = {"error": f"{type(failed).__name__}: {failed}"}
            index[identity] = "error"
        (out / record_name(identity)).write_text(json.dumps(record, sort_keys=True, indent=1, default=str), encoding="utf-8")
    (out / SCOPE_FILE).write_text(scope + "\n", encoding="utf-8", newline="\n")
    (out / INDEX).write_text(json.dumps(index, sort_keys=True, indent=1), encoding="utf-8")      # last: it says it finished
    problems = problems_of(out, expected)
    if problems:
        raise CaptureFailed("\n".join(problems))
    states = {state: sum(1 for v in index.values() if v == state) for state in sorted(set(index.values()))}
    return f"{len(index)} artefacts captured to {out}: {states}"


def _files(directory: pathlib.Path) -> dict[str, pathlib.Path]:
    return {p.relative_to(directory).as_posix(): p for p in sorted(directory.rglob("*")) if p.is_file()}


def compare(a: pathlib.Path, b: pathlib.Path, expected: dict[str, dict[str, str]] | None = None) -> list[str]:
    """Every difference between two good captures of the same artefacts, byte for byte; empty if there is none. A failed
    capture, or two of different artefacts, are refused."""
    expected = expected_failures() if expected is None else expected
    # First of all, before anything that names an artefact: a capture that does not say what it holds may be one from before
    # the release hold-out, and so name held-out artefacts.
    scopes = []
    for directory in (a, b):
        if not (directory / SCOPE_FILE).is_file():
            raise CaptureRefused(f"{directory} does not say whose artefacts it holds: it is empty, did not finish, or is "
                                 "older than the release hold-out. Capture it again")
        scopes.append((directory / SCOPE_FILE).read_text(encoding="utf-8").strip())
    if scopes[0] != scopes[1]:
        raise CaptureRefused(f"{a} and {b} are captures of different artefacts ({scopes[0]} and {scopes[1]}): capture both "
                             "again, with the same scope")
    for directory in (a, b):
        problems = problems_of(directory, expected)
        if problems:
            raise CaptureRefused(f"{directory} is a failed capture:\n" + "\n".join(problems))
    left, right = _files(a), _files(b)
    differences = []
    for name in sorted(left.keys() | right.keys()):
        if name not in right:
            differences.append(f"{name}: only in {a}")
        elif name not in left:
            differences.append(f"{name}: only in {b}")
        else:
            one, two = left[name].read_bytes(), right[name].read_bytes()
            if one != two:
                differences.append(_describe(name, one, two))
    return differences


def _describe(name: str, one: bytes, two: bytes) -> str:
    """Where two files differ: the lines that changed, or, if the text reads the same, the bytes (line endings)."""
    lines = list(difflib.unified_diff(one.decode("utf-8", "replace").splitlines(),
                                      two.decode("utf-8", "replace").splitlines(), "before", "after", lineterm="", n=0))
    changed = [line for line in lines if line[:1] in "+-" and not line.startswith(("+++", "---"))]
    if not changed:
        return f"{name}: the text reads the same but the bytes differ ({len(one)} against {len(two)} bytes)"
    shown = "\n    ".join(changed[:SHOWN_LINES])
    more = f"\n    ... and {len(changed) - SHOWN_LINES} more changed lines" if len(changed) > SHOWN_LINES else ""
    return f"{name}: differs\n    {shown}{more}"


def command_line() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    commands = parser.add_subparsers(dest="command", required=True)
    capturing = commands.add_parser("capture", help="capture the corpus's generated files (in the sandbox toolbox)")
    capturing.add_argument("out", type=pathlib.Path)
    capturing.add_argument("--release-review", choices=membership.RELEASE_REVIEW_SCOPES,
                           help="release reviewers only: capture the release hold-out, or the whole corpus")
    both = commands.add_parser("compare", help="compare two captures byte for byte")
    both.add_argument("before", type=pathlib.Path)
    both.add_argument("after", type=pathlib.Path)
    return parser


def arguments(argv: list[str] | None = None) -> argparse.Namespace:
    return command_line().parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = arguments(argv)

    if args.command == "capture":
        if args.release_review:
            print(membership.RELEASE_REVIEW_BANNER)
        try:
            print(capture(args.out, args.release_review or "development"))
        except CaptureFailed as failed:
            print(f"failed capture:\n{failed}")
            return 1
        return 0
    for directory in (args.before, args.after):
        if not directory.is_dir():
            command_line().error(f"{directory} is not a directory")
    try:
        differences = compare(args.before, args.after)
    except CaptureRefused as refusal:
        print(f"refused, nothing compared: {refusal}")
        return 2
    if differences:
        print(f"{len(differences)} difference(s) between {args.before} and {args.after}:")
        print("\n".join(differences))
        return 1
    print(f"identical: {len(_files(args.before))} files, byte for byte")
    return 0


if __name__ == "__main__":
    sys.exit(main())
