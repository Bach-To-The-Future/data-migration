"""What an artefact runs (spec section 10, "Dependencies"): a procedure or function it calls, a view or function it reads, an
enabled trigger on a table or view it writes, by its own statements, through a view, or by the foreign key actions they set
off. External references are ignored.

What is written is read from the parser's `write` flag, which a write through a common table expression or a derived table
does not set on the table behind it: lowering refuses such a write today, so no whole artefact holds one.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable

from .catalog import CatalogReader

CALLED_KINDS = frozenset({"view", "scalar_function", "inline_function", "table_function", "procedure", "clr_procedure",
                          "clr_scalar_function", "clr_table_function", "clr_aggregate"})


def runs_directly(reader: CatalogReader, identity: str, dependencies: Iterable[str],
                  may_read: Callable[[str], bool] = lambda view: True) -> frozenset[str]:
    """What `identity` itself runs. `dependencies` is its `Artefact.dependencies`. A write through a view that `may_read`
    refuses is not followed into what the view selects from."""
    references = _references(reader, identity)
    called = set(dependencies)
    if reader.kind_of(identity) == "trigger":       # lowering lists a trigger's own table, which its text may never read
        table = reader.value(identity, "table")
        if not any(r["resolved"] == table for r in references):
            called.discard(table)
    found = {d for d in called if reader.snapshot.has(d) and reader.kind_of(d) in CALLED_KINDS}
    for table in written_by(reader, identity, may_read):
        found |= {t for t in reader.triggers_on(table) if reader.value(t, "enabled")}
    return frozenset(found)


def _references(reader: CatalogReader, identity: str) -> list[dict]:
    return reader.value(identity, "references") if reader.has_fact(identity, "references") else []


def written_by(reader: CatalogReader, identity: str, may_read: Callable[[str], bool] = lambda view: True) -> set[str]:
    """What `identity` writes: by its own statements, and from there through views and foreign key actions."""
    references = _references(reader, identity)
    written = {r["resolved"] for r in references if r["write"] and r["resolved"]}
    if written:
        also: dict[str, set[str]] = {}          # table -> the tables a foreign key action writes when it is written
        for obj in reader.snapshot.objects:
            if obj.kind == "table" and reader.has_fact(obj.identity, "foreign_keys"):
                for fk in reader.value(obj.identity, "foreign_keys"):
                    if fk["enabled"] and (fk["on_delete"], fk["on_update"]) != ("NO_ACTION", "NO_ACTION"):
                        also.setdefault(fk["references"], set()).add(obj.identity)

        def also_written(target: str) -> Iterable[str]:
            """A write to a view writes what it selects from."""
            if reader.kind_of(target) != "view" or not may_read(target) or not reader.has_fact(target, "references"):
                return also.get(target, ())
            return [r["resolved"] for r in reader.value(target, "references")
                    if r["resolved"] and reader.kind_of(r["resolved"]) in ("table", "view")]

        for target in list(written):
            written |= everything_run(target, also_written)
    return written


def cycle_of(identity: str, directly: Callable[[str], Iterable[str]]) -> frozenset[str]:
    """The members of `identity`'s cycle, itself among them: the one unit it belongs to (itself alone outside a cycle)."""
    return frozenset({identity} | {m for m in everything_run(identity, directly)
                                   if identity in everything_run(m, directly)})


def run_outside_cycle(identity: str, directly: Callable[[str], Iterable[str]]) -> frozenset[str]:
    """What must be "Reconciled" before `identity` is verified: all that it, or any member of its cycle, runs directly,
    outside the cycle. The members of a cycle are one unit, so they do not wait for one another."""
    cycle = cycle_of(identity, directly)
    return frozenset(d for member in cycle for d in directly(member)) - cycle


def everything_run(identity: str, directly: Callable[[str], Iterable[str]]) -> frozenset[str]:
    """All that is run, directly or further down. It holds `identity` only when a cycle leads back to it."""
    seen: set[str] = set()
    pending = [identity]
    while pending:
        for found in directly(pending.pop()):
            if found not in seen:
                seen.add(found)
                pending.append(found)
    return frozenset(seen)
