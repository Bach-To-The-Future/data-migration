"""PROTOTYPE (issue #84): the two sides of one verification, with timings per phase and tracing.

`Source` is the engine's SQL Server runner with a table-valued parameter and an instrumented copy of the procedure.
`Target` drives `target_child.py`, the engine's PySpark runner process with the same additions.
"""
from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid

import common
import trace_sql
from common import Case, Timings, source_reconciliation, shapes
from migrt.core.testing.observation import Observation

MARK = "MIGRT-RESPONSE "


class Source(source_reconciliation.Runner):
    def __init__(self, case: Case, timings: Timings | None = None):
        self.case, self.timings = case, timings if timings is not None else Timings()
        with self.timings.of("source_setup"):
            super().__init__(common.address(), case.snapshot, case.identity)
        for table, columns in self._columns.items():
            for name in case.clr_columns(table):
                columns.pop(name, None)
        self.tables = case.without_clr(self.tables)
        with self._scratch.connect() as conn:
            # EXECUTE AS OWNER takes the server permission sp_trace_generateevent needs, unless the database is trusted.
            conn.query(f"ALTER DATABASE {shapes.quote(self.database)} SET TRUSTWORTHY ON")
            self.definition = conn.query("SELECT OBJECT_DEFINITION(OBJECT_ID(@name)) AS text",
                                         {"name": self._procedure_name})[0]["text"]
            self.sequences = {f"{r['schema_name']}.{r['name']}": [int(r["next"]), int(r["step"])] for r in conn.query(
                "SELECT SCHEMA_NAME(schema_id) AS schema_name, name, CAST(current_value AS bigint) AS next, "
                "CAST(increment AS bigint) AS step FROM sys.sequences")}
        # TRUSTWORTHY was set after the snapshot was taken, and a revert would undo it.
        with self._master() as master:
            master.query(f"DROP DATABASE {shapes.quote(self._snapshot_name)}")
        self._take_snapshot()
        self.instrumented: dict[str, trace_sql.Instrumented] = {}
        self._events = None

    # ------------------------------------------------------------ the table-valued parameter

    def _call(self, arguments: dict) -> tuple[str, list]:
        table = self.case.definition.table_parameter
        if table is None:
            return super()._call(arguments)
        column = next(c for c, _ in self._parameters if c["name"] == table)
        schema = self.case.identity.split(".")[1]                  # the type is in the procedure's own schema
        kind = f"{shapes.quote(schema)}.{shapes.quote(column['declared_type'])}"
        kept, self._parameters = self._parameters, [(c, s) for c, s in self._parameters if s.name != table]
        try:
            batch, outputs = super()._call(arguments)
        finally:
            self._parameters = kept
        rows = ", ".join(f"({int(v)})" for v in arguments[table].split(",") if v)
        fill = f"DECLARE @__migrt_t {kind};\n" + (f"INSERT INTO @__migrt_t VALUES {rows};\n" if rows else "")
        passed = f"{table} = @__migrt_t"
        head, _, tail = batch.partition(f"EXEC @{source_reconciliation.RETURNED} = {self._procedure_name}")
        call = f"EXEC @{source_reconciliation.RETURNED} = {self._procedure_name} {passed}"
        tail = tail if tail.lstrip().startswith(";") else "," + tail
        return fill + head + call + tail, outputs

    # ------------------------------------------------------------ observing

    def observe(self, test_input, mode: str | None = None) -> Observation:
        """`mode`: None for the original as it is; "iter" or "stmt" for the instrumented copy, checkpointing once per
        loop iteration or after every statement inside loops too."""
        timings = self.timings
        prefix = "source" if mode is None else f"source_{mode}"
        with timings.of(f"{prefix}_total"):
            with timings.of(f"{prefix}_reset"):
                self._revert()
            with self._scratch.connect() as conn:
                with timings.of(f"{prefix}_load"):
                    self._load(conn, test_input)
                if mode is None:
                    spid = int(conn.query("SELECT @@SPID AS spid")[0]["spid"])
                    with timings.of(f"{prefix}_events_open"):
                        events = source_reconciliation._Events(self._master, spid)
                    execute = conn.execute

                    def timed(*args, **kwargs):
                        with timings.of(f"{prefix}_call"):
                            return execute(*args, **kwargs)

                    conn.execute = timed
                    try:
                        with timings.of(f"{prefix}_observe"):
                            return self._observe_procedure(conn, events, test_input.arguments)
                    finally:
                        events.close()
                return self._traced(conn, test_input, mode, prefix)

    def _traced(self, conn, test_input, mode: str, prefix: str) -> Observation:
        if mode not in self.instrumented:
            with self.timings.of("instrument"):
                self.instrumented[mode] = trace_sql.instrument(self.definition, self._level, mode, self.case)
        copy = self.instrumented[mode]
        conn.query(copy.text)
        session = f"migrt_spike_{uuid.uuid4().hex[:10]}"
        spid = int(conn.query("SELECT @@SPID AS spid")[0]["spid"])
        with self.timings.of(f"{prefix}_events_open"):
            with self._master() as master:
                master.query(f"CREATE EVENT SESSION {session} ON SERVER ADD EVENT sqlserver.user_event("
                             f"WHERE sqlserver.session_id = {spid}) ADD TARGET package0.event_file("
                             f"SET filename = N'{session}.xel', max_file_size = (200)) "
                             "WITH (MAX_DISPATCH_LATENCY = 1 SECONDS, EVENT_RETENTION_MODE = NO_EVENT_LOSS)")
                master.query(f"ALTER EVENT SESSION {session} ON SERVER STATE = START")
        try:
            with self.timings.of(f"{prefix}_call"):
                query, outputs = self._call(test_input.arguments)
                found = conn.execute(query, describe=True)
            with self.timings.of(f"{prefix}_collect"):
                with self._master() as master:
                    master.query(f"ALTER EVENT SESSION {session} ON SERVER STATE = STOP")
                    self.checkpoints, self.trace_bytes = trace_sql.read(master, session)
        finally:
            with self._master() as master:
                master.query(f"DROP EVENT SESSION {session} ON SERVER")
        with self.timings.of(f"{prefix}_observe"):
            sets, columns, returned = found.result_sets, found.columns, None
            if sets and sets[-1][0][:1] == [source_reconciliation.RETURNED]:
                returned = sets[-1][1][0][0]
                sets, columns = sets[:-1], columns[:-1]
            errors = [source_reconciliation.Failure(e.number, e.severity, e.state, e.text) for e in found.errors]
            return Observation(
                result_sets=tuple(source_reconciliation._result_set(
                    n, [source_reconciliation._described(c) for c in of], rows) for (n, rows), of in zip(sets, columns)),
                error=errors[0] if errors else None, return_value=returned, messages=tuple(found.messages),
                after_state={table: self._table_state(conn, table) for table in self._used})


class Target:
    def __init__(self, case: Case, sequences: dict, timings: Timings | None = None):
        self.case, self.timings = case, timings if timings is not None else Timings()
        self.root = tempfile.mkdtemp(prefix="spike_target_")
        self._log = open(os.path.join(self.root, "spark.log"), "wb")
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join([str(case.out), str(common.HERE), str(common.ROOT / "engine" / "src"),
                                             env.get("PYTHONPATH", "")])
        (case.out / "generated" / "sequences.py").write_text(f"SEQUENCES = {sequences!r}\n", encoding="utf-8")
        with self.timings.of("target_setup"):
            self._process = subprocess.Popen([sys.executable, str(common.HERE / "target_child.py")],
                                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._log, env=env,
                                             cwd=str(case.out), text=True, encoding="utf-8")
            tables = case.target_tables()
            self._call({"op": "start", "warehouse": os.path.join(self.root, "warehouse"),
                        "jar": os.environ["MIGRT_SPARK_CATALOG_JAR"], "label": "spike", "module": case.module,
                        "function": case.function, "state_table": "migrt_state.state",
                        "parameters": case.generated_parameters,
                        "settings": str(case.out / "settings.json"), "errors": str(case.out / "error-mapping.json"),
                        "tables": [{"name": list(t.name), "columns": [list(c) for c in t.columns],
                                    "identity": t.identity} for t in tables]})

    def _call(self, request: dict) -> dict:
        self._process.stdin.write(json.dumps(request) + "\n")
        self._process.stdin.flush()
        for line in self._process.stdout:
            if line.startswith(MARK):
                answer = json.loads(line[len(MARK):])
                if "failed" in answer:
                    raise RuntimeError(f"{answer['failed']}\n{answer.get('trace', '')}")
                return answer
        self._log.flush()
        with open(os.path.join(self.root, "spark.log"), encoding="utf-8", errors="replace") as log:
            raise RuntimeError("the target's process ended: " + log.read()[-4000:])

    def observe(self, test_input, *, reload: str = "all", trace: str | None = None, cached: bool = False,
                module: str | None = None) -> tuple[Observation, dict]:
        started = time.perf_counter()
        answer = self._call({"op": "observe", "input": test_input.to_json(), "reload": reload, "trace": trace,
                             "cached": cached, "module": module})
        total = time.perf_counter() - started
        prefix = "target" if trace is None else f"target_{trace}" + ("_cached" if cached else "")
        self.timings.setdefault(f"{prefix}_total", []).append(total)
        for phase, seconds in answer["timings"].items():
            self.timings.setdefault(f"{prefix}_{phase}", []).append(seconds)
        return Observation.from_json(answer["observation"]), answer

    def ended(self) -> bool:
        return self._process.poll() is not None

    def close(self) -> None:
        if self._process.poll() is None:
            try:
                self._process.stdin.write(json.dumps({"op": "stop"}) + "\n")
                self._process.stdin.flush()
                self._process.wait(timeout=120)
            except (OSError, subprocess.TimeoutExpired):
                self._process.kill()
        self._log.close()


@dataclasses.dataclass
class Sides:
    case: Case
    source: Source
    target: Target

    def close(self) -> None:
        self.target.close()
        self.source.close()
        self.case.close()


def open_sides(name: str, timings: Timings | None = None) -> Sides:
    timings = timings if timings is not None else Timings()
    case = Case(name, timings)
    case.generated_parameters = [
        {"name": p.name, "python_name": p.name.lstrip("@"),
         "spark_type": "table" if p.name == case.definition.table_parameter
         else common.target_reconciliation.types.mapping(p.type).ddl,
         "direction": "output" if p.output else "input"} for p in case.all_parameters]
    source = Source(case, timings)
    target = Target(case, source.sequences, timings)
    return Sides(case, source, target)
