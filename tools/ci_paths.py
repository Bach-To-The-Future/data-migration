"""CI path rules: whether a pull request's changes are docs-only (CI may then skip the full suite), and the toolbox
image's tag, computed from the files that go into the image. Standard library only: CI runs it with the runner's python3.

    python3 tools/ci_paths.py image-tag     prints the tag for the repo this file sits in
    python3 tools/ci_paths.py docs-only     reads paths from stdin, one per line, and prints true or false
"""
import hashlib
import pathlib
import sys
from collections.abc import Iterable

FAST_PATH_PREFIXES = ("docs/",)
FAST_PATH_SUFFIXES = (".md",)
# Docs that code or tests read, and folders the corpus build and the engine pick up by listing (which the conftest guard
# cannot see): a change to one needs the full suite.
NEVER_FAST_PATH = (
    "docs/spec/",
    "docs/spec-drafts/",
    "docs/corpus/",
    "corpus/",
    "engine/src/",
    "engine/tests/",
    "sandbox/",
    "docs/adr/0023-a-snapshots-identifier-is-the-hash-of-its-content.md",
)
# Every COPY source of sandbox/tools.Dockerfile (relative to sandbox/, ignoring --from= copies) lies under one of these.
IMAGE_INPUTS = ("sandbox/tools.Dockerfile", "sandbox/.dockerignore", "sandbox/dotnet", "sandbox/spark-catalog")


def is_fast_path(path: str) -> bool:
    if path.startswith(NEVER_FAST_PATH):
        return False
    return path.startswith(FAST_PATH_PREFIXES) or path.endswith(FAST_PATH_SUFFIXES)


def docs_only(paths: Iterable[str]) -> bool:
    paths = list(paths)
    return bool(paths) and all(is_fast_path(p) for p in paths)


def fast_pathed_reads(opened: Iterable[str], root: pathlib.Path) -> list[str]:
    found = set()
    for path in opened:
        try:
            relative = pathlib.Path(path).relative_to(root).as_posix()
        except ValueError:
            continue
        if is_fast_path(relative):
            found.add(relative)
    return sorted(found)


def image_tag(root: pathlib.Path) -> str:
    files = {}
    for entry in IMAGE_INPUTS:
        path = root / entry
        for file in [path] if path.is_file() else path.rglob("*") if path.is_dir() else []:
            if file.is_file():
                files[file.relative_to(root).as_posix()] = file
    digest = hashlib.sha256()
    for name in sorted(files):
        data = files[name].read_bytes()
        digest.update(f"{name}\0{len(data)}\0".encode())
        digest.update(data)
    return digest.hexdigest()[:24]


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["image-tag"]:
        print(image_tag(pathlib.Path(__file__).resolve().parents[1]))
    elif args == ["docs-only"]:
        print("true" if docs_only(line.strip() for line in sys.stdin if line.strip()) else "false")
    else:
        print("usage: ci_paths.py image-tag | docs-only", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
