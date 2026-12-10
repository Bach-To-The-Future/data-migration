"""CI's slow-test durations: which file a run balances its shards by, and how master's runs refresh it. Standard library
only: CI runs it with the runner's python3.

A durations file is a JSON object. A key with `::` is a test node id relative to engine/, with that test's seconds; a key
without is a test module path relative to engine/, with its shared-setup seconds. Every value is a finite number >= 0.

    python3 tools/ci_durations.py pick CACHED SEED OUT
        writes CACHED to OUT if it is valid, else SEED if that is valid, else {}
    python3 tools/ci_durations.py merge BASE ROOT OUT [MEASURED ...]
        writes BASE's entries whose file exists under ROOT, overridden by every MEASURED file's entries (where two
        measured files share a key, the larger value wins)
"""
import json
import math
import pathlib
import sys


def load(path: str) -> dict[str, float] | None:
    """The durations in path, or None if it is missing or not a valid durations file."""
    try:
        data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    for value in data.values():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            return None
    return data


def write(path: str, durations: dict) -> None:
    out = pathlib.Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(durations, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def pick(cached: str, seed: str, out: str) -> None:
    durations = load(cached)
    source = "the cache"
    if durations is None:
        if pathlib.Path(cached).exists():
            print(f"::warning::The cached durations {cached} are not a valid durations file; falling back to the seed.")
        else:
            print(f"::warning::No cached durations at {cached}; the shards are balanced by the seed, which nobody "
                  "maintains, until a master run saves them again.")
        durations = load(seed)
        source = "the seed"
        if durations is None:
            print(f"::warning::The seed durations {seed} are missing or not a valid durations file; using none.")
            durations = {}
            source = "nothing (empty)"
    write(out, durations)
    print(f"Durations from {source}: {len(durations)} entries.")


def merge(base: str, root: str, out: str, measured: list[str]) -> None:
    durations = load(base)
    if durations is None:
        print(f"::warning::The base durations {base} are missing or not a valid durations file; starting from none.")
        durations = {}
    kept = {key: value for key, value in durations.items() if (pathlib.Path(root) / key.split("::", 1)[0]).exists()}
    new: dict[str, float] = {}
    for path in measured:
        entries = load(path)
        if entries is None:
            print(f"::warning::The measured durations {path} are missing or not a valid durations file; skipped.")
            continue
        for key, value in entries.items():
            new[key] = max(value, new.get(key, value))
    write(out, kept | new)
    print(f"Durations: {len(new)} entries measured, {len(set(kept) - set(new))} kept from the base.")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 4 and args[0] == "pick":
        pick(*args[1:])
    elif len(args) >= 4 and args[0] == "merge":
        merge(args[1], args[2], args[3], args[4:])
    else:
        print("usage: ci_durations.py pick CACHED SEED OUT | merge BASE ROOT OUT [MEASURED ...]", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
