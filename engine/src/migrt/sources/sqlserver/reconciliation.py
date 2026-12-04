"""The SQL Server source's runner for reconciliation (spec "Reconciliation", Running both sides; "The testing module": each
source supplies runners that execute the original in the sandbox and return an observation, and compare nothing).

**The catalog slice.** The tables an artefact reads, worked out by the parser's references (through the views and
functions it reads), closed over foreign keys, each column with its vocabulary type from the source half of the type
mapping, and its keys, foreign keys and enabled check constraints. Nothing in it comes from generated code.

**Its own scratch database** for each verification, on the sandbox SQL Server, with the client database's collation and
compatibility level, built from the catalog alone: schemas, the user types the tables use, the tables with their primary
keys, unique constraints and indexes, check constraints and foreign keys, and the originals of the artefact and of every
view and function it reads. A database snapshot is taken once it is built, and the database is reverted to it before each
input; both are dropped when the runner is closed. An artefact that reads anything outside the extraction, or whose
tables cannot all be recreated, is not reconcilable locally: nothing is stubbed (ADR 0014).

**The client** is SqlClient with errors delivered as messages, so an error ends nothing SQL Server would not end. Every
observed statement is counted again by Extended Events (`sql_statement_completed`, filtered to the runner's session): the
client must have read as many rows as the server says each statement returned, or the testing module has a defect.
"""
from __future__ import annotations

import dataclasses
import re
import time
import uuid
import xml.etree.ElementTree as ElementTree

from ...core.catalog import CatalogObject, Snapshot
from ...core.ir import VType
from ...core.testing.inputs import CatalogSlice, Check, ColumnSpec, ForeignKey, TableSpec, TestInput
from ...core.testing.layers import ClientDisagrees, NotBuilt, NotReconcilableLocally
from ...core.testing.observation import Column, Failure, Observation, ResultSet
from . import shape_export, shapes, types
from .connection import Connection, SqlServerError

SCRATCH_PREFIX = "migrt_reconcile_"
SOURCE = "sqlserver"
MODULE_KINDS = ("view", "scalar_function", "inline_function", "table_function")
# What builds reconciliation of objects other than tables, views and functions.
WIDER_RECONCILIATION = ("#52",)
EVENTS_TIMEOUT_SECONDS = 15.0
BRACKETED = re.compile(r"\[((?:[^\]]|\]\])+)\]")
DESCRIBE = """SELECT name, system_type_name, max_length, precision, scale, collation_name, is_nullable
FROM sys.dm_exec_describe_first_result_set(@query, NULL, 0) ORDER BY column_ordinal"""


# ---------------------------------------------------------------------------- the catalog slice

@dataclasses.dataclass
class _Closure:
    tables: list[str] = dataclasses.field(default_factory=list)
    modules: list[str] = dataclasses.field(default_factory=list)
    problems: list[str] = dataclasses.field(default_factory=list)       # outside the extraction: never stubbed
    unbuilt: list[str] = dataclasses.field(default_factory=list)        # what reconciliation does not recreate yet


def _closure(snapshot: Snapshot, identity: str) -> _Closure:
    found = _Closure()
    pending, seen = [identity], set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        obj = snapshot.get(current)
        if obj.kind in MODULE_KINDS:
            found.modules.append(current)
            if not (obj.has_fact("extractable") and obj.fact("extractable").value):
                found.problems.append(f"{current} has no readable source text, so it cannot be recreated")
                continue
            for ref in obj.fact("references").value if obj.has_fact("references") else []:
                if ref.get("namespace") not in (None, "object"):
                    continue
                target = ref.get("resolved")
                if target is None or not snapshot.has(target):
                    found.problems.append(f"{current} reads {'.'.join(ref['name'])}, which is outside the extraction: "
                                          "extract it to reconcile this artefact")
                elif snapshot.get(target).kind in ("table",) + MODULE_KINDS:
                    pending.append(target)
                else:
                    found.unbuilt.append(f"{current} reads {target}, a {snapshot.get(target).kind}, which "
                                         "reconciliation does not recreate yet")
        elif obj.kind == "table":
            found.tables.append(current)
            if obj.has_fact("recreatable") and not obj.fact("recreatable").value:
                found.problems.append(f"{current} cannot be recreated faithfully: its foreign keys reference tables "
                                      "outside the extraction")
            for fk in obj.fact("foreign_keys").value if obj.has_fact("foreign_keys") else []:
                if snapshot.has(fk["references"]):
                    pending.append(fk["references"])
                else:
                    found.problems.append(f"{current} has a foreign key to {fk['references']}, which is outside the "
                                          "extraction: extract it to reconcile this artefact")
    found.tables.sort()
    found.modules.sort()
    return found


def _table_spec(obj: CatalogObject, snapshot: Snapshot) -> TableSpec:
    catalog_columns = obj.fact("columns").value
    known = {c["name"] for c in catalog_columns}
    columns = tuple(ColumnSpec(c["name"], types.from_column(c), bool(c["nullable"]),
                               (int(c["identity_seed"]), int(c["identity_increment"])) if c.get("identity") else None,
                               bool(c.get("computed")))
                    for c in catalog_columns)
    keys: list[tuple[str, ...]] = []
    primary = obj.fact("primary_key").value if obj.has_fact("primary_key") else None
    if primary:
        keys.append(tuple(c["name"] for c in primary["columns"]))
    for unique in obj.fact("unique_constraints").value if obj.has_fact("unique_constraints") else []:
        keys.append(tuple(c["name"] for c in unique["columns"]))
    for index in obj.fact("unique_indexes").value if obj.has_fact("unique_indexes") else []:
        if index["enabled"]:
            keys.append(tuple(c["name"] for c in index["columns"]))
    foreign_keys = tuple(ForeignKey(tuple(fk["columns"]), fk["references"], tuple(fk["referenced_columns"]))
                         for fk in (obj.fact("foreign_keys").value if obj.has_fact("foreign_keys") else [])
                         if snapshot.has(fk["references"]))
    checks = tuple(Check(c["name"], (c["column"],) if c["column"] else _columns_read(c["definition"], known))
                   for c in (obj.fact("check_constraints").value if obj.has_fact("check_constraints") else [])
                   if c["enabled"])
    return TableSpec(obj.identity, columns, tuple(dict.fromkeys(keys)), foreign_keys, checks)


def _columns_read(definition: str, known: set[str]) -> tuple[str, ...]:
    """The columns a table-level check reads: SQL Server stores its definition with every column name bracketed."""
    return tuple(dict.fromkeys(n.replace("]]", "]") for n in BRACKETED.findall(definition) if n.replace("]]", "]") in known))


def slice_of(snapshot: Snapshot, identity: str) -> CatalogSlice:
    """The tables `identity` reads, closed over foreign keys, as the blind generator sees them."""
    return CatalogSlice(tuple(_table_spec(snapshot.get(t), snapshot) for t in _closure(snapshot, identity).tables))


def _vocabulary(column: dict) -> dict:
    return {"vocabulary": types.from_column(column).to_json()}


def shape_of(snapshot: Snapshot, identity: str) -> tuple[Column, ...] | None:
    """The original's described result columns, or None where SQL Server could not describe them."""
    obj = snapshot.get(identity)
    for fact in ("columns", "result_shape"):
        if obj.has_fact(fact):
            return tuple(Column(c["name"], _vocabulary(c)) for c in obj.fact(fact).value)
    return None


# ---------------------------------------------------------------------------- values as T-SQL

def _declared(column: dict) -> str:
    try:
        return shapes._builtin(column)
    except shapes._Cannot as cannot:
        raise NotReconcilableLocally(f"column {column['name']}: {cannot}") from None


def literal(column: dict, text: str | None) -> str:
    """A canonical value as a T-SQL expression of the column's type."""
    if text is None:
        return "NULL"
    t = types.from_column(column)
    if t.name == "boolean":
        return {"true": "1", "false": "0"}[text]
    if t.name == "binary":
        return f"CAST(0x{text} AS {_declared(column)})"
    return f"CAST(N'{text.replace(chr(39), chr(39) * 2)}' AS {_declared(column)})"


def canonical(t: VType, value) -> str | None:
    """A value SqlClient read, as the canonical text of its vocabulary type."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, bytes):
        return value.hex()
    text = str(value)
    if t.name == "date":
        return text[:10]
    if t.name == "guid":
        return text.lower()
    return text


def check_row_counts(client: list[int], server: list[int]) -> None:
    """The rows the client read for each statement against the rows Extended Events says each returned."""
    if client != server:
        raise ClientDisagrees(f"the client read {client} rows for its statements, and Extended Events counted {server}")


# ---------------------------------------------------------------------------- the runner

def environment(address: shapes.SandboxAddress, image: str | None) -> dict:
    """The versions this side runs on: the image the sandbox declares it runs (None where it was not declared, since
    the server cannot say), and the version and update level the server reports of itself."""
    with Connection(address.host, address.port, address.login, address.password, "master") as master:
        found = master.query("SELECT CAST(SERVERPROPERTY('ProductVersion') AS nvarchar(128)) AS version, "
                             "CAST(SERVERPROPERTY('ProductUpdateLevel') AS nvarchar(128)) AS level")[0]
    version = found["version"] + (f" {found['level']}" if found["level"] else "")
    return {"sql_server_image": image, "sql_server_version": version}


def _q(identity_parts: tuple[str, str]) -> str:
    return f"{shapes.quote(identity_parts[0])}.{shapes.quote(identity_parts[1])}"


class Runner:
    """A verification's SQL Server side: its own scratch database, reverted to a snapshot before each input."""

    def __init__(self, address: shapes.SandboxAddress, snapshot: Snapshot, identity: str, *, image: str | None = None):
        self.address, self.snapshot, self.identity = address, snapshot, identity
        self.image = image
        closure = _closure(snapshot, identity)
        if closure.problems:
            raise NotReconcilableLocally("; ".join(closure.problems))
        if closure.unbuilt:
            raise NotBuilt("; ".join(closure.unbuilt), WIDER_RECONCILIATION)
        database = snapshot.get(snapshot.get(identity).fact("name_parts").value[0])
        level = int(database.fact("compatibility_level", SOURCE).value)
        if level < shapes.LOWEST_LEVEL:
            raise NotReconcilableLocally(f"compatibility level {level} is below {shapes.LOWEST_LEVEL}, which no sandbox "
                                         "accepts (ADR 0015)")
        self.tables = slice_of(snapshot, identity)
        self._columns = {t: {c["name"]: c for c in snapshot.get(t).fact("columns").value} for t in closure.tables}
        self._scratch = shapes._Scratch(address, None, prefix=SCRATCH_PREFIX)
        self.database = self._scratch.name
        described = f"collation {database.fact('collation').value}, compatibility level {level}"
        self._snapshot_name = self.database + "_snapshot"
        self._made = False
        self._scratch.create(database.fact("collation").value, level)
        self._made = True
        try:
            self._build(database.identity, closure)
            self._take_snapshot()
            self.environment = environment(address, image)
            # No per-run name: the same inputs give the same verdict.
            self.where = (f"sandbox SQL Server {self.environment['sql_server_version']}, a scratch database of its own: "
                          f"{described}")
            self.query = f"SELECT * FROM {_q(tuple(snapshot.get(identity).fact('name_parts').value[1:]))}"
            self._result_types = self._describe()
        except BaseException:
            self.close()
            raise

    # ------------------------------------------------------------ building

    def _build(self, database: str, closure: _Closure) -> None:
        wanted = closure.tables + closure.modules
        used_types = {c["user_type"] for t in closure.tables for c in self._columns[t].values() if c.get("user_type")}
        objects = [o for o in self.snapshot.objects if o.identity in set(wanted) | used_types]
        with self._scratch.connect() as conn:
            made = shapes._recreate(conn, database, objects, faithful=True)
            missing = [f"{i}: {made.not_recreated.get(i, 'not created')}" for i in wanted if i not in made.created]
            if missing:
                raise NotReconcilableLocally("the sandbox could not recreate " + "; ".join(missing))
            for table in closure.tables:
                for statement in self._constraints(self.snapshot.get(table)):
                    self._run(conn, statement, table)
            for table in closure.tables:
                for statement in self._foreign_keys(self.snapshot.get(table)):
                    self._run(conn, statement, table)

    @staticmethod
    def _run(conn: Connection, statement: str, table: str) -> None:
        try:
            conn.query(statement)
        except SqlServerError as failed:
            raise NotReconcilableLocally(f"the sandbox could not recreate a constraint of {table}: {failed}") from None

    def _name(self, table: CatalogObject) -> str:
        return _q(tuple(table.fact("name_parts").value[1:]))

    def _constraints(self, table: CatalogObject) -> list[str]:
        name = self._name(table)
        out = []

        def keyed(columns: list[dict]) -> str:
            return ", ".join(f"{shapes.quote(c['name'])} {'DESC' if c['descending'] else 'ASC'}" for c in columns)

        primary = table.fact("primary_key").value if table.has_fact("primary_key") else None
        if primary:
            out.append(f"ALTER TABLE {name} ADD CONSTRAINT {shapes.quote(primary['name'])} PRIMARY KEY "
                       f"{primary['index_type']} ({keyed(primary['columns'])})")
        for unique in table.fact("unique_constraints").value if table.has_fact("unique_constraints") else []:
            out.append(f"ALTER TABLE {name} ADD CONSTRAINT {shapes.quote(unique['name'])} UNIQUE "
                       f"{unique['index_type']} ({keyed(unique['columns'])})")
        for index in table.fact("unique_indexes").value if table.has_fact("unique_indexes") else []:
            if index["enabled"]:
                include = (f" INCLUDE ({', '.join(shapes.quote(c) for c in index['included'])})"
                           if index["included"] else "")
                where = f" WHERE {index['filter']}" if index["filter"] else ""
                out.append(f"CREATE UNIQUE {index['index_type']} INDEX {shapes.quote(index['name'])} ON {name} "
                           f"({keyed(index['columns'])}){include}{where}")
        for check in table.fact("check_constraints").value if table.has_fact("check_constraints") else []:
            trusted = "CHECK" if check["trusted"] else "NOCHECK"
            out.append(f"ALTER TABLE {name} WITH {trusted} ADD CONSTRAINT {shapes.quote(check['name'])} CHECK "
                       f"{check['definition']}")
            if not check["enabled"]:
                out.append(f"ALTER TABLE {name} NOCHECK CONSTRAINT {shapes.quote(check['name'])}")
        return out

    def _foreign_keys(self, table: CatalogObject) -> list[str]:
        name = self._name(table)
        out = []
        for fk in table.fact("foreign_keys").value if table.has_fact("foreign_keys") else []:
            parent = self._name(self.snapshot.get(fk["references"]))
            columns = ", ".join(shapes.quote(c) for c in fk["columns"])
            referenced = ", ".join(shapes.quote(c) for c in fk["referenced_columns"])
            trusted = "CHECK" if fk["trusted"] else "NOCHECK"
            out.append(f"ALTER TABLE {name} WITH {trusted} ADD CONSTRAINT {shapes.quote(fk['name'])} FOREIGN KEY "
                       f"({columns}) REFERENCES {parent} ({referenced}) ON DELETE {fk['on_delete'].replace('_', ' ')} "
                       f"ON UPDATE {fk['on_update'].replace('_', ' ')}")
            if not fk["enabled"]:
                out.append(f"ALTER TABLE {name} NOCHECK CONSTRAINT {shapes.quote(fk['name'])}")
        return out

    def _master(self) -> Connection:
        a = self.address
        return Connection(a.host, a.port, a.login, a.password, "master")

    def _take_snapshot(self) -> None:
        with self._scratch.connect() as conn:
            files = conn.query("SELECT name, physical_name FROM sys.database_files WHERE type = 0")
        spec = ", ".join(f"(NAME = {shapes.quote(f['name'])}, FILENAME = N'{self._snapshot_file(f)}')" for f in files)
        with self._master() as master:
            master.query(f"CREATE DATABASE {shapes.quote(self._snapshot_name)} ON {spec} AS SNAPSHOT OF "
                         f"{shapes.quote(self.database)}")

    def _snapshot_file(self, file: dict) -> str:
        folder = file["physical_name"].replace("\\", "/").rsplit("/", 1)[0]
        return f"{folder}/{self._snapshot_name}_{file['name']}.ss".replace("'", "''")

    def _describe(self) -> list[VType]:
        with self._scratch.connect() as conn:
            rows = conn.query(DESCRIBE, {"query": self.query})
        out = []
        for r in rows:
            base = shape_export.base_type(r["system_type_name"])
            if base is None:
                raise ValueError(f"SQL Server described a column of type {r['system_type_name']!r}")
            out.append(types.from_column({"system_type": base, "max_length": int(r["max_length"]),
                                          "precision": int(r["precision"]), "scale": int(r["scale"]),
                                          "collation": r["collation_name"]}))
        return out

    # ------------------------------------------------------------ the generator's check constraints

    def accept(self, table: str, rows: list[dict]) -> list[set[str]]:
        """For each candidate row, the enabled check constraints of `table` it fails (a check fails only when FALSE)."""
        obj = self.snapshot.get(table)
        checks = [c for c in obj.fact("check_constraints").value if c["enabled"]] if obj.has_fact("check_constraints") else []
        if not checks or not rows:
            return [set() for _ in rows]
        columns = [c for c in self._columns[table].values() if not c.get("computed")]
        values = ",\n".join(f"({i}, " + ", ".join(literal(c, row[c["name"]]) for c in columns) + ")"
                            for i, row in enumerate(rows))
        tests = ", ".join(f"CASE WHEN NOT ({c['definition']}) THEN 1 ELSE 0 END" for c in checks)
        alias = ", ".join(["[__row]"] + [shapes.quote(c["name"]) for c in columns])
        with self._scratch.connect() as conn:
            found = conn.execute(f"SELECT {tests} FROM (VALUES {values}) AS v({alias}) ORDER BY v.[__row]")
        if found.errors:
            raise SqlServerError(found.errors)
        [(_, results)] = found.result_sets
        return [{c["name"] for c, failed in zip(checks, r) if failed} for r in results]

    # ------------------------------------------------------------ observing

    def _revert(self) -> None:
        db = shapes.quote(self.database)
        with self._master() as master:
            master.query(f"ALTER DATABASE {db} SET SINGLE_USER WITH ROLLBACK IMMEDIATE")
            try:
                master.query(f"RESTORE DATABASE {db} FROM DATABASE_SNAPSHOT = N'{self._snapshot_name}'")
            finally:
                master.query(f"ALTER DATABASE {db} SET MULTI_USER")

    def _load(self, conn: Connection, test_input: TestInput) -> None:
        for table, rows in test_input.tables.items():
            if not rows.rows:
                continue
            name = self._name(self.snapshot.get(table))
            columns = [self._columns[table][c] for c in rows.columns]
            identity = any(c.get("identity") for c in columns)
            header = f"INSERT INTO {name} ({', '.join(shapes.quote(c['name']) for c in columns)}) VALUES\n"
            for start in range(0, len(rows.rows), 500):
                values = ",\n".join("(" + ", ".join(literal(c, v) for c, v in zip(columns, row)) + ")"
                                    for row in rows.rows[start:start + 500])
                batch = header + values
                if identity:
                    batch = f"SET IDENTITY_INSERT {name} ON;\n{batch};\nSET IDENTITY_INSERT {name} OFF;"
                conn.query(batch)

    def observe(self, test_input: TestInput) -> Observation:
        self._revert()
        with self._scratch.connect() as conn:
            self._load(conn, test_input)
            spid = int(conn.query("SELECT @@SPID AS spid")[0]["spid"])
            events = _Events(self._master, spid)
            try:
                found = conn.execute(self.query)
                counted = events.row_counts(self.query)
            finally:
                events.close()
        check_row_counts([len(rows) for _, rows in found.result_sets], counted)
        result_sets = tuple(ResultSet(tuple(Column(n, {"vocabulary": t.to_json()}) for n, t in zip(names_, self._result_types)),
                                      tuple(tuple(canonical(t, v) for t, v in zip(self._result_types, row)) for row in rows))
                            for names_, rows in found.result_sets)
        errors = [Failure(e.number, e.severity, e.state, e.text) for e in found.errors]
        return Observation(result_sets=result_sets, error=errors[0] if errors else None,
                           later_errors=tuple(errors[1:]), messages=tuple(found.messages), row_counts=tuple(counted))

    def close(self) -> None:
        if not self._made:
            return
        self._made = False
        with self._master() as master:
            master.query(f"IF DB_ID(N'{self._snapshot_name}') IS NOT NULL DROP DATABASE {shapes.quote(self._snapshot_name)}")
        self._scratch.drop()


class EventsUnavailable(RuntimeError):
    """Extended Events gave no event for an observed statement in time: the sandbox, not the client, failed, and
    nothing is decided."""


class _Events:
    """An Extended Events session counting the rows of each statement one session runs."""

    def __init__(self, master, spid: int):
        self.master, self.name = master, f"migrt_reconcile_xe_{uuid.uuid4().hex[:12]}"
        with master() as conn:
            conn.query(f"CREATE EVENT SESSION {shapes.quote(self.name)} ON SERVER "
                       f"ADD EVENT sqlserver.sql_statement_completed(ACTION(sqlserver.session_id) "
                       f"WHERE (sqlserver.session_id = {int(spid)})) ADD TARGET package0.ring_buffer "
                       f"WITH (MAX_DISPATCH_LATENCY = 1 SECONDS, EVENT_RETENTION_MODE = NO_EVENT_LOSS)")
            conn.query(f"ALTER EVENT SESSION {shapes.quote(self.name)} ON SERVER STATE = START")

    def row_counts(self, statement: str) -> list[int]:
        """The row counts of the events for `statement`, once the server has dispatched them."""
        deadline = time.monotonic() + EVENTS_TIMEOUT_SECONDS
        while True:
            with self.master() as conn:
                rows = conn.query("SELECT CAST(t.target_data AS nvarchar(max)) AS data FROM sys.dm_xe_session_targets t "
                                  "JOIN sys.dm_xe_sessions s ON s.address = t.event_session_address "
                                  "WHERE s.name = @name AND t.target_name = 'ring_buffer'", {"name": self.name})
            counts = []
            if rows and rows[0]["data"]:
                for event in ElementTree.fromstring(rows[0]["data"]).iter("event"):
                    data = {d.get("name"): d.findtext("value") for d in event.iter("data")}
                    if (data.get("statement") or "").strip() == statement.strip():
                        counts.append(int(data["row_count"] or 0))
            if counts:
                return counts
            if time.monotonic() > deadline:
                raise EventsUnavailable(f"Extended Events reported no event for the observed statement within "
                                        f"{EVENTS_TIMEOUT_SECONDS:.0f} seconds")
            time.sleep(0.25)

    def close(self) -> None:
        with self.master() as conn:
            conn.query(f"IF EXISTS (SELECT 1 FROM sys.server_event_sessions WHERE name = N'{self.name}') "
                       f"DROP EVENT SESSION {shapes.quote(self.name)} ON SERVER")

