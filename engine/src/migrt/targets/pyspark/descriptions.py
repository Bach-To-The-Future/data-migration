"""The delivered project's table descriptions (`generated/table_descriptions.py`): what the write wrappers need of each
table the generated code writes, or that a write's constraint checks or referential actions read (ADR 0003).

A table a description cannot carry faithfully is left out rather than described partly, so a write to it fails loudly. So
is a table whose write would check or act on a left-out child table, and so on up the chain: the wrappers know of a child
only from its description, and would otherwise write with no check and no cascade. A left-out parent removes nothing: a
write that looks it up fails."""
from __future__ import annotations

import dataclasses
from typing import Callable

import migrt_spark

from ...core import writes
from ...core.catalog import CatalogObject, Snapshot
from ...core.testing import inputs
from . import types
from .names import Names

PATH = "generated/table_descriptions.py"
# The catalog's `table_behaviour` values, in words.
BEHAVIOURS = {"system_versioned": "system versioning", "ignore_duplicate_keys": "a key or unique index that ignores "
                                                                                "duplicate keys (IGNORE_DUP_KEY)"}


@dataclasses.dataclass(frozen=True)
class Described:
    specs: tuple[migrt_spark.TableSpec, ...]
    left_out: dict[str, str]        # identity -> why a table the writes need is not described
    not_carried: dict[str, str]     # identity -> what of it a description does not carry yet
    not_reproduced: dict[str, str]  # identity -> what SQL Server does with it that neither sandbox does
    text: str                       # the module's source


def _fact(obj: CatalogObject, name: str):
    return obj.fact(name).value if obj.has_fact(name) else None


def _not_carried(obj: CatalogObject, triggered: set[str]) -> list[str]:
    columns = _fact(obj, "columns") or []
    found = [(any(c["enabled"] for c in _fact(obj, "check_constraints") or []), "an enabled check constraint"),
             (obj.identity in triggered, "an enabled trigger"),
             (any(c.get("default") for c in columns), "a column default"),
             (any(c.get("computed") for c in columns), "a computed column"),
             (any(c.get("system_type") in ("timestamp", "rowversion") for c in columns), "a rowversion column"),
             (any(i["enabled"] and i["filter"] for i in _fact(obj, "unique_indexes") or []), "a filtered unique index")]
    return [what for there, what in found if there]


def _unmapped(table: inputs.TableSpec) -> bool:
    mapped = [types.mapping(c.type) for c in table.columns]
    return any(m is None or m.companion_column for m in mapped)


def _spec(obj: CatalogObject, table: inputs.TableSpec, collation: str, names: Names) -> migrt_spark.TableSpec:
    declared = {c["name"]: c for c in obj.fact("columns").value}
    columns = []
    for c in table.columns:
        mapped = types.mapping(c.type)
        assert mapped is not None
        columns.append(migrt_spark.Column(c.name, mapped.ddl, c.nullable, c.identity,
                                          collation=declared[c.name].get("collation")))

    def unique(found: dict, **kind) -> migrt_spark.Unique:
        return migrt_spark.Unique(found["name"], tuple(c["name"] for c in found["columns"]), **kind)

    primary = _fact(obj, "primary_key")
    uniques = [unique(primary, primary=True)] if primary else []
    uniques += [unique(u) for u in _fact(obj, "unique_constraints") or []]
    uniques += [unique(i, index=True) for i in _fact(obj, "unique_indexes") or [] if i["enabled"]]
    foreign_keys = tuple(migrt_spark.ForeignKey(fk["name"], tuple(fk["columns"]), names.table(fk["references"]),
                                                tuple(fk["referenced_columns"]), fk["on_delete"].replace("_", " "),
                                                fk["on_update"].replace("_", " "))
                         for fk in _fact(obj, "foreign_keys") or [] if fk["enabled"])
    database, schema, name = obj.fact("name_parts").value
    return migrt_spark.TableSpec(names.table(obj.identity), database, schema, name, tuple(columns), tuple(uniques),
                                 foreign_keys=foreign_keys, collation=collation)


def _render(specs: list[migrt_spark.TableSpec], left_out: dict[str, str]) -> str:
    listed = "".join(f"    {spec!r},\n" for spec in specs)
    notes = "".join(f"# Not described, so a write that needs it fails: {t!r}: {why!r}\n"      # repr: client names
                    for t, why in sorted(left_out.items()))
    return ('"""The tables the generated code writes, and those its writes read: pass them to\n'
            '`SessionState.open(tables=TABLES)`. Generated: never edit this file by hand."""\n'
            "from migrt_spark import Column, ForeignKey, TableSpec, Unique\n\n"
            f"{notes}TABLES: list[TableSpec] = [\n{listed}]\n")


def describe(snapshot: Snapshot, made: list[writes.Write], table_of: Callable[[str], inputs.TableSpec],
             names: Names) -> Described:
    """`table_of` gives a table's columns in vocabulary types, as the source's half reads them."""
    needs, children = writes.needed(snapshot, made)
    triggered = {o.fact("table").value for o in snapshot.objects
                 if o.kind in ("trigger", "clr_trigger") and o.has_fact("table") and _fact(o, "enabled")}
    not_carried: dict[str, str] = {}
    not_reproduced: dict[str, str] = {}
    left_out: dict[str, str] = {}
    tables: dict[str, inputs.TableSpec] = {}
    for identity in sorted(needs):
        if not snapshot.has(identity) or snapshot.get(identity).kind != "table":
            left_out[identity] = "it is not a table of the extraction"
            continue
        obj = snapshot.get(identity)
        found = _not_carried(obj, triggered)
        if found:
            not_carried[identity] = ", ".join(found)
        tables[identity] = table_of(identity)
        behaviour = _fact(obj, "table_behaviour")
        if behaviour:
            not_reproduced[identity] = " and ".join(BEHAVIOURS[b] for b in behaviour)
        why = [f"a description does not carry {not_carried[identity]} yet"] if found else []
        if behaviour:
            why.append(f"neither sandbox reproduces {not_reproduced[identity]}")
        if _unmapped(tables[identity]):
            why.append("it has a column of a type with no plain Spark column type")
        if any(not snapshot.has(fk["references"]) for fk in _fact(obj, "foreign_keys") or []):
            why.append("it has a foreign key to a table outside the extraction")
        if why:
            left_out[identity] = "; ".join(why)

    while more := {t: f"a write to it would check or act on {', '.join(sorted(kids & left_out.keys()))}, which is not "
                      "described" for t, kids in children.items() if t not in left_out and kids & left_out.keys()}:
        left_out |= more
    specs = []
    for identity, table in tables.items():
        if identity not in left_out:
            obj = snapshot.get(identity)
            database = snapshot.get(obj.fact("name_parts").value[0])
            specs.append(_spec(obj, table, database.fact("collation").value, names))
    return Described(tuple(specs), left_out, not_carried, not_reproduced, _render(specs, left_out))
