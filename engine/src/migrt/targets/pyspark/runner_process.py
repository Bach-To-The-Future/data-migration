"""The process of one PySpark verification (reconciliation.Runner starts it): its own Spark session and warehouse.

It reads one JSON request per line and answers each on a line starting with `MIGRT-RESPONSE `. It imports nothing of the
engine: only Spark, Delta, the support library the delivered project imports, and the delivered project itself.

- `start`: the Spark session (Delta, the catalog plugin for each Unity Catalog catalog, ADR 0028), the tables, the state
  table, and the entry point imported from the project.
- `observe`: reload every table from the input's canonical text, rows shuffled by the seed across several files; open the
  session state as a job would; call the entry point; return the observation in canonical text.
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

    def observe(self, test_input: dict) -> dict:
        import migrt_spark
        from pyspark.sql import DataFrame

        self.load(test_input)
        self.count += 1
        observation: dict = {"result_sets": [], "error": None, "messages": [], "row_counts": [],
                             "output_parameters": {}, "return_value": None, "after_state": {}}
        ss = migrt_spark.SessionState.open(self.spark.newSession(), job=f"reconcile-{self.request['label']}",
                                           run=f"input-{self.count}", state_table=self.request["state_table"],
                                           settings=self.request["settings"], errors=self.request["errors"])
        unobservable = None
        try:
            result = self.entry(ss)
            if isinstance(result, DataFrame):
                fields = result.schema.fields
                rows = result.collect()
                observation["result_sets"].append({
                    "columns": [{"name": f.name, "type": {"spark": f.dataType.simpleString()}} for f in fields],
                    "rows": [[canonical(v) for v in row] for row in rows]})
            else:
                unobservable = type(result).__name__
        except Exception as failure:          # an error of the generated code is part of what it did
            observation["error"] = {"number": getattr(failure, "number", None),
                                    "severity": getattr(failure, "severity", None),
                                    "state": getattr(failure, "state", None),
                                    "text": f"{type(failure).__name__}: {failure}"}
            observation["result_sets"] = []
        finally:
            ss.close()
        if unobservable is not None:          # the runner's limit, never the generated code's error
            raise TypeError(f"the entry point returned a {unobservable}; the runner observes DataFrames only so far")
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
