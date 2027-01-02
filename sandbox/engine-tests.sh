#!/bin/sh
# The engine's checks, in the sandbox toolbox: lint, then types, then tests.
# Needs Docker running and the sandbox built (python corpus/build.py).
#
#   sh sandbox/engine-tests.sh                 the fast gate, run before every push: lint, types, every test not
#                                              marked slow, and the slow tests of the test modules that import what
#                                              this branch changes (tools/changed_tests.py)
#   sh sandbox/engine-tests.sh --all           lint, types and every test
#   sh sandbox/engine-tests.sh --not-slow      lint, types and every test not marked slow
#   sh sandbox/engine-tests.sh --shard K/N     only the slow tests of shard K of N, split test by test by the durations
#                                              in engine/tests/slow_durations.json (a --shard-durations given to pytest
#                                              replaces it), each module's shared setup counted once in every shard it
#                                              lands in; no lint or types
#   sh sandbox/engine-tests.sh --workers 2     the number of pytest-xdist workers (default: from the cores and the
#                                              memory the toolbox sees, 8 GB each; 0 runs the tests in one process)
#   sh sandbox/engine-tests.sh --base REV      what the branch is compared with (default origin/master)
#
# Other arguments go to pytest, for example: sh sandbox/engine-tests.sh -k layer1
set -e

mode=fast
workers=auto
base=origin/master
shard=""
one_mode() {
    [ "$mode" = fast ] || { echo "engine-tests: give only one of --all, --not-slow and --shard" >&2; exit 2; }
}
while [ $# -gt 0 ]; do
    case "$1" in
        --all) one_mode; mode=all; shift ;;
        --not-slow) one_mode; mode=not-slow; shift ;;
        --shard) [ $# -ge 2 ] || { echo "engine-tests: --shard needs K/N" >&2; exit 2; }
                 one_mode; mode=shard; shard="$2"; shift 2 ;;
        --shard=*) one_mode; mode=shard; shard="${1#--shard=}"; shift ;;
        --workers) [ $# -ge 2 ] || { echo "engine-tests: --workers needs a number" >&2; exit 2; }
                   workers="$2"; shift 2 ;;
        --workers=*) workers="${1#--workers=}"; shift ;;
        --base) [ $# -ge 2 ] || { echo "engine-tests: --base needs a git revision" >&2; exit 2; }
                base="$2"; shift 2 ;;
        --base=*) base="${1#--base=}"; shift ;;
        *) break ;;
    esac
done
# The rest goes to pytest, where a mode option would not choose what runs.
for arg in "$@"; do
    case "$arg" in
        --all|--not-slow|--shard|--shard=*)
            echo "engine-tests: $arg must come before pytest's arguments" >&2; exit 2 ;;
    esac
done
case "$workers" in
    auto|[0-9]|[0-9][0-9]) ;;
    *) echo "engine-tests: --workers takes a number, not '$workers'" >&2; exit 2 ;;
esac
if [ "$mode" = shard ]; then
    k="${shard%%/*}"; n="${shard#*/}"
    case "$shard" in */*) ;; *) k="" ;; esac
    case "$k$n" in *[!0-9]*) k="" ;; esac
    if [ -z "$k" ] || [ -z "$n" ] || [ "$k" -lt 1 ] || [ "$k" -gt "$n" ]; then
        echo "engine-tests: --shard takes K/N with 1 <= K <= N, not '$shard'" >&2
        exit 2
    fi
    durations=--shard-durations=engine/tests/slow_durations.json
    for arg in "$@"; do
        case "$arg" in --shard-durations|--shard-durations=*) durations="" ;; esac
    done
    set -- --shard="$shard" ${durations:+"$durations"} "$@"
fi

if ! docker info >/dev/null 2>&1; then
    echo "engine-tests: Docker is not running. Start Docker Engine (or Docker Desktop), then run this again." >&2
    exit 2
fi

root="$(cd "$(dirname "$0")/.." && pwd)"
changed=""
if [ "$mode" = fast ]; then
    # What this branch changes: every file that differs from where it left the base, committed or not, and every
    # untracked file. git runs here, on the host: a worktree's .git does not resolve inside the container.
    if ! fork="$(git -C "$root" merge-base HEAD "$base" 2>/dev/null)"; then
        echo "engine-tests: cannot find where this branch left '$base'. Fetch it (git fetch), name another with --base, or run everything with --all." >&2
        exit 2
    fi
    # Each listing is taken by itself: through a pipe its failure would be lost, and the files it names with it.
    if ! differing="$(git -C "$root" diff --name-only --no-renames "$fork")"; then
        echo "engine-tests: 'git diff' failed (its message is above), so what this branch changes is unknown. Fix it, or run everything with --all." >&2
        exit 2
    fi
    if ! untracked="$(git -C "$root" ls-files --others --exclude-standard)"; then
        echo "engine-tests: 'git ls-files' failed (its message is above), so what this branch changes is unknown. Fix it, or run everything with --all." >&2
        exit 2
    fi
    changed="$(printf '%s\n%s\n' "$differing" "$untracked" | sort -u)"
fi

compose="$(dirname "$0")/docker-compose.yml"
# Sessions working in parallel (each in its own worktree) share one sandbox. Compose would
# recreate a running SQL Server or Postgres whose configuration differs, as it does when the
# compose file sits in another worktree, so leave running ones alone.
deps=""
if [ -n "$(docker ps -q --filter label=com.docker.compose.project=data-migration-sandbox         --filter label=com.docker.compose.service=sqlserver)" ]; then
    deps="--no-deps"
fi
# The changed files reach the container on its standard input.
printf '%s\n' "$changed" | docker compose -f "$compose" --profile tools run $deps --rm -T tools sh -c '
    set -e
    mode="$1"; workers="$2"; shift 2
    started=$(date +%s)
    took() { s=$(( $(date +%s) - $1 )); printf "%dm%02ds" $((s / 60)) $((s % 60)); }
    # The times are printed however the run ends, so a gate that slows down is seen.
    lint="-"; types="-"; tests="-"
    case "$mode" in
        fast) what="fast gate" ;;
        all) what="whole suite" ;;
        not-slow) what="tests not marked slow" ;;
        shard) what="a shard of the slow tests" ;;
    esac
    trap '"'"'status=$?; echo "== $what: $(took "$started") (lint $lint, types $types, tests $tests); exit status $status"'"'"' EXIT

    selection=/tmp/slow-tests.txt
    if [ "$mode" = fast ]; then
        echo "== the changed area (tools/changed_tests.py)"
        python tools/changed_tests.py > "$selection"
        if [ "$(cat "$selection")" = all ]; then
            echo "every slow test runs"
        elif [ -s "$selection" ]; then
            echo "the slow tests of $(grep -c . "$selection") test modules run:"; sed "s/^/  /" "$selection"
        else
            echo "no slow test runs: nothing this branch changes reaches one"
        fi
    else
        cat > /dev/null
        if [ "$mode" = not-slow ]; then : > "$selection"; else echo all > "$selection"; fi
    fi

    step=$(date +%s)
    if [ "$mode" != shard ]; then
        echo "== lint (pyflakes)"
        python -m pyflakes engine tools
        lint=$(took "$step"); step=$(date +%s)
        echo "== types (pyright)"
        pyright --project engine
        types=$(took "$step"); step=$(date +%s)
    fi
    echo "== tests (pytest, workers: $workers)"
    set +e
    if [ "$workers" = 0 ]; then
        python -m pytest engine --slow-tests-from="$selection" "$@"
    else
        # A test module stays on one worker: its tests share module fixtures, and some use one fixed
        # server-wide name (docs/agents/worktrees.md, Names that never collide).
        python -m pytest engine --slow-tests-from="$selection" -n "$workers" --dist loadfile "$@"
    fi
    status=$?
    tests=$(took "$step")
    exit $status
' engine-tests "$mode" "$workers" "$@"
