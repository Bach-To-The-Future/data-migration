"""Which tables an artefact's writes change, and which other tables those writes reach through foreign keys, from the
representation and the catalog's skeleton facts."""
from __future__ import annotations

from .catalog import Snapshot
from .ir import Artefact

# The events a write node can cause. Which of them a MERGE causes is not looked into: it is taken as all three.
EVENTS = {"insert_rows": ("insert",), "update_rows": ("update",), "delete_rows": ("delete",),
          "merge_rows": ("insert", "update", "delete")}

Write = tuple[str, str, "frozenset[str] | None"]      # table, event, the columns an update sets (None: any)


def writes(artefact: Artefact) -> list[Write]:
    """The writes to tables, one entry for each event."""
    out: list[Write] = []
    for node in artefact.nodes():
        if node.kind in EVENTS and node.attrs.get("target_kind") == "table":
            columns = frozenset(c.lower() for c in node.attrs["columns"]) if node.kind == "update_rows" else None
            out += [(node.attrs["target"], event, columns) for event in EVENTS[node.kind]]
    return out


def _foreign_keys(snapshot: Snapshot, table: str) -> list[dict]:
    if not snapshot.has(table):
        return []
    obj = snapshot.get(table)
    return obj.fact("foreign_keys").value if obj.has_fact("foreign_keys") else []


def _incoming(snapshot: Snapshot) -> dict[str, list[tuple[str, dict]]]:
    """parent -> (child, foreign key) for every foreign key of the catalog."""
    found: dict[str, list[tuple[str, dict]]] = {}
    for obj in sorted((o for o in snapshot.objects if o.kind == "table"), key=lambda o: o.identity):
        for fk in _foreign_keys(snapshot, obj.identity):
            found.setdefault(fk["references"], []).append((obj.identity, fk))
    return found


def _touches(columns: frozenset[str] | None, names: list[str]) -> bool:
    return columns is None or bool(columns & {n.lower() for n in names})


def needed(snapshot: Snapshot, made: list[Write]) -> tuple[set[str], dict[str, set[str]]]:
    """Every table a write wrapper must have described for these writes (the written ones, the parents their foreign-key
    checks look up and the children their referential checks and actions read), and each written table's children among
    them. A disabled foreign key is not enforced, so it reaches nothing."""
    incoming = _incoming(snapshot)
    found: set[str] = set()
    children: dict[str, set[str]] = {}
    pending, seen = list(made), set()
    while pending:
        item = pending.pop()
        if item in seen:
            continue
        seen.add(item)
        table, event, columns = item
        found.add(table)
        if event != "delete":
            found |= {fk["references"] for fk in _foreign_keys(snapshot, table)
                      if fk["enabled"] and (event == "insert" or _touches(columns, fk["columns"]))}
        if event == "insert":
            continue
        for child, fk in incoming.get(table, []):
            if not fk["enabled"] or (event == "update" and not _touches(columns, fk["referenced_columns"])):
                continue
            found.add(child)
            children.setdefault(table, set()).add(child)
            action = fk["on_delete" if event == "delete" else "on_update"]
            if action == "CASCADE" and event == "delete":
                pending.append((child, "delete", None))
            elif action != "NO_ACTION":
                pending.append((child, "update", frozenset(c.lower() for c in fk["columns"])))
    return found, children


def referencing(snapshot: Snapshot, made: list[Write]) -> set[str]:
    """The tables whose foreign keys reference a table that is updated or deleted from, and, through referential actions,
    the tables that reference those."""
    incoming = _incoming(snapshot)
    found: set[str] = set()
    pending = [(table, event) for table, event, _ in made if event != "insert"]
    seen: set = set()
    while pending:
        item = pending.pop()
        if item in seen:
            continue
        seen.add(item)
        table, event = item
        for child, fk in incoming.get(table, []):
            if not fk["enabled"]:
                continue
            found.add(child)
            action = fk["on_delete" if event == "delete" else "on_update"]
            if action != "NO_ACTION":
                pending.append((child, "delete" if event == "delete" and action == "CASCADE" else "update"))
    return found
