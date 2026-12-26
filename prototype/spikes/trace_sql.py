"""PROTOTYPE (issue #84): the instrumented copy of a procedure (spec "Statement tracing").

The parser finds the statements; after each one a checkpoint sends the state as user events: every variable, the whole
contents of the temp tables, table variables and permanent tables written so far, `@@ROWCOUNT` and `@@TRANCOUNT`.
`@@ROWCOUNT` is restored afterwards. The original is never altered: the copy replaces it inside a scratch database that
is reverted before every input. `@@ERROR` and cursor status are not handled; neither subject needs them.
"""
from __future__ import annotations

import dataclasses
import re
import xml.etree.ElementTree as ElementTree

from migrt.sources.sqlserver import parser


@dataclasses.dataclass
class Instrumented:
    text: str
    checkpoints: int                      # places in the code, not the number taken


def _kind(node) -> str:
    return str(node.GetType().Name)


def _list(statements) -> list:
    return list(statements.Statements) if statements is not None else []


SIMPLE_SKIPPED = ("PredicateSetStatement",)           # SET NOCOUNT, SET XACT_ABORT: no state


def _leaves(statement, in_loop: bool, mode: str, edits: list, written: list) -> None:
    """Walks the statements in text order and lists the edits: a checkpoint (with the tables written by then), or the
    opening or closing of a wrap. At one offset the list's order is the text's order."""
    kind = _kind(statement)
    if kind == "BeginEndBlockStatement":
        for inner in _list(statement.StatementList):
            _leaves(inner, in_loop, mode, edits, written)
        return
    if kind == "TryCatchStatement":
        for inner in [*_list(statement.TryStatements), *_list(statement.CatchStatements)]:
            _leaves(inner, in_loop, mode, edits, written)
        return
    if kind == "IfStatement":
        for branch in (statement.ThenStatement, statement.ElseStatement):
            if branch is not None:
                _body(branch, in_loop, mode, edits, written)
        if not in_loop or mode == "stmt":
            _after(statement, edits, written)
        return
    if kind == "WhileStatement":
        _body(statement.Statement, True, mode, edits, written)
        if mode == "iter":                                    # once per iteration, at the end of the body
            body = statement.Statement
            end = body.StartOffset + body.FragmentLength
            if _kind(body) == "BeginEndBlockStatement":                # before its END, which a ';' may follow
                stream = statement.ScriptTokenStream
                end = next(stream[i].Offset for i in range(body.LastTokenIndex, body.FirstTokenIndex, -1)
                           if stream[i].Text.upper() == "END")
            edits.append((end, "checkpoint", list(written)))
        return
    if kind in ("InsertStatement", "UpdateStatement", "DeleteStatement", "MergeStatement"):
        specification = getattr(statement, kind.replace("Statement", "Specification"))
        written.append(_target(specification.Target, statement))
    checkpoint = not in_loop or mode == "stmt"
    if kind in SIMPLE_SKIPPED or (kind == "DeclareTableVariableStatement"):
        return
    if kind == "DeclareVariableStatement" and not any(d.Value is not None for d in statement.Declarations):
        return
    if not checkpoint:
        return
    if kind in ("ReturnStatement", "ThrowStatement", "ContinueStatement", "BreakStatement"):
        edits.append((statement.StartOffset, "checkpoint", list(written)))       # nothing after it runs
    else:
        _after(statement, edits, written)


def _body(statement, in_loop: bool, mode: str, edits: list, written: list) -> None:
    """The body of an IF, ELSE or WHILE: a single statement is wrapped, so its checkpoint stays inside."""
    wrapped = _kind(statement) != "BeginEndBlockStatement"
    if wrapped:
        edits.append((statement.StartOffset, "open", None))
    _leaves(statement, in_loop, mode, edits, written)
    if wrapped:
        edits.append((statement.StartOffset + statement.FragmentLength, "close", None))


def _after(statement, edits: list, written: list) -> None:
    edits.append((statement.StartOffset + statement.FragmentLength, "checkpoint", list(written)))


def _target(reference, statement) -> str:
    stream = statement.ScriptTokenStream
    return "".join(stream[i].Text for i in range(reference.FirstTokenIndex, reference.LastTokenIndex + 1)).split()[0]


def instrument(definition: str, level: int, mode: str, case) -> Instrumented:
    tree = parser.parse("the procedure", definition, level, True).tree
    procedure = next(s for batch in tree.Batches for s in batch.Statements)
    found, written = [], []
    for statement in _list(procedure.StatementList):
        _leaves(statement, False, mode, found, written)
    # A variable can be named only after its declaration in the text.
    declared = [(m.start(), m.group(1)) for m in re.finditer(
        r"DECLARE\s+(@\w+)\s+(?!TABLE\b)(?!CURSOR\b)[\w\[]", definition, re.IGNORECASE)]
    parameters = [p.name for p in case.all_parameters if p.name != case.definition.table_parameter]
    table_declared = [(m.start(), m.group(1)) for m in re.finditer(r"DECLARE\s+(@\w+)\s+TABLE\b", definition,
                                                                   re.IGNORECASE)]
    table_parameter = [case.definition.table_parameter] if case.definition.table_parameter else []
    temps_declared = [(m.start(), m.group(1)) for m in re.finditer(r"CREATE\s+TABLE\s+(#\w+)", definition,
                                                                   re.IGNORECASE)]
    columns = _columns(case)

    def state(position: int, offset: int, tables: list) -> str:
        variables = [*parameters, *(name for at, name in declared if at < offset)]
        table_variables = [name for at, name in table_declared if at < offset]
        temps = [name for at, name in temps_declared if at < offset]
        parts = [f"N'{{\"p\":{position},\"rc\":'", "@__rc", "N',\"tc\":'", "@@TRANCOUNT"]
        if variables:
            listed = ", ".join(f"{v} AS [{v[1:]}]" for v in dict.fromkeys(variables))
            parts += ["N',\"v\":'", f"(SELECT {listed} FOR JSON PATH, INCLUDE_NULL_VALUES)"]
        names = []
        for name in [*table_parameter, *table_variables, *temps, *tables]:
            if name.startswith(("@", "#")):
                names.append((name, f"SELECT * FROM {name}"))
                continue
            key = name.replace("[", "").replace("]", "").casefold()
            if key in columns:                              # an alias (UPDATE sih) names no table: found by its FROM
                names.append((name, f"SELECT {columns[key][1]} FROM {columns[key][0]}"))
            elif key in ALIASES and ALIASES[key] in columns:
                names.append((name, f"SELECT {columns[ALIASES[key]][1]} FROM {columns[ALIASES[key]][0]}"))
        for i, (name, query) in enumerate(dict(names).items()):
            parts += [f"N',\"t{i}\":'", f"ISNULL(({query} FOR JSON PATH, INCLUDE_NULL_VALUES), N'[]')"]
        parts.append("N'}'")
        return "CONCAT(" + ", ".join(parts) + ")"

    def checkpoint(position: int, offset: int, tables: list) -> str:
        return (f"\nSET @__rc = @@ROWCOUNT;\nSET @__j = {state(position, offset, tables)};\nSET @__i = 1;\n"
                "WHILE @__i <= DATALENGTH(@__j) / 2 BEGIN SET @__chunk = CAST(SUBSTRING(@__j, @__i, 4000) AS varbinary(8000)); "
                f"EXEC sys.sp_trace_generateevent @eventid = 82, @userinfo = N'{position}', @userdata = @__chunk; "
                "SET @__i += 4000; END;\nSELECT TOP (@__rc) @__d = 1 FROM sys.all_columns;\n")

    pieces, at, places = [], 0, 0
    for offset, kind, tables in sorted(found, key=lambda e: e[0]):          # stable: one offset keeps its order
        pieces.append(definition[at:offset])
        if kind == "checkpoint":
            pieces.append(checkpoint(places, offset, tables))
            places += 1
        else:
            pieces.append("BEGIN\nSET @__d = 0;\n" if kind == "open" else "\nEND\n")
        at = offset
    text = "".join(pieces) + definition[at:]
    body = procedure.StatementList.Statements[0]
    declare = ("DECLARE @__rc int, @__i int, @__d int, @__j nvarchar(max), @__chunk varbinary(8000);\n")
    head = text[:body.StartOffset]
    text = head + declare + text[body.StartOffset:]
    text = re.sub(r"\bCREATE\s+PROCEDURE\b", "ALTER PROCEDURE", text, count=1, flags=re.IGNORECASE)
    return Instrumented(text, places)


ALIASES = {"sih": "warehouse.stockitemholdings"}


def _columns(case) -> dict:
    """Schema.table (folded) -> (quoted name, column list), without computed and CLR columns, which FOR JSON refuses."""
    out = {}
    for identity in case.used:
        obj = case.snapshot.get(identity)
        _, schema, name = obj.fact("name_parts").value
        listed = ", ".join(f"[{c['name']}]" for c in obj.fact("columns").value
                           if not c.get("computed") and c["name"] not in case.clr_columns(identity))
        out[f"{schema}.{name}".casefold()] = (f"[{schema}].[{name}]", listed)
    return out


def read(conn, session: str) -> tuple[list[str], int]:
    """The checkpoints a stopped session wrote, each put back together from its chunks, and their size in bytes."""
    rows = conn.query(f"SELECT CAST(event_data AS nvarchar(max)) AS data FROM "
                      f"sys.fn_xe_file_target_read_file('{session}*.xel', NULL, NULL, NULL)")
    found: list[tuple[str, bytes]] = []
    for row in rows:
        event = ElementTree.fromstring(row["data"])
        data = {d.get("name"): d.findtext("value") for d in event.iter("data")}
        found.append((data.get("user_info") or "", bytes.fromhex(data.get("user_data") or "")))
    checkpoints: list[str] = []
    size = 0
    for _, chunk in found:
        text = chunk.decode("utf-16-le")
        size += len(chunk)
        if text.startswith('{"p":'):
            checkpoints.append(text)
        else:
            checkpoints[-1] += text
    return checkpoints, size
