"""The PySpark target's runner for reconciliation (spec "Reconciliation", Running both sides; "The testing module": each
target supplies a runner that executes generated code and returns an observation, and compares nothing).

Each verification has its own Spark session and warehouse directory, in a process of its own (`runner_process`), so no
two verifications share a session, a table or an imported module of the delivered project. The process registers the
catalog plugin for every Unity Catalog catalog the tables live in (ADR 0028), creates the tables with the Spark types the
type mapping gives, reloads them for each input with the rows shuffled across several files by the seed, opens the
support library's session state as a job would, calls the delivered entry point and observes its result, and for a
procedure the after-state of the tables. Everything is dropped with the runner.
"""
from __future__ import annotations

import dataclasses
import importlib
import importlib.metadata
import json
import os
import pathlib
import platform
import shutil
import subprocess
import sys
import tempfile

from ...core.ir import VType
from ...core.testing.inputs import CatalogSlice, ParameterSpec, TestInput
from ...core.testing.layers import NotBuilt
from ...core.testing.observation import Observation
from . import names as target_names, types

MARK = "MIGRT-RESPONSE "
STATE_TABLE = "migrt_state.state"
WIDER_RECONCILIATION = ("#52",)            # what builds the target tables this runner cannot build yet
COMPANION_COLUMNS = ("#87",)               # and what builds a type that needs a companion column
TABLE_DESCRIPTIONS = ("#122",)             # and what describes a table's checks, defaults and triggers
TABLE_BEHAVIOURS = ("#272",)               # and what reproduces system versioning and IGNORE_DUP_KEY
START_TIMEOUT_SECONDS = 600


@dataclasses.dataclass(frozen=True)
class TargetTable:
    identity: str
    name: tuple[str, str, str]                          # catalog, schema, table, as Unity Catalog names them
    columns: tuple[tuple[str, str, bool], ...]          # (name, Spark type, nullable)


def target_tables(tables: CatalogSlice, adjusted: target_names.Names) -> list[TargetTable]:
    """The target tables of a catalog slice: Unity Catalog names from the recorded name adjustments, column types from
    the type mapping. A computed column, or one the mapping gives no plain Spark type, cannot be built yet."""
    out = []
    for table in tables.tables:
        columns = []
        for c in table.columns:
            if c.computed:
                raise NotBuilt(f"{table.identity}.{c.name} is a computed column, which the target's sandbox tables "
                               "do not reproduce yet", WIDER_RECONCILIATION)
            mapped = types.mapping(c.type)
            if mapped is None or mapped.companion_column:
                raise NotBuilt(f"{table.identity}.{c.name} is of type {c.type.name}, which has no plain Spark column "
                               "type for the sandbox's tables yet",
                               COMPANION_COLUMNS if mapped else WIDER_RECONCILIATION)
            columns.append((c.name, mapped.ddl, c.nullable))
        out.append(TargetTable(table.identity, adjusted.table_parts(table.identity), tuple(columns)))
    return out


def check_parameters(parameters: tuple[ParameterSpec, ...]) -> None:
    """Raises NotBuilt for a parameter the runner cannot pass yet: one of a type the mapping gives no plain Spark type."""
    for p in parameters:
        mapped = types.mapping(p.type)
        if mapped is None or mapped.companion_column:
            raise NotBuilt(f"{p.name} is of type {p.type.name}, which reconciliation cannot pass to a procedure yet",
                           COMPANION_COLUMNS if mapped else WIDER_RECONCILIATION)


def same_type(source: dict, target: dict) -> bool:
    """The type mapping, as comparison uses it: a source column's vocabulary type against the Spark type observed."""
    if "vocabulary" not in source or "spark" not in target:
        return False
    mapped = types.mapping(VType.from_json(source["vocabulary"]))
    return mapped is not None and mapped.ddl == target["spark"]


def environment() -> dict:
    """The versions this side runs on, as this interpreter has them: the runner's process is started from it."""
    return {"spark": importlib.metadata.version("pyspark"), "delta": importlib.metadata.version("delta-spark"),
            "python": platform.python_version(),
            "support_library": importlib.import_module("migrt_spark.config").VERSION}


class RunnerFailed(Exception):
    """The runner's process failed: a defect of the runner or its sandbox, never an observation."""


class Runner:
    """A verification's PySpark side."""

    def __init__(self, project: pathlib.Path, module: str, function: str, tables: list[TargetTable], *,
                 settings: pathlib.Path | None = None, errors: pathlib.Path | None = None, label: str = "",
                 parameters: list[dict] | None = None):
        jar = os.environ.get("MIGRT_SPARK_CATALOG_JAR")
        if not jar:
            raise RunnerFailed("MIGRT_SPARK_CATALOG_JAR is not set: the runner needs the catalog plugin the toolbox image "
                               "builds (ADR 0028)")
        self.root = pathlib.Path(tempfile.mkdtemp(prefix=f"migrt_reconcile_{label}_"))
        self.warehouse = str(self.root / "warehouse")
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(p for p in (str(project), env.get("PYTHONPATH", "")) if p)
        self._log = open(self.root / "spark.log", "wb")
        self._process: subprocess.Popen | None = subprocess.Popen(
            [sys.executable, "-m", "migrt.targets.pyspark.runner_process"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=self._log, env=env, cwd=str(project), text=True, encoding="utf-8")
        try:
            started = self._call({"op": "start", "warehouse": self.warehouse, "jar": jar, "label": label,
                        "module": module, "function": function, "state_table": STATE_TABLE,
                        "parameters": parameters or [],
                        "settings": str(settings) if settings else None, "errors": str(errors) if errors else None,
                        "tables": [{"name": list(t.name), "columns": [list(c) for c in t.columns],
                                    "identity": t.identity} for t in tables]})
            self.environment = started["environment"]
            # No per-run path: the same inputs give the same verdict.
            self.where = (f"local Spark {self.environment['spark']} with Delta {self.environment['delta']}, a session "
                          "and warehouse of its own")
        except BaseException:
            self.close()
            raise

    def _call(self, request: dict) -> dict:
        process = self._process
        if process is None or process.stdin is None or process.stdout is None:
            raise RunnerFailed("the runner is closed")
        process.stdin.write(json.dumps(request) + "\n")
        process.stdin.flush()
        for line in process.stdout:
            if line.startswith(MARK):
                answer = json.loads(line[len(MARK):])
                if "failed" in answer:
                    raise RunnerFailed(f"{answer['failed']}\n{answer.get('trace', '')}")
                return answer
        raise RunnerFailed("the runner's process ended: " + self._log_tail())

    def _log_tail(self) -> str:
        self._log.flush()
        return (self.root / "spark.log").read_text(encoding="utf-8", errors="replace")[-4000:]

    def observe(self, test_input: TestInput) -> Observation:
        return Observation.from_json(self._call({"op": "observe", "input": test_input.to_json()})["observation"])

    def close(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            try:
                if process.poll() is None and process.stdin is not None:
                    process.stdin.write(json.dumps({"op": "stop"}) + "\n")
                    process.stdin.flush()
                process.wait(timeout=120)
            except (OSError, subprocess.TimeoutExpired):
                process.kill()
                process.wait()
        self._log.close()
        shutil.rmtree(self.root, ignore_errors=True)
