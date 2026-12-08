"""The few things done to Delta tables directly: versions, commit history, restore, and retrying what lost a race."""
from __future__ import annotations

import re
import time
from typing import Callable, TypeVar

from delta import DeltaTable
from pyspark.errors import AnalysisException

from .errors import RestoreRefused, VersionVacuumed

T = TypeVar("T")
MARKER_CONF = "spark.databricks.delta.commitInfo.userMetadata"


def marker(job: str, run: str) -> str:
    """What the write wrapper writes into every commit it makes, so a rollback can tell its own commits from others'."""
    return f"migrt:{job}:{run}"


def is_conflict(exc: BaseException) -> bool:
    text = f"{type(exc).__name__} {exc}"
    return any(word in text for word in ("ConcurrentAppend", "ConcurrentDelete", "ConcurrentTransaction", "MetadataChanged",
                                         "ProtocolChanged", "ConcurrentWrite", "DELTA_CONCURRENT"))


def is_dropped_block(exc: BaseException) -> bool:
    """Spark's own race: a task that reads a cached block while it is being unpersisted fails with this. Delta unpersists a
    table's cached state when a newer version of the table is installed, so it takes two threads using one table."""
    return re.search(r"Block rdd_\d+_\d+ does not exist", str(exc)) is not None


def retrying(fn: Callable[[], T], attempts: int = 12, is_lost_race: Callable[[BaseException], bool] = is_conflict) -> T:
    """Run `fn` again when it lost a race: by default, a Delta commit that another committer got in ahead of."""
    for attempt in range(attempts):
        try:
            return fn()
        except Exception as exc:
            if not is_lost_race(exc) or attempt == attempts - 1:
                raise
            time.sleep(0.05 * (attempt + 1))
    raise AssertionError("unreachable")


def version(spark, table: str) -> int:
    return int(DeltaTable.forName(spark, table).history(1).collect()[0]["version"])


def table_id(spark, table: str) -> str | None:
    """The identity of a Delta table, which a table dropped and created again does not keep; None if there is none."""
    if not spark.catalog.tableExists(table):
        return None
    try:
        return spark.sql(f"DESCRIBE DETAIL {table}").collect()[0]["id"]
    except AnalysisException:                       # something else has the name now, such as a view
        return None


# VACUUM only records that it ran: it changes no data, so it is not another writer's commit.
NOT_WRITES = ("VACUUM START", "VACUUM END")


def commits_after(spark, table: str, start: int) -> list[tuple[int, str | None]]:
    rows = (DeltaTable.forName(spark, table).history().where(f"version > {start}")
            .select("version", "userMetadata", "operation").collect())
    return sorted((int(r["version"]), r["userMetadata"]) for r in rows if r["operation"] not in NOT_WRITES)


def check_restorable(spark, table: str, to_version: int, mine: str) -> None:
    """Refuse, before anything is restored, if a commit since `to_version` was not made by `mine` or if VACUUM removed
    files `to_version` needs."""
    foreign = [v for v, who in commits_after(spark, table, to_version) if who != mine]
    if foreign:
        raise RestoreRefused(table, to_version, foreign)
    missing = missing_files(spark, table, to_version)
    if missing:
        raise VersionVacuumed(table, to_version, f"Missing: {', '.join(sorted(missing)[:3])}.")


def missing_files(spark, table: str, to_version: int) -> list[str]:
    """The files of a table version that no longer exist; empty if all exist or the file system cannot be asked."""
    try:
        jvm, conf = spark._jvm, spark._jsc.hadoopConfiguration()
        files = spark.read.format("delta").option("versionAsOf", to_version).table(table).inputFiles()
        found = []
        for f in files:
            path = jvm.org.apache.hadoop.fs.Path(f)
            if not path.getFileSystem(conf).exists(path):
                found.append(f.rsplit("/", 1)[-1])
        return found
    except (AttributeError, NotImplementedError):
        # No JVM access (Spark Connect): the up-front check cannot run. The restore itself still refuses a missing file, and
        # `restore_all` then names the tables it had already restored; the transaction is flagged either way.
        return []


def restore(spark, table: str, to_version: int) -> None:
    try:
        DeltaTable.forName(spark, table).restoreToVersion(to_version)
    except Exception as exc:
        if "Not all files" in str(exc):
            raise VersionVacuumed(table, to_version) from exc
        raise
