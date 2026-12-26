"""PROTOTYPE (issue #84): the engine's PySpark runner process, with timings per phase, a reload of only the tables the
last run wrote, a table-valued parameter, mutants and statement tracing through `sys.monitoring`.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import re
import sys
import time
import traceback

from pyspark.sql import DataFrame
from pyspark.sql import functions as F

import migrt_spark
from migrt_spark import deltaops, state
from migrt.targets.pyspark import runner_process as base
from migrt_spark.procedures import ProcedureResult

MARK = base.MARK
TOOL = sys.monitoring.DEBUGGER_ID


def session_name(table: str) -> str:
    """A three-part name as the session catalog holds it (ThreePartNames' encoding), which can read an old version."""
    def encoded(part: str) -> str:
        lower = part.lower()
        return lower if re.fullmatch("[a-z0-9_]+", lower) and not lower.startswith("_x") else "_x" + lower.encode().hex()

    catalog, schema, name = (encoded(p.strip("`")) for p in table.split("."))
    return f"`spark_catalog`.`uc_{len(catalog)}_{catalog}_{schema}`.`{name}`"


# Issue #298: a rollback reads the old version by the three-part name, which the sandbox's catalog cannot do.
_missing_files = deltaops.missing_files
deltaops.missing_files = lambda spark, table, version: _missing_files(spark, session_name(table), version)


class Verification(base.Verification):
    def __init__(self, request: dict):
        super().__init__(request)
        self.loaded: str | None = None               # the hash of the input the tables hold
        self.dirty: set[str] = set()                 # the targets written since
        self.spent: dict[str, float] = {}            # seconds inside the support library, by what for
        self.inside: set[str] = set()
        statement = migrt_spark.SessionState._statement
        verification = self

        def recording(ss, spec, event, body, touched=None):
            verification.dirty.add(spec.target)
            return verification.timed("writes", statement, ss, spec, event, body, touched)

        migrt_spark.SessionState._statement = recording
        for name in ("rows", "get", "put", "insert_if_absent", "update", "delete", "beat", "advance", "raise_to"):
            setattr(state.StateTable, name, self.timing("state_table", getattr(state.StateTable, name)))

    def timed(self, what: str, function, *args, **kwargs):
        """Adds the call's seconds to `spent[what]`, once however deep calls of that kind nest."""
        if what in self.inside:
            return function(*args, **kwargs)
        self.inside.add(what)
        started = time.perf_counter()
        try:
            return function(*args, **kwargs)
        finally:
            self.spent[what] = self.spent.get(what, 0.0) + time.perf_counter() - started
            self.inside.discard(what)

    def timing(self, what: str, function):
        return lambda *args, **kwargs: self.timed(what, function, *args, **kwargs)

    def load(self, test_input: dict, reload: str = "all") -> None:
        key = hashlib.sha256(json.dumps(test_input, sort_keys=True).encode()).hexdigest()
        if reload == "changed" and key == self.loaded:
            tables, self.tables = self.tables, [t for t in self.tables if base.quoted(t["name"]) in self.dirty]
            try:
                super().load(test_input)
            finally:
                self.tables = tables
        else:
            super().load(test_input)
        self.loaded = key
        self.dirty = set()

    # ------------------------------------------------------------ tracing

    def checkpoint_lines(self, module, mode: str) -> set[int]:
        wanted = ("# cp", "# cp-stmt") if mode == "stmt" else ("# cp", "# cp-iter")
        with open(module.__file__, encoding="utf-8") as source:
            return {n for n, line in enumerate(source, 1) if any(line.rstrip().endswith(mark) for mark in wanted)}

    def traced(self, entry, ss, arguments: dict, lines: set[int], cached: bool):
        """Run `entry`, taking a checkpoint at each marked line: the locals, with every DataFrame collected, the session's
        counters, and the contents of every table written so far and of every temp table and table variable."""
        checkpoints: list[dict] = []
        held: dict[str, list] = {}
        fresh: set[str] = set()                       # written since they were last collected
        written: set[str] = set()

        def rows_of(frame: DataFrame) -> list:
            return [[base.canonical(v) for v in row] for row in frame.collect()]

        def take(line: int, local: dict) -> None:
            for target in self.dirty:
                written.add(target)
                fresh.add(target)
            self.dirty.clear()
            found: dict = {"line": line, "rowcount": ss.rowcount, "trancount": ss.trancount, "variables": {},
                           "frames": {}, "tables": {}}
            for name, value in local.items():
                if name in ("ss", "F", "spark") or name.startswith("_"):
                    continue
                if isinstance(value, DataFrame):
                    found["frames"][name] = rows_of(value)
                elif isinstance(value, (int, str, float, bool, type(None))):
                    found["variables"][name] = value
            temps = ss.tables_in_scope()
            for target in [*sorted(written), *temps]:
                if cached and target in held and target not in fresh:
                    found["tables"][target] = held[target]
                    continue
                held[target] = found["tables"][target] = rows_of(ss.table(target))
            fresh.clear()
            checkpoints.append(found)

        def on_line(code, line):
            if line not in lines:
                return sys.monitoring.DISABLE
            started = time.perf_counter()
            take(line, sys._getframe(1).f_locals)
            spent[0] += time.perf_counter() - started
            return None

        spent = [0.0]
        code = entry.__code__
        sys.monitoring.use_tool_id(TOOL, "spike")
        sys.monitoring.register_callback(TOOL, sys.monitoring.events.LINE, on_line)
        sys.monitoring.restart_events()
        sys.monitoring.set_local_events(TOOL, code, sys.monitoring.events.LINE)
        try:
            return entry(ss, **arguments), checkpoints, spent
        except BaseException:
            self.failed_trace = (checkpoints, spent)
            raise
        finally:
            sys.monitoring.set_local_events(TOOL, code, 0)
            sys.monitoring.register_callback(TOOL, sys.monitoring.events.LINE, None)
            sys.monitoring.free_tool_id(TOOL)

    def expression(self, rows: list) -> float:
        """One expression check's Spark side: the expression over a DataFrame of the tuples."""
        import decimal

        started = time.perf_counter()
        frame = self.spark.createDataFrame([(q, decimal.Decimal(p), decimal.Decimal(t)) for q, p, t in rows],
                                           "q int, p decimal(18,2), t decimal(18,3)")
        frame.select(F.round(F.col("q") * F.col("p") * F.col("t") / F.lit(100.0).cast("decimal(4,1)"), 2)).collect()
        return time.perf_counter() - started

    # ------------------------------------------------------------ observing

    def observe(self, test_input: dict, reload: str = "all", trace: str | None = None, cached: bool = False,
                module: str | None = None) -> dict:
        timings: dict[str, float] = {}
        started = time.perf_counter()
        self.load(test_input, reload)
        timings["load"] = time.perf_counter() - started
        self.count += 1
        entry = self.entry
        loaded = sys.modules[self.request["module"]]
        if module:
            loaded = importlib.import_module(module)
            entry = getattr(loaded, self.request["function"])
        observation: dict = {"result_sets": [], "error": None, "messages": [], "row_counts": [],
                             "output_parameters": {}, "return_value": None, "after_state": {}}
        started = time.perf_counter()
        ss = migrt_spark.SessionState.open(self.spark.newSession(), job=f"spike-{self.count}", run=f"input-{self.count}",
                                           state_table=self.request["state_table"], tables=self.described,
                                           settings=self.request["settings"], errors=self.request["errors"])
        timings["session_open"] = time.perf_counter() - started
        arguments = {}
        for p in self.request["parameters"]:
            given = test_input["arguments"]
            if p["name"] not in given:
                continue
            if p["spark_type"] == "table":
                arguments[p["python_name"]] = ss.spark.createDataFrame(
                    [(int(v),) for v in given[p["name"]].split(",") if v], "OrderID int")
            else:
                arguments[p["python_name"]] = base.to_python(p["spark_type"], given[p["name"]])
        checkpoints, spent = [], [0.0]
        self.failed_trace = None
        self.spent = {}
        context = self.spark.sparkContext
        context.setJobGroup(f"call-{self.count}", "the generated call")
        started = time.perf_counter()
        try:
            if trace:
                result, checkpoints, spent = self.traced(entry, ss, arguments, self.checkpoint_lines(loaded, trace),
                                                         cached)
            else:
                result = entry(ss, **arguments)
            assert isinstance(result, ProcedureResult), type(result)
            observation["result_sets"] = [self.result_set(r) for r in result.result_sets]
            observation["return_value"] = result.return_code
        except Exception as failure:
            observation["error"] = {"number": getattr(failure, "number", None),
                                    "severity": getattr(failure, "severity", None),
                                    "state": getattr(failure, "state", None),
                                    "text": f"{type(failure).__name__}: {failure}"}
            if self.failed_trace:
                checkpoints, spent = self.failed_trace
        finally:
            timings["call"] = time.perf_counter() - started
            jobs = len(context.statusTracker().getJobIdsForGroup(f"call-{self.count}"))
            within = dict(self.spent)
            context.setJobGroup("rest", "")
            observation["messages"] = list(ss.messages)
            started = time.perf_counter()
            ss.close()
            timings["session_close"] = time.perf_counter() - started
        started = time.perf_counter()
        for t in self.tables:
            state = self.result_set(self.spark.read.table(base.quoted(t["name"])))
            state["rows"].sort(key=repr)
            observation["after_state"][t["identity"]] = state
        timings["observe"] = time.perf_counter() - started
        timings["checkpoints"] = spent[0]
        return {"observation": json.dumps(observation), "timings": timings, "checkpoints": len(checkpoints),
                "within": within, "jobs": jobs,
                "trace_bytes": len(json.dumps(checkpoints, default=str))}


def main() -> None:
    verification = None
    for line in sys.stdin:
        request = json.loads(line)
        try:
            if request["op"] == "start":
                verification = Verification(request)
                answer: dict = {}
            elif request["op"] == "expression":
                assert verification is not None
                answer = {"seconds": verification.expression(request["rows"])}
            elif request["op"] == "observe":
                assert verification is not None
                answer = verification.observe(json.loads(request["input"]), request["reload"], request["trace"],
                                              request["cached"], request["module"])
            else:
                if verification is not None:
                    verification.spark.stop()
                answer = {"stopped": True}
        except Exception as failure:
            answer = {"failed": f"{type(failure).__name__}: {failure}", "trace": traceback.format_exc()}
        sys.stdout.write(MARK + json.dumps(answer) + "\n")
        sys.stdout.flush()
        if request["op"] == "stop":
            break


if __name__ == "__main__":
    main()
