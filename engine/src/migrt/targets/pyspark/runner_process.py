"""The process of one PySpark verification (reconciliation.Runner starts it): its own Spark session and warehouse.

It reads one JSON request per line and answers each on a line starting with `MIGRT-RESPONSE `. It imports nothing of the
engine: only Spark, Delta, the support library the delivered project imports, and the delivered project itself.

- `start`: the Spark session (Delta, the catalog plugin for each Unity Catalog catalog, ADR 0028), the tables, the state
  table, and the entry point imported from the project.
- `observe`: reload every table from the input's canonical text, rows shuffled by the seed across several files; open the
  session state as a job would, with the project's table descriptions and identity counters that continue from the
  loaded rows; call the entry point; return the observation in canonical text: a DataFrame as one result
  set, a procedure, called with the input's arguments, as its result sets, return code and OUTPUT parameters
  passed, with the messages and every table's after-state. An input with a statement (a trigger's) runs it through the
  write wrappers instead of calling the entry point, and the descriptions fire the triggers.
- `stop`: stop Spark and end.
"""
from __future__ import annotations

import datetime
import decimal
import importlib
import importlib.metadata
import json
import platform
import random
import sys
import time
import traceback

MARK = "MIGRT-RESPONSE "
FILES_PER_TABLE = 3


def quoted(parts) -> str:
    return ".".join("`" + p.replace("`", "``") + "`" for p in parts)


def to_python(ddl: str, text):
    """A canonical value as the Python value Spark takes for a column of this type."""
    if text is None:
        return None
    if ddl in ("tinyint", "smallint", "int", "bigint"):
        return int(text)
    if ddl.startswith("decimal"):
        return decimal.Decimal(text)
    if ddl == "boolean":
        return {"true": True, "false": False}[text]
    if ddl in ("double", "float"):
        return float(text)
    if ddl == "date":
        return datetime.date.fromisoformat(text)
    if ddl == "timestamp_ntz":
        whole, _, fraction = text.partition(".")
        return datetime.datetime.fromisoformat(whole + (f".{fraction[:6]}" if fraction else ""))
    if ddl == "binary":
        return bytes.fromhex(text)
    if ddl == "string":
        return text
    raise ValueError(f"the runner does not load values of Spark type {ddl} yet")


def canonical(value) -> str | None:
    """A value Spark returned, as canonical text."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, datetime.datetime):
        return value.strftime("%Y-%m-%dT%H:%M:%S.%f")
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    return str(value)


def expected_classes(ddl: str) -> tuple[type, ...]:
    """The Python classes a value of this Spark type has."""
    if ddl.startswith("decimal"):
        return (decimal.Decimal,)
    return {"tinyint": (int,), "smallint": (int,), "int": (int,), "bigint": (int,), "boolean": (bool,),
            "double": (float,), "float": (float,), "date": (datetime.date,), "timestamp_ntz": (datetime.datetime,),
            "binary": (bytes, bytearray), "string": (str,)}.get(ddl, ())


class Verification:
    def __init__(self, request: dict):
        from delta import configure_spark_with_delta_pip
        from pyspark.sql import SparkSession

        import migrt_spark

        self.request, self.count = request, 0
        self.tables = request["tables"]
        builder = (SparkSession.builder.master("local[2]").appName(f"migrt-reconcile-{request['label']}")
                   .config("spark.jars", request["jar"])
                   .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
                   .config("spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog")
                   .config("spark.sql.warehouse.dir", request["warehouse"])
                   .config("spark.sql.session.timeZone", "UTC")
                   .config("spark.sql.shuffle.partitions", "2")
                   .config("spark.ui.enabled", "false").config("spark.ui.showConsoleProgress", "false"))
        for catalog in sorted({t["name"][0] for t in self.tables}):
            builder = builder.config(f"spark.sql.catalog.{catalog}", "migrt.sandbox.ThreePartNames")
        self.spark = configure_spark_with_delta_pip(builder).getOrCreate()
        self.spark.sparkContext.setLogLevel("ERROR")
        for schema in sorted({tuple(t["name"][:2]) for t in self.tables}):
            self.spark.sql(f"CREATE NAMESPACE IF NOT EXISTS {quoted(schema)}")
        for t in self.tables:
            columns = ", ".join(f"{quoted([n])} {ddl}{'' if nullable else ' NOT NULL'}" for n, ddl, nullable in t["columns"])
            self.spark.sql(f"CREATE TABLE {quoted(t['name'])} ({columns}) USING delta")
        self.spark.sql(f"CREATE NAMESPACE IF NOT EXISTS {request['state_table'].split('.')[0]}")
        migrt_spark.create_state_table(self.spark, request["state_table"])
        self.entry = getattr(importlib.import_module(request["module"]), request["function"])
        try:
            self.described = importlib.import_module("generated.table_descriptions").TABLES
        except ModuleNotFoundError as missing:        # a project without descriptions: any write fails loudly
            if missing.name != "generated.table_descriptions":
                raise
            self.described = []

    def load(self, test_input: dict) -> None:
        from pyspark.sql import functions as F

        rows_by_table = {t["table"]: t for t in test_input["tables"]}
        shuffle = random.Random(test_input["seed"])
        for t in self.tables:
            given = rows_by_table.get(t["identity"], {"columns": [c[0] for c in t["columns"]], "rows": []})
            ddl = {n: d for n, d, _ in t["columns"]}
            position = {n: i for i, n in enumerate(given["columns"])}
            rows = [tuple(to_python(ddl[n], row[position[n]]) if n in position else None for n, _, _ in t["columns"])
                    for row in given["rows"]]
            shuffle.shuffle(rows)
            schema = ", ".join(f"{quoted([n])} {d}{'' if nullable else ' NOT NULL'}" for n, d, nullable in t["columns"])
            frame = self.spark.createDataFrame(rows, schema).repartition(FILES_PER_TABLE)
            frame.writeTo(quoted(t["name"])).overwrite(F.lit(True))
        self.identity_state()

    def identity_state(self) -> None:
        """The identity counters the loaded rows give on SQL Server: a loaded table continues after its last value, an
        empty one starts at its seed. Nothing is carried over from an earlier input."""
        from pyspark.sql import functions as F

        from migrt_spark.state import StateTable

        state = StateTable(self.spark, self.request["state_table"], time.time)
        state.delete("true")
        for spec in self.described:
            column = spec.identity_column
            if column is not None:
                pick = F.max if column.identity[1] > 0 else F.min
                last = self.spark.table(spec.target).agg(pick(F.col(quoted([column.name])))).collect()[0][0]
                if last is not None:
                    state.put("identity", spec.target, value=int(last))

    def result_set(self, frame) -> dict:
        fields = frame.schema.fields
        rows = frame.collect()
        return {"columns": [{"name": f.name, "type": {"spark": f.dataType.simpleString()}} for f in fields],
                "rows": [[canonical(v) for v in row] for row in rows]}

    def statement(self, dml: dict):
        """The input's statement, as a call of session state's write wrapper."""
        from pyspark.sql import functions as F

        table = next(t for t in self.tables if t["identity"] == dml["table"])
        name, ddl = quoted(table["name"]), {n: d for n, d, _ in table["columns"]}
        columns, key, rows = dml["columns"], dml["key"], dml["rows"]
        if dml["event"] == "insert":
            schema = ", ".join(f"{quoted([c])} {ddl[c]}" for c in columns)
            frame = self.spark.createDataFrame(
                [tuple(to_python(ddl[c], v) for c, v in zip(columns, row)) for row in rows], schema)
            return lambda ss: ss.insert(name, frame)

        def value(column: str, text):
            return F.unhex(F.lit(text)) if ddl[column] == "binary" else F.lit(text).cast(ddl[column])

        matches, where = [], F.lit(False)
        for row in rows:
            match = F.lit(True)
            for column, text in zip(key, row):
                match = match & (F.col(quoted([column])) == value(column, text))
            matches.append(match)
            where = where | match
        if dml["event"] == "delete":
            return lambda ss: ss.delete(name, where=where)
        assigned = {}
        for i, column in enumerate(columns, start=len(key)):
            new = F.col(quoted([column]))
            for match, row in reversed(list(zip(matches, rows))):
                new = F.when(match, value(column, row[i])).otherwise(new)
            assigned[column] = new
        return lambda ss: ss.update(name, set=assigned, where=where)

    def observe(self, test_input: dict) -> dict:
        import migrt_spark
        from migrt_spark.procedures import ProcedureResult
        from pyspark.sql import DataFrame

        self.load(test_input)
        self.count += 1
        write = self.statement(test_input["dml"]) if test_input.get("dml") else None
        observation: dict = {"result_sets": [], "error": None, "messages": [], "row_counts": [],
                             "output_parameters": {}, "return_value": None, "after_state": {}}
        ss = migrt_spark.SessionState.open(self.spark.newSession(), job=f"reconcile-{self.request['label']}",
                                           run=f"input-{self.count}", state_table=self.request["state_table"],
                                           tables=self.described,
                                           settings=self.request["settings"], errors=self.request["errors"])
        unobservable, procedure = None, write is not None
        given = test_input["arguments"]
        passed = [p for p in self.request["parameters"] if p["name"] in given]
        arguments = {p["python_name"]: to_python(p["spark_type"], given[p["name"]]) for p in passed}
        try:
            result = write(ss) if write else self.entry(ss, **arguments)
            if write:
                pass
            elif isinstance(result, DataFrame):
                observation["result_sets"].append(self.result_set(result))
            elif isinstance(result, ProcedureResult):
                procedure = True
                observation["result_sets"] = [self.result_set(r) for r in result.result_sets]
                observation["return_value"] = result.return_code
                for p in passed:
                    if p["direction"] != "output" or p["python_name"] not in result.outputs:
                        continue
                    value, ddl = result.outputs[p["python_name"]], p["spark_type"]
                    of_the_type = value is None or type(value) in expected_classes(ddl)     # exact: bool is not an int
                    observation["output_parameters"][p["name"]] = {
                        "value": canonical(value), "type": {"spark": ddl} if of_the_type else {"python": type(value).__name__}}
            else:
                unobservable = type(result).__name__
        except Exception as failure:          # an error of the generated code is part of what it did
            observation["error"] = {"number": getattr(failure, "number", None),
                                    "severity": getattr(failure, "severity", None),
                                    "state": getattr(failure, "state", None),
                                    "text": f"{type(failure).__name__}: {failure}"}
            observation["result_sets"] = []
            # a procedure that raised may have written first; only a view or a table function says it returns a DataFrame
            procedure = write is not None or self.entry.__annotations__.get("return") not in ("DataFrame", DataFrame)
        finally:
            observation["messages"] = list(ss.messages)
            ss.close()
        if unobservable is not None:          # the runner's limit, never the generated code's error
            raise TypeError(f"the entry point returned a {unobservable}; the runner observes DataFrames only so far, "
                            "and procedure results")
        if procedure:
            for t in self.tables:
                state = self.result_set(self.spark.read.table(quoted(t["name"])))
                state["rows"].sort(key=repr)    # a table has no order
                observation["after_state"][t["identity"]] = state
        return {"observation": json.dumps(observation)}


def main() -> None:
    verification = None
    for line in sys.stdin:
        request = json.loads(line)
        try:
            if request["op"] == "start":
                verification = Verification(request)
                import migrt_spark

                answer: dict = {"environment": {
                    "spark": verification.spark.version, "delta": importlib.metadata.version("delta-spark"),
                    "python": platform.python_version(), "support_library": migrt_spark.VERSION}}
            elif request["op"] == "observe":
                assert verification is not None, "observe before start"
                answer = verification.observe(json.loads(request["input"]))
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
