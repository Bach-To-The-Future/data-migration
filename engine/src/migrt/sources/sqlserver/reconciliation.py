"""The SQL Server source's runner for reconciliation (spec "Reconciliation", Running both sides; "The testing module": each
source supplies runners that execute the original in the sandbox and return an observation, and compare nothing).

**The catalog slice.** The tables an artefact reads or writes, worked out by the parser's references (through the views
and functions it reads and the procedures it calls), with the parents its writes' checks read and the tables referencing
one it updates or deletes from, closed over foreign keys, each column with its vocabulary type from the source half of the type
mapping, and its keys, foreign keys and enabled check constraints. Nothing in it comes from generated code.

**Its own scratch database** for each verification, on the sandbox SQL Server, with the client database's collation and
compatibility level, built from the catalog alone: schemas, the user types the tables use, the tables with their primary
keys, unique constraints and indexes, check constraints and foreign keys, the database's sequences, and the originals of
the artefact and of every view, function, synonym and procedure it uses. Of triggers only the artefact's own is
recreated, when it is one. A database snapshot is taken once it is built, and the database is reverted to it before each
input; both are dropped when the runner is closed. An artefact that reads anything outside the extraction, or whose
tables cannot all be recreated, is not reconcilable locally: nothing is stubbed (ADR 0014).

**A procedure** is run by `EXEC`, and observed with every result set, its return value, its messages and errors, and the
after-state of the tables it reads or writes, those a write's checks read and those referencing one it updates or
deletes from.

**A trigger** is fired by the input's one statement on its table, and observed like a procedure. It is disabled while the
input's rows are loaded.

**Parameters** are passed from variables of their types, declared with the input's values; one the input leaves out is
not passed. The value each OUTPUT parameter that was passed ends with is read after the call.

**The client** is SqlClient with errors delivered as messages, so an error ends nothing SQL Server would not end. Every
observed statement is counted again by Extended Events (`sql_statement_completed`, and `sp_statement_completed` for the
statements inside a module, filtered to the runner's session): the client must have read as many rows as the server says
each statement returned, or the testing module has a defect. A procedure's statements that send the client no rows are
told from their text and take no part; a statement that failed is not counted, so each error excuses one result set.
"""
from __future__ import annotations

import dataclasses
import hashlib
import re
import time
import uuid
import xml.etree.ElementTree as ElementTree
from collections.abc import Iterable

from ...core import run_plan, writes
from ...core.catalog import CatalogObject, CatalogReader, Snapshot
from ...core.ir import VType
from ...core.testing.inputs import (CatalogSlice, Check, ColumnSpec, Dml, ForeignKey, ParameterSpec, TableSpec, TestInput,
                                    TriggerSpec)
from ...core.testing.layers import ClientDisagrees, NotBuilt, NotReconcilableLocally
from ...core.testing.observation import Column, Failure, Observation, ResultSet
from . import collations, lowering, names, parser, shape_export, shapes, types
from .connection import Connection, SqlServerError

SCRATCH_PREFIX = "migrt_reconcile_"
SOURCE = "sqlserver"
MODULE_KINDS = ("view", "scalar_function", "inline_function", "table_function", "procedure")
# The statements of the runner's own batches, which Extended Events also counts: each names one of these.
OWN, RETURNED, END = "__migrt_", "__migrt_return", "SELECT 0 AS [__migrt_end]"
# What builds reconciliation of what the runners do not do yet.
WIDER_RECONCILIATION = ("#52",)
EVENTS_TIMEOUT_SECONDS = 15.0
EVENTS_MEMORY_KB = 8192              # how much of a session's events the ring buffer holds; the server hands back 4 MB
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
    used: set[str] = dataclasses.field(default_factory=set)     # read or written, or read or acted on by a write's foreign keys


def _references(obj: CatalogObject) -> list[dict]:
    return obj.fact("references").value if obj.has_fact("references") else []


def _foreign_keys_of(table: CatalogObject) -> list[dict]:
    return table.fact("foreign_keys").value if table.has_fact("foreign_keys") else []


def _closure(snapshot: Snapshot, identity: str) -> _Closure:
    found = _Closure()
    reader = CatalogReader(snapshot, names.resolve)
    pending, seen, written = [identity], set(), set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        obj = snapshot.get(current)
        if obj.kind in MODULE_KINDS or obj.kind == "trigger":
            if obj.kind != "trigger":                 # a trigger is created after the tables, by the runner
                found.modules.append(current)
            if not (obj.has_fact("extractable") and obj.fact("extractable").value):
                found.problems.append(f"{current} has no readable source text, so it cannot be recreated")
                continue
            written |= run_plan.written_by(reader, current)
            made = []
            if obj.kind == "trigger":
                # The statement that fires it writes its table: an insert reads the parents, a delete the children.
                spec = trigger_of(snapshot, current)
                made = [(spec.table, event, None) for event in ("insert", "delete")
                        if event == "insert" or event in spec.events]
                pending.append(spec.table)
                found.used.add(spec.table)
                written.add(spec.table)
            if obj.has_fact("references_unavailable") and obj.fact("references_unavailable").value:
                found.problems.append(f"what {current} reads and writes is not known: "
                                      f"{obj.fact('references_unavailable').value}")
            for ref in _references(obj):
                if ref.get("namespace") not in (None, "object"):
                    continue
                target = ref.get("resolved")
                if ref.get("via") and snapshot.has(ref["via"]):
                    found.modules.append(ref["via"])                    # the synonym the name goes through
                if target is None or not snapshot.has(target):
                    found.problems.append(f"{current} reads {'.'.join(ref['name'])}, which is outside the extraction: "
                                          "extract it to reconcile this artefact")
                elif snapshot.get(target).kind in ("table",) + MODULE_KINDS:
                    pending.append(target)
                    if snapshot.get(target).kind == "table":
                        found.used.add(target)
                elif snapshot.get(target).kind != "sequence":           # every sequence is recreated
                    found.unbuilt.append(f"{current} reads {target}, a {snapshot.get(target).kind}, which "
                                         "reconciliation does not recreate yet")
            if obj.kind == "trigger" or obj.kind == "procedure" and any(r.get("write") for r in _references(obj)):
                made += writes.writes(lowering.lower_source(reader, current))
                reached = writes.referencing(snapshot, made)
                reached |= {t for t in writes.needed(snapshot, made)[0] if snapshot.has(t)}    # parents its checks read
                pending += sorted(reached)
                found.used |= reached
        elif obj.kind == "table":
            found.tables.append(current)
            for fk in _foreign_keys_of(obj):
                if snapshot.has(fk["references"]):
                    pending.append(fk["references"])
    for table in sorted(written & set(found.tables)):               # a write checks the table's foreign keys
        obj = snapshot.get(table)
        if why := _unfaithful(obj):
            found.problems.append(why)
        found.problems += [f"{table} has a foreign key to {fk['references']}, which is outside the extraction: extract it "
                           "to reconcile this artefact"
                           for fk in _foreign_keys_of(obj) if not snapshot.has(fk["references"])]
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
    """The tables `identity` reads or writes, closed over foreign keys, as the blind generator sees them."""
    return CatalogSlice(tuple(_table_spec(snapshot.get(t), snapshot) for t in _closure(snapshot, identity).tables))


def trigger_of(snapshot: Snapshot, identity: str) -> TriggerSpec:
    """A trigger's table and events, as the testing module drives them."""
    obj = snapshot.get(identity)
    fired = obj.fact("events").value
    return TriggerSpec(obj.fact("table").value, tuple(e for e in ("insert", "update", "delete") if e.upper() in fired))


# The catalog's `table_behaviour` values, in words.
BEHAVIOURS = {"system_versioned": "system versioning",
              "ignore_duplicate_keys": "a key or unique index that ignores duplicate keys (IGNORE_DUP_KEY)"}


def behaviours_of(table: CatalogObject) -> list[str]:
    """What SQL Server does with a table that neither sandbox reproduces."""
    found = table.fact("table_behaviour").value if table.has_fact("table_behaviour") else []
    return [BEHAVIOURS[b] for b in found]


def columns_not_described(table: CatalogObject) -> list[str]:
    """The kinds of column, of this source alone, that a table description does not carry yet."""
    columns = table.fact("columns").value if table.has_fact("columns") else []
    return ["a rowversion column"] if any(c.get("system_type") in ("timestamp", "rowversion") for c in columns) else []


def table_of(snapshot: Snapshot, identity: str) -> TableSpec:
    """One table, its columns in vocabulary types."""
    return _table_spec(snapshot.get(identity), snapshot)


def keys_left_out(snapshot: Snapshot, tables: Iterable[str]) -> list[tuple[str, str]]:
    """Each foreign key of `tables` that leaves the extraction, as (table, referenced table). The sandbox tables are
    built, and their rows generated, without it."""
    return [(t, fk["references"]) for t in sorted(tables) for fk in _foreign_keys_of(snapshot.get(t))
            if not snapshot.has(fk["references"])]


def tables_used(snapshot: Snapshot, identity: str) -> set[str]:
    """The tables `identity` reads or writes itself or through what it uses, those its writes' checks and actions read, and
    those referencing a table it updates or deletes from, without those only a foreign key reaches otherwise."""
    return _closure(snapshot, identity).used


def modules_used(snapshot: Snapshot, identity: str) -> list[str]:
    """The views, functions and procedures with readable text that `identity` reads or calls, directly or through
    others."""
    return [m for m in dict.fromkeys(_closure(snapshot, identity).modules)
            if m != identity and (found := snapshot.get(m)).kind in MODULE_KINDS
            and found.has_fact("extractable") and found.fact("extractable").value]


# What builds the recreating of memory-optimized objects in the sandbox.
MEMORY_OPTIMIZED_OBJECTS = ("#103",)


def _named(snapshot: Snapshot, identity: str) -> list[str]:
    return [r["resolved"] for r in _references(snapshot.get(identity)) if r.get("resolved")]


def _own_use(snapshot: Snapshot, identity: str) -> tuple[frozenset[str], set[str], set[str]]:
    """The members of `identity`'s cycle (itself alone outside one), the tables they read or write themselves, also
    through views, enabled triggers and foreign-key actions, and those of them they write. What a procedure or function
    outside the cycle uses is its own."""
    reader = CatalogReader(snapshot, names.resolve)

    def runs(current: str) -> frozenset[str]:
        return run_plan.runs_directly(reader, current, _named(snapshot, current))

    def through(current: str) -> list[str]:
        return [d for d in runs(current) if reader.kind_of(d) in ("view", "trigger")]

    members = run_plan.cycle_of(identity, runs)
    reached = set(members)
    for member in members:
        reached |= run_plan.everything_run(member, through)
    written = {d for current in reached for d in run_plan.written_by(reader, current)}
    if snapshot.get(identity).kind == "trigger":            # the statement that fires it writes its table
        written.add(trigger_of(snapshot, identity).table)
    used = {d for current in reached for d in _named(snapshot, current)} | written
    tables = {d for d in used if snapshot.has(d) and snapshot.get(d).kind == "table"}
    return members, tables, written & tables


def memory_optimized_use(snapshot: Snapshot, identity: str) -> NotReconcilableLocally | None:
    """Why `identity` cannot run in the sandbox for its memory-optimized objects, or None: the memory-optimized tables its
    statements can reach, the memory-optimized table types it takes or declares, and its own native compilation. The
    members of a cycle are one unit, so what any of them uses, each does.

    Read from the catalog's references alone, so it holds whether or not the artefact generates without manual work."""
    def optimized(found: str) -> bool:
        return snapshot.has(found) and snapshot.get(found).has_fact("memory_optimized", SOURCE)

    members, used, _ = _own_use(snapshot, identity)
    declared = {r["resolved"] for member in members for r in _references(snapshot.get(member))
                if r.get("namespace") == "type" and r["resolved"] and optimized(r["resolved"])}
    found = [f"its statements can reach the memory-optimized table {t}" for t in sorted(used) if optimized(t)]
    found += [f"it takes or declares the memory-optimized table type {t.removeprefix(names.TYPE_PREFIX)}"
              for t in sorted(declared)]
    found += [f"{member} is natively compiled" for member in sorted(members)
              if snapshot.get(member).has_fact("natively_compiled", SOURCE)]
    if not found:
        return None
    return NotReconcilableLocally("The sandbox does not recreate memory-optimized objects: " + "; ".join(found) + ".",
                                  MEMORY_OPTIMIZED_OBJECTS)


def _unfaithful(table: CatalogObject) -> str | None:
    if table.has_fact("recreatable") and not table.fact("recreatable").value:
        return f"{table.identity} cannot be recreated faithfully: its foreign keys reference tables outside the extraction"
    return None


def unrecreatable_use(snapshot: Snapshot, identity: str) -> NotReconcilableLocally | None:
    """Why `identity` cannot run in the sandbox for a table it writes that cannot be recreated as the client has it, or
    None. What only reads such a table runs: the table is created without the foreign keys that leave the extraction,
    which only a write would check. It is known before anything runs, and so before what the artefact waits for."""
    found = [why for t in sorted(_own_use(snapshot, identity)[2]) if (why := _unfaithful(snapshot.get(t)))]
    return NotReconcilableLocally("; ".join(found) + ".") if found else None


def _vocabulary(column: dict) -> dict:
    return {"vocabulary": types.from_column(column).to_json()}


def shape_of(snapshot: Snapshot, identity: str) -> tuple[Column, ...] | None:
    """The original's described result columns, or None where SQL Server could not describe them."""
    obj = snapshot.get(identity)
    for fact in ("columns", "result_shape"):
        if obj.has_fact(fact):
            return tuple(Column(c["name"], _vocabulary(c)) for c in obj.fact(fact).value)
    return None


# Types a variable cannot be declared with, and the one that holds the same values.
UNDECLARABLE = {"text": "varchar(max)", "ntext": "nvarchar(max)", "image": "varbinary(max)"}


def _parameter_columns(snapshot: Snapshot, identity: str) -> list[dict]:
    obj = snapshot.get(identity)
    return obj.fact("parameters").value if obj.kind == "procedure" else []


def parameters_of(snapshot: Snapshot, identity: str) -> tuple[ParameterSpec, ...]:
    """A procedure's parameters, as the blind generator sees them."""
    database = snapshot.get(snapshot.get(identity).fact("name_parts").value[0])
    default = collations.Label(database.fact("collation").value, collations.DEFAULT)
    return tuple(ParameterSpec(p["name"], types.from_column(p, default=default), p.get("default") is not None,
                               p["direction"] == "output", bool(p.get("nullable", True)))
                 for p in _parameter_columns(snapshot, identity))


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
    if t.name == "time_of_day":                 # SqlClient writes seven digits, or none
        whole, _, fraction = text.partition(".")
        digits = t.int_param("digits")
        return whole + (f".{fraction[:digits].ljust(digits, '0')}" if digits else "")
    return text


def _described(column: dict) -> VType:
    """A result column's type, from what the client is told of it."""
    name, size = column["system_type"], column["size"] or 0
    length = -1 if size >= 2**30 - 1 else size * (2 if name.startswith("n") else 1)
    return types.from_column({"system_type": name, "max_length": length, "precision": column["precision"],
                              "scale": column["scale"], "collation": None})


def _result_set(names_: list[str], kinds: list[VType], rows: list[tuple]) -> ResultSet:
    return ResultSet(tuple(Column(n, {"vocabulary": t.to_json()}) for n, t in zip(names_, kinds)),
                     tuple(tuple(canonical(t, v) for t, v in zip(kinds, row)) for row in rows))


def check_row_counts(client: list[int], server: list[int]) -> None:
    """The rows the client read for each statement against the rows Extended Events says each returned."""
    if client != server:
        raise ClientDisagrees(f"the client read {client} rows for its statements, and Extended Events counted {server}")


def check_module_row_counts(client: list[int], server: list[int], errors: int) -> None:
    """A module's result sets against the server's counts of the statements that send rows: the same, in order, but for
    at most one result set for each error, since a failed statement is not counted."""
    reached = {(0, 0)}                                  # (the next server count, errors used)
    for rows in client:
        reached = ({(at + 1, used) for at, used in reached if server[at:at + 1] == [rows]}
                   | {(at, used + 1) for at, used in reached if used < errors})
    if not any(at == len(server) for at, _ in reached):
        raise ClientDisagrees(f"the client read {client} rows for its result sets, and Extended Events counted {server} "
                              f"for the statements that send rows ({errors} errors)")


def _statement(text: str, level: int):
    """The parsed statement an event names, or None where its text is not a whole statement (a condition, say), which
    sends no rows."""
    for quoted_identifier in (True, False):
        try:
            tree = parser.parse("a statement", text, level, quoted_identifier).tree
        except parser.ParseFailed:
            continue
        return next((s for batch in tree.Batches for s in batch.Statements), None)
    return None


def _sends_rows(statement) -> bool:
    if statement is None:
        return False
    kind = str(statement.GetType().Name)
    if kind == "SelectStatement":
        elements = getattr(statement.QueryExpression, "SelectElements", None) or []
        return statement.Into is None and not any(e.GetType().Name == "SelectSetVariable" for e in elements)
    if kind in ("InsertStatement", "UpdateStatement", "DeleteStatement", "MergeStatement"):
        specification = getattr(statement, kind.replace("Statement", "Specification"))
        return specification.OutputClause is not None               # OUTPUT ... INTO is another clause
    return kind == "FetchCursorStatement" and not (statement.IntoVariables and statement.IntoVariables.Count)


def sent_row_counts(events: list[tuple[str, str, int, int]], level: int) -> list[int]:
    """Of a module's statements, as (event, text, rows, nest level), the counts of those that sent the client rows."""
    seen: list[tuple[int, int | None]] = []             # (nest level, rows sent to the client or None)
    for _, text, rows, nest in events:
        statement = _statement(text, level)
        if (statement is not None and str(statement.GetType().Name) == "InsertStatement"
                and str(statement.InsertSpecification.InsertSource.GetType().Name) == "ExecuteInsertSource"):
            while seen and seen[-1][0] > nest:          # INSERT ... EXEC keeps what its callee selected
                seen.pop()
        seen.append((nest, rows if _sends_rows(statement) else None))
    return [rows for _, rows in seen if rows is not None]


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
        self._level = level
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
            name = _q(tuple(snapshot.get(identity).fact('name_parts').value[1:]))
            self.procedure = snapshot.get(identity).kind == "procedure"
            self.trigger = snapshot.get(identity).kind == "trigger"
            self._used = sorted(closure.used)
            if self.procedure:
                self._procedure_name = name
                self._parameters = list(zip(_parameter_columns(snapshot, identity), parameters_of(snapshot, identity)))
            elif not self.trigger:
                self.query = f"SELECT * FROM {name}"
                self._result_types = self._describe()
        except BaseException:
            self.close()
            raise

    # ------------------------------------------------------------ building

    def _build(self, database: str, closure: _Closure) -> None:
        wanted = closure.tables + closure.modules
        used_types = {c["user_type"] for t in closure.tables for c in self._columns[t].values() if c.get("user_type")}
        # And the types the modules' parameters are declared with.
        artefact = self.snapshot.get(self.identity)
        trigger = artefact if artefact.kind == "trigger" else None
        used_types |= {r["resolved"] for m in [*closure.modules, *([self.identity] if trigger else [])]
                       for r in _references(self.snapshot.get(m))
                       if r.get("namespace") == "type" and r.get("resolved")}
        objects = [o for o in self.snapshot.objects if o.identity in set(wanted) | used_types
                   or (o.kind == "sequence" and o.identity.startswith(database + "."))]     # column defaults use them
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
            if trigger:
                failed = made.attempt(self.identity, lambda: shapes.creatable(trigger.fact("source_text").value),
                                      **shapes._module_settings(trigger))
                if failed is not None:
                    raise NotReconcilableLocally(f"the sandbox could not recreate {self.identity}: {failed}")
                conn.query(self._switch_trigger("DISABLE"))

    def _switch_trigger(self, to: str) -> str:
        schema, name = self.snapshot.get(self.identity).fact("name_parts").value[1:]
        table = self._name(self.snapshot.get(trigger_of(self.snapshot, self.identity).table))
        return f"{to} TRIGGER {_q((schema, name))} ON {table}"

    @staticmethod
    def _run(conn: Connection, statement: str, table: str) -> None:
        try:
            conn.query(statement)
        except SqlServerError as failed:
            raise NotReconcilableLocally(f"the sandbox could not recreate a constraint of {table}: {failed}") from None

    def _constraint_name(self, name: str | None, table: CatalogObject, kind: str, position: int) -> str:
        """A constraint's quoted name. A definition file may leave one unnamed (a server's catalog never does): it gets a
        name made from its place, so the same snapshot gives the same one."""
        place = f"{table.identity}/{kind}/{position}".encode("utf-8")
        return shapes.quote(name or f"migrt_unnamed_{hashlib.sha256(place).hexdigest()[:32]}")

    def _name(self, table: CatalogObject) -> str:
        return _q(tuple(table.fact("name_parts").value[1:]))

    def _constraints(self, table: CatalogObject) -> list[str]:
        name = self._name(table)
        out = []

        def keyed(columns: list[dict]) -> str:
            return ", ".join(f"{shapes.quote(c['name'])} {'DESC' if c['descending'] else 'ASC'}" for c in columns)

        primary = table.fact("primary_key").value if table.has_fact("primary_key") else None
        if primary:
            out.append(f"ALTER TABLE {name} ADD CONSTRAINT {self._constraint_name(primary['name'], table, 'primary', 0)} PRIMARY KEY "
                       f"{primary['index_type']} ({keyed(primary['columns'])})")
        for i, unique in enumerate(table.fact("unique_constraints").value if table.has_fact("unique_constraints")
                                   else []):
            out.append(f"ALTER TABLE {name} ADD CONSTRAINT {self._constraint_name(unique['name'], table, 'unique', i)} "
                       f"UNIQUE "
                       f"{unique['index_type']} ({keyed(unique['columns'])})")
        for index in table.fact("unique_indexes").value if table.has_fact("unique_indexes") else []:
            if index["enabled"]:
                include = (f" INCLUDE ({', '.join(shapes.quote(c) for c in index['included'])})"
                           if index["included"] else "")
                where = f" WHERE {index['filter']}" if index["filter"] else ""
                out.append(f"CREATE UNIQUE {index['index_type']} INDEX {shapes.quote(index['name'])} ON {name} "
                           f"({keyed(index['columns'])}){include}{where}")
        for i, check in enumerate(table.fact("check_constraints").value if table.has_fact("check_constraints") else []):
            trusted = "CHECK" if check["trusted"] else "NOCHECK"
            named = self._constraint_name(check["name"], table, "check", i)
            # A server's definition is in parentheses, and a definition file's need not be.
            out.append(f"ALTER TABLE {name} WITH {trusted} ADD CONSTRAINT {named} CHECK ({check['definition']})")
            if not check["enabled"]:
                out.append(f"ALTER TABLE {name} NOCHECK CONSTRAINT {named}")
        return out

    def _foreign_keys(self, table: CatalogObject) -> list[str]:
        name = self._name(table)
        out = []
        for i, fk in enumerate(table.fact("foreign_keys").value if table.has_fact("foreign_keys") else []):
            if not self.snapshot.has(fk["references"]):     # of a table only read: nothing here would check it
                continue
            parent = self._name(self.snapshot.get(fk["references"]))
            columns = ", ".join(shapes.quote(c) for c in fk["columns"])
            referenced = ", ".join(shapes.quote(c) for c in fk["referenced_columns"])
            trusted = "CHECK" if fk["trusted"] else "NOCHECK"
            named = self._constraint_name(fk["name"], table, "foreign", i)
            out.append(f"ALTER TABLE {name} WITH {trusted} ADD CONSTRAINT {named} FOREIGN KEY "
                       f"({columns}) REFERENCES {parent} ({referenced}) ON DELETE {fk['on_delete'].replace('_', ' ')} "
                       f"ON UPDATE {fk['on_update'].replace('_', ' ')}")
            if not fk["enabled"]:
                out.append(f"ALTER TABLE {name} NOCHECK CONSTRAINT {named}")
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
            if self.trigger:
                conn.query(self._switch_trigger("ENABLE"))
            spid = int(conn.query("SELECT @@SPID AS spid")[0]["spid"])
            events = _Events(self._master, spid)
            try:
                if self.procedure:
                    return self._observe_module(conn, events, *self._call(test_input.arguments))
                if self.trigger:
                    assert test_input.dml is not None
                    return self._observe_module(conn, events, self._statement_of(test_input.dml), [])
                found = conn.execute(self.query)
                counted = events.row_counts(self.query)
            finally:
                events.close()
        check_row_counts([len(rows) for _, rows in found.result_sets], counted)
        result_sets = tuple(_result_set(names_, self._result_types, rows) for names_, rows in found.result_sets)
        errors = [Failure(e.number, e.severity, e.state, e.text) for e in found.errors]
        return Observation(result_sets=result_sets, error=errors[0] if errors else None,
                           later_errors=tuple(errors[1:]), messages=tuple(found.messages), row_counts=tuple(counted))

    def _call(self, arguments: dict) -> tuple[str, list[tuple[str, VType]]]:
        """The batch that runs the procedure with `arguments` and then selects its return value and the OUTPUT
        parameters passed, and those parameters' names and types in that order."""
        declared, passed = [f"DECLARE @{RETURNED} int;"], []
        selected, outputs = [f"@{RETURNED} AS [{RETURNED}]"], []
        for i, (column, spec) in enumerate(self._parameters):
            if spec.name not in arguments:
                continue
            variable = f"@{OWN}p{i}"
            kind = UNDECLARABLE.get(column["system_type"]) or _declared(column)
            declared.append(f"DECLARE {variable} {kind} = {literal(column, arguments[spec.name])};")
            passed.append(f"{spec.name} = {variable}{' OUTPUT' if spec.output else ''}")
            if spec.output:
                selected.append(f"{variable} AS [{OWN}out{i}]")
                outputs.append((spec.name, spec.type))
        call = f"EXEC @{RETURNED} = {self._procedure_name} {', '.join(passed)}".rstrip() + ";"
        return "\n".join([*declared, call, f"SELECT {', '.join(selected)};"]), outputs

    def _statement_of(self, dml: Dml) -> str:
        """The one statement that fires a trigger, affecting the rows `dml` gives."""
        name = self._name(self.snapshot.get(dml.table))
        columns = self._columns[dml.table]
        given = ", ".join(shapes.quote(c) for c in dml.columns)
        if dml.event == "insert":
            if not dml.rows:
                return f"INSERT INTO {name} ({given}) SELECT {given} FROM {name} WHERE 1 = 0;"
            values = ", ".join("(" + ", ".join(literal(columns[c], v) for c, v in zip(dml.columns, row)) + ")"
                               for row in dml.rows)
            return f"INSERT INTO {name} ({given}) VALUES {values};"
        matches = ["(" + " AND ".join(f"{shapes.quote(c)} = {literal(columns[c], v)}" for c, v in zip(dml.key, row)) + ")"
                   for row in dml.rows]
        where = " OR ".join(matches) or "1 = 0"
        if dml.event == "delete":
            return f"DELETE FROM {name} WHERE {where};"
        assigned = []
        for i, column in enumerate(dml.columns, start=len(dml.key)):
            declared = columns[column]
            # A CASE of bare NULLs has no type, so a NULL is given the column's.
            cases = " ".join(f"WHEN {match} THEN "
                             + (f"CAST(NULL AS {_declared(declared)})" if row[i] is None else literal(declared, row[i]))
                             for match, row in zip(matches, dml.rows))
            assigned.append(f"{shapes.quote(column)} = " + (f"CASE {cases} END" if cases else shapes.quote(column)))
        return f"UPDATE {name} SET {', '.join(assigned)} WHERE {where};"

    def _observe_module(self, conn: Connection, events: "_Events", query: str,
                        outputs: list[tuple[str, VType]]) -> Observation:
        found = conn.execute(query, describe=True)
        conn.query(END)
        statements = events.module_statements()
        counted = [rows for _, _, rows, _ in statements]
        sets, columns, return_value = found.result_sets, found.columns, None
        output_values: dict = {}
        if sets and sets[-1][0][:1] == [RETURNED]:      # not there where an error ended the batch
            return_value, *values = sets[-1][1][0]
            output_values = {name: {"value": canonical(t, v), "type": {"vocabulary": t.to_json()}}
                     for (name, t), v in zip(outputs, values)}
            sets, columns = sets[:-1], columns[:-1]
        check_module_row_counts([len(rows) for _, rows in sets], sent_row_counts(statements, self._level),
                                len(found.errors))
        errors = [Failure(e.number, e.severity, e.state, e.text) for e in found.errors]
        return Observation(
            result_sets=tuple(_result_set(n, [_described(c) for c in of], rows)
                              for (n, rows), of in zip(sets, columns)),
            error=errors[0] if errors else None, later_errors=tuple(errors[1:]), messages=tuple(found.messages),
            row_counts=tuple(counted), return_value=return_value, output_parameters=output_values,
            after_state={table: self._table_state(conn, table) for table in self._used})

    def _table_state(self, conn: Connection, table: str) -> ResultSet:
        columns = [c for c in self._columns[table].values() if not c.get("computed")]
        selected = ", ".join(shapes.quote(c["name"]) for c in columns)
        found = conn.query(f"SELECT {selected} FROM {self._name(self.snapshot.get(table))}")
        state = _result_set([c["name"] for c in columns], [types.from_column(c) for c in columns],
                            [tuple(row[c["name"]] for c in columns) for row in found])
        return ResultSet(state.columns, tuple(sorted(state.rows, key=repr)))     # a table has no order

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


def _too_many_statements() -> NotBuilt:
    return NotBuilt("The procedure runs more statements than the testing module can count the rows of, so its result sets "
                    "cannot be checked against the server.", WIDER_RECONCILIATION)


class _Events:
    """An Extended Events session counting the rows of each statement one session runs."""

    def __init__(self, master, spid: int):
        self.master, self.name = master, f"migrt_reconcile_xe_{uuid.uuid4().hex[:12]}"
        with master() as conn:
            counted = f"WHERE (sqlserver.session_id = {int(spid)})"
            conn.query(f"CREATE EVENT SESSION {shapes.quote(self.name)} ON SERVER "
                       f"ADD EVENT sqlserver.sql_statement_completed({counted}), "
                       f"ADD EVENT sqlserver.sp_statement_completed(SET collect_statement = (1) {counted}) "
                       f"ADD TARGET package0.ring_buffer (SET max_events_limit = (0), max_memory = ({EVENTS_MEMORY_KB})) "
                       f"WITH (MAX_DISPATCH_LATENCY = 1 SECONDS, EVENT_RETENTION_MODE = NO_EVENT_LOSS)")
            conn.query(f"ALTER EVENT SESSION {shapes.quote(self.name)} ON SERVER STATE = START")

    def row_counts(self, statement: str) -> list[int]:
        """The row counts of the events for `statement`, once the server has dispatched them."""
        return [rows for _, text, rows, _ in self._until(statement) if text == statement.strip()]

    def module_statements(self) -> list[tuple[str, str, int, int]]:
        """The events of every statement before the runner's `END` batch, without the runner's own and without the
        automatic creation of statistics."""
        found = self._until(END)
        last = next(i for i, (_, text, _, _) in enumerate(found) if text == END)
        return [(event, text, rows, nest) for event, text, rows, nest in found[:last]
                if not text.startswith("SELECT StatMan(") and not (event == "sql_statement_completed" and OWN in text)]

    def _until(self, statement: str) -> list[tuple[str, str, int, int]]:
        """Every event so far, as (event, statement, rows, nest level), once one for `statement` has been dispatched."""
        deadline = time.monotonic() + EVENTS_TIMEOUT_SECONDS
        while True:
            with self.master() as conn:
                rows = conn.query("SELECT CAST(t.target_data AS nvarchar(max)) AS data FROM sys.dm_xe_session_targets t "
                                  "JOIN sys.dm_xe_sessions s ON s.address = t.event_session_address "
                                  "WHERE s.name = @name AND t.target_name = 'ring_buffer'", {"name": self.name})
            events = []
            if rows and rows[0]["data"]:
                try:
                    buffer = ElementTree.fromstring(rows[0]["data"])
                except ElementTree.ParseError:
                    raise _too_many_statements() from None
                # More than the buffer, or what the server hands back of it, can hold: the counts would be incomplete.
                if (buffer.get("truncated", "0") != "0"
                        or int(buffer.get("totalEventsProcessed", "0")) > len(buffer.findall("event"))):
                    raise _too_many_statements()
                for event in buffer.iter("event"):
                    data = {d.get("name"): d.findtext("value") for d in event.iter("data")}
                    events.append((event.get("name"), (data.get("statement") or "").strip(),
                                   int(data.get("row_count") or 0), int(data.get("nest_level") or 0)))
            if any(text == statement.strip() for _, text, _, _ in events):
                return events
            if time.monotonic() > deadline:
                raise EventsUnavailable(f"Extended Events reported no event for the observed statement within "
                                        f"{EVENTS_TIMEOUT_SECONDS:.0f} seconds")
            time.sleep(0.25)

    def close(self) -> None:
        with self.master() as conn:
            conn.query(f"IF EXISTS (SELECT 1 FROM sys.server_event_sessions WHERE name = N'{self.name}') "
                       f"DROP EVENT SESSION {shapes.quote(self.name)} ON SERVER")

