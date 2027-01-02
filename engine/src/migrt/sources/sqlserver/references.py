"""References worked out by the parser (spec section 3, "References"): the names a module's
text uses for other objects, as written, with where they are. They are the source of truth;
SQL Server's own dependency metadata is only a cross-check (extractor.cross_check).

Found: every schema object name ScriptDom parses (tables, views and synonyms read or
written, procedures executed, table-valued functions, sequences, TRUNCATE and other
statements' targets), user-defined types, schema-qualified scalar function calls, and
OPENQUERY, OPENROWSET and OPENDATASOURCE as external references. Not references: the
module's own name, a trigger's table (held as the trigger's `table` fact), names the module
creates (SELECT INTO, CREATE TABLE), temp tables, table variables, common table expressions,
aliases (each only where it is in scope), a trigger's `inserted` and `deleted`, system data types, and methods called on a
column, such as XML's nodes().

A reference is marked `write` where the name is what an INSERT, UPDATE, DELETE, MERGE or
TRUNCATE changes, written directly or through an alias in the statement's FROM clause.
"""
from __future__ import annotations

import dataclasses

from .parser import Parsed, bounds, position, walk

OWN_NAME = {"CreateViewStatement": "SchemaObjectName", "AlterViewStatement": "SchemaObjectName",
            "CreateOrAlterViewStatement": "SchemaObjectName", "CreateFunctionStatement": "Name",
            "AlterFunctionStatement": "Name", "CreateOrAlterFunctionStatement": "Name",
            "CreateTriggerStatement": "Name", "AlterTriggerStatement": "Name", "CreateOrAlterTriggerStatement": "Name",
            "CreateTableStatement": "SchemaObjectName"}
PROCEDURES = {"CreateProcedureStatement", "AlterProcedureStatement", "CreateOrAlterProcedureStatement"}
TRIGGERS = {"CreateTriggerStatement", "AlterTriggerStatement", "CreateOrAlterTriggerStatement"}
PSEUDO_TABLES = {"inserted", "deleted"}


@dataclasses.dataclass(frozen=True)
class Found:
    parts: tuple[str, ...]      # as written; an omitted middle part ("db..t") is ""
    namespace: str              # "object" or "type"
    line: int
    column: int
    external: str | None = None  # set when the syntax itself says the target is outside the catalog
    write: bool = False          # the name is what a data-modification statement changes

    def to_json(self) -> dict:
        return {"name": list(self.parts), "namespace": self.namespace, "line": self.line, "column": self.column,
                "write": self.write}


def _name(fragment) -> str:
    return str(fragment.GetType().Name)


def _value(identifier) -> str | None:
    return None if identifier is None else str(identifier.Value)


def _parts(schema_object_name) -> tuple[str, ...]:
    raw = [_value(schema_object_name.ServerIdentifier), _value(schema_object_name.DatabaseIdentifier),
           _value(schema_object_name.SchemaIdentifier), _value(schema_object_name.BaseIdentifier)]
    while raw and raw[0] is None:
        raw.pop(0)
    return tuple(p or "" for p in raw)


def _key(fragment) -> tuple[int, int]:
    return bounds(fragment)


def _aliases(from_clause) -> dict[str, tuple[int, int] | None]:
    """A statement's FROM clause's aliases, folded, each with the table name it stands for (None for a derived
    table, function or variable): not those of its subqueries."""
    found = {}
    pending = [] if from_clause is None else list(from_clause.TableReferences)
    while pending:
        ref = pending.pop()
        kind = _name(ref)
        if kind == "OdbcQualifiedJoinTableReference":
            pending.append(ref.TableReference)
        elif kind in ("QualifiedJoin", "UnqualifiedJoin"):
            pending += [ref.FirstTableReference, ref.SecondTableReference]
        elif kind == "JoinParenthesisTableReference":
            pending.append(ref.Join)
        elif getattr(ref, "Alias", None) is not None:
            named = kind == "NamedTableReference" and ref.SchemaObject is not None
            found[str(ref.Alias.Value).casefold()] = _key(ref.SchemaObject) if named else None
    return found


def find(parsed: Parsed, system_types: set[str], schemas: set[str]) -> list[Found]:
    """The references in one parsed module. `system_types` are the server's built-in type
    names and `schemas` the database's schema names, both folded to lower case."""
    names: list = []                          # (SchemaObjectName fragment, namespace)
    excluded: set[tuple[int, int]] = set()
    types: set[tuple[int, int]] = set()      # names of user-defined types
    ctes: set[tuple[str, int, int]] = set()   # each CTE name, folded, and where it is in scope
    aliases: set[tuple[str, int, int]] = set()   # each alias, folded, and where what declares it is
    selections: set[tuple[int, int]] = set()     # the queries and data modifications an alias is seen within
    hints: list = []                          # the names table hints in OPTION (...) give
    calls: list = []                          # FunctionCall fragments with a call target
    in_from: set[tuple[int, int]] = set()     # names of table-valued function calls in FROM
    external: list[Found] = []
    in_trigger = False
    targets: list = []                        # what each data-modification statement changes, and its FROM clause

    def visit(f) -> None:
        nonlocal in_trigger
        kind = _name(f)
        if kind == "SchemaObjectName" or kind == "ChildObjectName":
            names.append(f)
        if kind in OWN_NAME:
            own = getattr(f, OWN_NAME[kind])
            if own is not None:
                excluded.add(_key(own))
        if kind in PROCEDURES and f.ProcedureReference is not None:
            excluded.add(_key(f.ProcedureReference.Name))
        if kind in TRIGGERS:
            in_trigger = True
            if f.TriggerObject is not None and f.TriggerObject.Name is not None:
                excluded.add(_key(f.TriggerObject.Name))
        if kind in ("SqlDataTypeReference", "XmlDataTypeReference") and f.Name is not None:
            excluded.add(_key(f.Name))   # a built-in type; an XML schema collection is its own name
        if kind == "SchemaObjectFunctionTableReference":
            in_from.add(_key(f.SchemaObject))
        if kind == "UserDataTypeReference" and f.Name is not None:
            types.add(_key(f.Name))
        if kind == "SelectStatement" and f.Into is not None:
            excluded.add(_key(f.Into))
        if getattr(f, "WithCtesAndXmlNamespaces", None) is not None:
            for cte in f.WithCtesAndXmlNamespaces.CommonTableExpressions:
                ctes.add((str(cte.ExpressionName.Value).casefold(), _key(cte)[0], _key(f)[1]))
        if kind == "TableHintsOptimizerHint" and f.ObjectName is not None:
            hints.append(f.ObjectName)
        if kind.endswith("TableReference") or kind == "QueryDerivedTable":
            alias = getattr(f, "Alias", None)
            if alias is not None:
                aliases.add((str(alias.Value).casefold(), *_key(f)))
        if kind in ("QuerySpecification", "InsertSpecification", "UpdateSpecification", "DeleteSpecification",
                    "MergeSpecification"):
            selections.add(_key(f))
        if kind == "MergeSpecification" and f.TableAlias is not None:
            aliases.add((str(f.TableAlias.Value).casefold(), *_key(f.Target)))
        if kind in ("InsertSpecification", "UpdateSpecification", "DeleteSpecification", "MergeSpecification"):
            if f.Target is not None and _name(f.Target) == "NamedTableReference":
                targets.append((f.Target.SchemaObject, getattr(f, "FromClause", None)))
        if kind == "TruncateTableStatement" and f.TableName is not None:
            targets.append((f.TableName, None))
        if kind == "FunctionCall" and f.CallTarget is not None and _name(f.CallTarget) == "MultiPartIdentifierCallTarget":
            calls.append(f)
        if kind == "OpenQueryTableReference":
            external.append(Found((_value(f.LinkedServer) or "",), "object", *position(f),
                                  "linked server (OPENQUERY)"))
        if kind in ("OpenRowsetTableReference", "AdHocTableReference", "BulkOpenRowset"):
            external.append(Found(({"AdHocTableReference": "OPENDATASOURCE"}.get(kind, "OPENROWSET"),), "object",
                                  *position(f),
                                  "ad hoc connection (OPENROWSET or OPENDATASOURCE)"))

    walk(parsed.tree, visit)
    # An alias is in scope throughout the smallest query or data modification around what declares it.
    visible = set(ctes)
    for name, start, end in aliases:
        around = [(s, e) for s, e in selections if s <= start and end <= e]
        visible.add((name, *min(around, key=lambda b: b[1] - b[0], default=(start, end))))

    def in_scope(name: str, at: int, names=visible) -> bool:
        return any(n == name.casefold() and start <= at < end for n, start, end in names)

    writes = set()
    for target, from_clause in targets:
        alias = "" if target.SchemaIdentifier is not None else str(target.BaseIdentifier.Value).casefold()
        from_aliases = _aliases(from_clause)
        if alias in from_aliases:
            excluded.add(_key(target))
        writes.add(from_aliases.get(alias) or _key(target))
    declared = {name for name, _, _ in ctes | aliases}
    excluded |= {_key(h) for h in hints   # a hint names a table source by its exposed name
                 if h.SchemaIdentifier is None and str(h.BaseIdentifier.Value).casefold() in declared}

    found: list[Found] = []
    for f in names:
        key = _key(f)
        if key in excluded or f.BaseIdentifier is None:
            continue
        parts = _parts(f)
        base = parts[-1]
        if base.startswith("#"):
            continue
        namespace = "type" if key in types else "object"
        if len(parts) == 1 and namespace == "object":
            if in_scope(base, key[0], ctes) or (in_trigger and base.casefold() in PSEUDO_TABLES):
                continue
        if key in in_from and len(parts) >= 2 and (in_scope(parts[0], key[0]) or
                                                   (len(parts) == 2 and parts[0].casefold() not in schemas)):
            continue   # a method on a column, such as alias.Resume.nodes(...) or Instructions.nodes(...)
        schema = parts[-2] if len(parts) >= 2 else "sys"
        if namespace == "type" and schema.casefold() == "sys" and base.casefold() in system_types:
            continue
        found.append(Found(parts, namespace, *position(f), write=key in writes))
    for call in calls:
        target = [str(i.Value) for i in call.CallTarget.MultiPartIdentifier.Identifiers]
        if len(target) == 1 and (in_scope(target[0], bounds(call)[0]) or target[0].casefold() not in schemas):
            continue   # a method call on a column or alias, such as Location.STDistance(...)
        found.append(Found((*target, str(call.FunctionName.Value)), "object", *position(call)))
    found += external
    return sorted(set(found), key=lambda r: (r.line, r.column, r.parts))
