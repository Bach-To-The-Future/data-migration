"""What the blind generator reads and writes (spec "Reconciliation", Data generation).

It reads a **catalog slice**: the tables an artefact reads, closed over foreign keys, each column with its vocabulary
type. A source builds the slice from its catalog; nothing in it is derived from generated code (ADR 0005).

It writes a **test input**: one document per input, rows per table and a procedure's arguments, every value in the
canonical text of its vocabulary type, so one document loads on any source and target. The comparison never reads it.

Canonical text, by vocabulary type (None is NULL):

| Type | Text |
|---|---|
| integer | decimal digits with an optional minus sign |
| boolean | `true` or `false` |
| decimal(p, s), money | a decimal point and exactly s digits after it (4 for money) |
| float | Python's shortest round-trip text of the value |
| date | `YYYY-MM-DD` |
| local_timestamp | `YYYY-MM-DDTHH:MM:SS`, and `.` with the fractional digits the type keeps |
| string | the value itself; a fixed-length string padded with spaces to its length |
| binary | lowercase hex |
| guid | lowercase `8-4-4-4-12` hex |
| xml | the document's text |
"""
from __future__ import annotations

import dataclasses
import json

from ..ir import VType


@dataclasses.dataclass(frozen=True)
class ColumnSpec:
    name: str
    type: VType
    nullable: bool
    identity: tuple[int, int] | None = None      # (seed, increment): the engine numbers the rows
    computed: bool = False                       # the engine computes it: never part of an input


@dataclasses.dataclass(frozen=True)
class ForeignKey:
    columns: tuple[str, ...]
    references: str                              # the referenced table's identity
    referenced_columns: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class Check:
    """A check constraint, opaque to the core: the source evaluates it. `columns` are the ones it reads."""
    name: str
    columns: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class TableSpec:
    identity: str
    columns: tuple[ColumnSpec, ...]
    keys: tuple[tuple[str, ...], ...] = ()       # the primary key, unique constraints and unique indexes
    foreign_keys: tuple[ForeignKey, ...] = ()
    checks: tuple[Check, ...] = ()

    def column(self, name: str) -> ColumnSpec:
        return next(c for c in self.columns if c.name == name)


@dataclasses.dataclass(frozen=True)
class CatalogSlice:
    tables: tuple[TableSpec, ...]

    def table(self, identity: str) -> TableSpec | None:
        return next((t for t in self.tables if t.identity == identity), None)


@dataclasses.dataclass(frozen=True)
class ParameterSpec:
    name: str                                    # as declared, with `@`
    type: VType
    has_default: bool
    output: bool
    nullable: bool = True


@dataclasses.dataclass(frozen=True)
class TableRows:
    columns: tuple[str, ...]
    rows: tuple[tuple[str | None, ...], ...]


@dataclasses.dataclass(frozen=True)
class TriggerSpec:
    table: str                                   # the table whose statements fire it
    events: tuple[str, ...]                      # of "insert", "update", "delete", in that order


@dataclasses.dataclass(frozen=True)
class Dml:
    """The one statement that fires a trigger. An insert gives `columns` and a row of values for each; an update's rows are
    the values of `key` then the new values of `columns`; a delete's rows are the values of `key`."""
    table: str
    event: str
    columns: tuple[str, ...]
    key: tuple[str, ...]
    rows: tuple[tuple[str | None, ...], ...]


@dataclasses.dataclass(frozen=True)
class TestInput:
    """One input: the seed it was generated from, its role ("visible" or "holdout" for a seed, "static" for the static
    check's empty tables), the rows of each table, in the order they load (parents before children), the arguments
    by parameter name (a parameter left out has none), and for a trigger the statement to run on the loaded tables."""
    __test__ = False                             # not a pytest class

    seed: int
    role: str
    tables: dict[str, TableRows]
    arguments: dict[str, str | None] = dataclasses.field(default_factory=dict)
    dml: Dml | None = None

    def to_json(self) -> str:
        return json.dumps({"seed": self.seed, "role": self.role, "arguments": self.arguments,
                           "tables": [{"table": name, "columns": list(t.columns), "rows": [list(r) for r in t.rows]}
                                      for name, t in self.tables.items()],
                           **({"dml": dataclasses.asdict(self.dml)} if self.dml else {})}, ensure_ascii=False)

    @staticmethod
    def from_json(text: str) -> "TestInput":
        data = json.loads(text)
        dml = data.get("dml")
        if dml:
            dml = Dml(dml["table"], dml["event"], tuple(dml["columns"]), tuple(dml["key"]),
                      tuple(tuple(r) for r in dml["rows"]))
        return TestInput(data["seed"], data["role"],
                         {t["table"]: TableRows(tuple(t["columns"]), tuple(tuple(r) for r in t["rows"]))
                          for t in data["tables"]}, data.get("arguments", {}), dml)


def fraction_digits(t: VType) -> int:
    """The fractional digits of seconds a local timestamp keeps: 3 on the 1/300-second grid, none when it rounds to the
    minute, else as many as its type says."""
    rounding = t.str_param("rounding")
    if rounding == "1/300 second":
        return 3
    return 0 if rounding == "minute" else int(rounding.split(" ", 1)[0])


def empty_input(tables: CatalogSlice) -> TestInput:
    """Every table of the slice with no rows."""
    return TestInput(0, "static", {t.identity: TableRows(tuple(c.name for c in t.columns if not c.computed), ())
                                   for t in tables.tables})
