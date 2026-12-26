"""PROTOTYPE (issue #84), S6: the host, and the throughput of 1, 2 and 4 concurrent lanes.

A lane is a process that verifies the S1 procedure: its own engagement, scratch database and Spark session, all on the
one SQL Server container. The lanes set up first and then start their inputs together, so the figure is the steady rate.
Memory is what the whole host still has available, sampled while they run.

    python prototype/spikes/spike_host.py                   # the parent
    python prototype/spikes/spike_host.py lane <directory>  # what it starts
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time

import common

INPUTS = 4
LEVELS = (1, 2, 4, 4, 2, 1)                    # each twice, in mirrored order, so drift falls on all alike


def lane(directory: pathlib.Path) -> None:
    import sides

    made = sides.open_sides("invoice")
    case, source, target = made.case, made.source, made.target
    try:
        visible, _ = common.seeds(case)
        made_inputs = [common.inputs(case, source, seed, i, "visible") for i, seed in enumerate(visible[:INPUTS])]
        (directory / f"ready-{os.getpid()}").touch()
        while not (directory / "go").exists():
            time.sleep(0.2)
        seconds = []
        for test_input in made_inputs:
            started = time.perf_counter()
            expected = source.observe(test_input)
            actual, _ = target.observe(test_input)
            assert not common.differences(case, expected, actual)
            seconds.append(time.perf_counter() - started)
        (directory / f"done-{os.getpid()}").write_text(json.dumps(seconds), encoding="utf-8")
    finally:
        made.close()


def available() -> int:
    return common.host()["memory_mib"].get("MemAvailable", 0)


def level(count: int) -> dict:
    directory = pathlib.Path(tempfile.mkdtemp(prefix="spike_host_"))
    found: dict = {"lanes": count, "memory_available_before_mib": available()}
    lowest = [found["memory_available_before_mib"]]
    stop = threading.Event()

    def watch() -> None:
        while not stop.wait(1):
            lowest[0] = min(lowest[0], available())

    threading.Thread(target=watch, daemon=True).start()
    logs = [open(directory / f"lane{i}.log", "wb") for i in range(count)]
    started = time.perf_counter()
    lanes = [subprocess.Popen([sys.executable, __file__, "lane", str(directory)], stdout=log, stderr=log)
             for log in logs]
    try:
        while len(list(directory.glob("ready-*"))) < count:
            if any(p.poll() is not None for p in lanes):
                break
            time.sleep(0.5)
        found["setup_seconds"] = time.perf_counter() - started
        (directory / "go").touch()
        started = time.perf_counter()
        done = directory.glob
        while len(list(done("done-*"))) < count and not any(p.poll() not in (None, 0) for p in lanes):
            time.sleep(0.5)
        found["seconds"] = time.perf_counter() - started
        for p in lanes:
            p.wait(timeout=600)
    finally:
        for p in lanes:                                        # the lanes this process started, and no other
            if p.poll() is None:
                p.kill()
        stop.set()
    failed = [i for i, p in enumerate(lanes) if p.returncode != 0]
    if failed:
        found["failed"] = (directory / f"lane{failed[0]}.log").read_text(errors="replace")[-3000:]
    else:
        found["per_input"] = common.summary([s for f in directory.glob("done-*") for s in json.loads(f.read_text())])
        found["inputs_per_hour"] = 3600 * count * INPUTS / found["seconds"]
    found["memory_available_lowest_mib"] = lowest[0]
    return found


def main() -> None:
    result: dict = {"inputs_per_lane": INPUTS, "levels": []}
    for count in LEVELS:
        result["levels"].append(level(count))
        common.write("host", result)
        print({k: v for k, v in result["levels"][-1].items() if k != "failed"}, flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["lane"]:
        lane(pathlib.Path(sys.argv[2]))
    else:
        main()
