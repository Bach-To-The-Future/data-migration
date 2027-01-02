"""Whether a procedure only configures SQL Server itself: its auditing, its indexes, its full-text search. The target has
no counterpart of any of that, so such a procedure is manual work by decision, and no ticket is waited for.

Told from the parse tree, since what these procedures do is mostly what lowering keeps as written. It errs towards no: a
procedure wrongly taken for one would stop being listed as work still to do.
"""
from __future__ import annotations

import re

from .expressions import type_name
from .parser import bounds, walk

# The catalog views that describe what such a procedure sets up. It has to ask at least one of them.
CONFIGURATION_VIEWS = {"sys.server_audits", "sys.server_audit_specifications", "sys.database_audit_specifications",
                       "sys.fulltext_catalogs", "sys.fulltext_indexes", "sys.indexes"}
# A string that could be run as a change of rows or a call. Dynamic SQL is assembled at run time, so any literal counts.
# `EXECUTE AS` says who a module runs as, and calls nothing.
MAY_DO_MORE = re.compile(r"\b(insert|update|delete|merge|truncate|into|switch|drop\s+table|exec(ute)?(?!\s+as\b))\b",
                         re.IGNORECASE)
# Statements of the procedure's own that change rows.
WRITES = {"InsertStatement", "UpdateStatement", "DeleteStatement", "MergeStatement", "TruncateTableStatement",
          "BulkInsertStatement", "InsertBulkStatement", "DropTableStatement", "AlterTableSwitchStatement"}
# Table references that are a table, or parentheses round a join of them. Every other one reads something else.
PLAIN_REFERENCES = {"NamedTableReference", "JoinParenthesisTableReference"}
# The statements that configure: dynamic SQL aside, which is told where it is met.
CONFIGURING = re.compile(r"(Create|Alter|Drop)\w*(Index|Audit|FullText)\w*Statement")


def configures_only(procedure) -> bool:
    """Whether the procedure statement asks a configuration view, changes the configuration (by dynamic SQL or by a
    statement of its own), and does nothing else with the database: no table but `sys` ones, no change of rows, no rows
    given back, no call. One with parameters is not: what it runs may be its caller's."""
    if procedure.Parameters.Count:
        return False
    asked: set[str] = set()
    cursors: set[int] = set()
    found = {"configures": False, "more": False}

    def visit(f) -> None:
        kind = type_name(f)
        if kind == "NamedTableReference":
            name = ".".join(str(i.Value) for i in f.SchemaObject.Identifiers).casefold()
            if not (name.startswith("sys.") and name.count(".") == 1):
                found["more"] = True
            asked.add(name)
        elif kind.endswith("TableReference") and kind not in PLAIN_REFERENCES or kind in WRITES:
            found["more"] = True
        elif kind == "DeclareCursorStatement":
            cursors.add(bounds(f.CursorDefinition.Select)[0])
        elif kind == "SelectStatement":
            elements = getattr(f.QueryExpression, "SelectElements", None)
            assigns = elements is not None and all(type_name(e) == "SelectSetVariable" for e in elements)
            if f.Into is not None or not (assigns or bounds(f)[0] in cursors):
                found["more"] = True
        elif kind == "FetchCursorStatement" and not f.IntoVariables.Count:
            found["more"] = True
        elif kind == "FunctionCall" and f.CallTarget is not None:
            found["more"] = True
        elif kind == "ExecutableProcedureReference":
            reference = f.ProcedureReference.ProcedureReference
            if reference is not None and str(reference.Name.BaseIdentifier.Value).casefold() == "sp_executesql":
                found["configures"] = True
            else:
                found["more"] = True
        elif kind == "ExecutableStringList":
            found["configures"] = True
        elif kind == "StringLiteral" and MAY_DO_MORE.search(str(f.Value)):
            found["more"] = True
        elif CONFIGURING.fullmatch(kind):
            found["configures"] = True

    walk(procedure, visit)
    return found["configures"] and not found["more"] and bool(asked & CONFIGURATION_VIEWS)
