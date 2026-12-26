"""PROTOTYPE (issue #84), S5: a coverage-guided input generator against the original's coverage thresholds.

Coverage is read from SQL Server's own `sp_statement_starting` events on the original, uninstrumented. The generator
knows nothing about this procedure: its operators are table sizes, boundary values, values taken from columns named like
a parameter and, in the variant with a literal dictionary, the `column = 'literal'` pairs of the source.
"""
from __future__ import annotations

import dataclasses
import random
import re
import time
import uuid
import xml.etree.ElementTree as ElementTree

import common
import sides
from common import TableRows, generator
from migrt.sources.sqlserver import parser

BUDGET = 200
GENERATOR_SEEDS = (101, 102, 103)
SIZES = (0, 5, 50)                    # while searching; the larger ones are timed on their own below
TIMED_SIZES = (50, 500, 5000)


# ---------------------------------------------------------------------------- what there is to cover

@dataclasses.dataclass
class Universe:
    statements: dict[int, str]                    # start offset -> the statement's first words
    dead: set[int]                                # after THROW or RETURN in the same block: no input reaches them
    branches: dict[str, tuple]                    # name -> how the events show it


def universe(definition: str, level: int) -> Universe:
    tree = parser.parse("the procedure", definition, level, True).tree
    procedure = next(s for batch in tree.Batches for s in batch.Statements)
    found = Universe({}, set(), {})

    def kind(node) -> str:
        return str(node.GetType().Name)

    def span(node) -> tuple[int, int]:
        return node.StartOffset, node.StartOffset + node.FragmentLength

    def note(node) -> None:
        found.statements[node.StartOffset] = " ".join(definition[node.StartOffset:][:60].split())

    def walk(statements, dead: bool) -> None:
        for statement in statements:
            walk_one(statement, dead)
            if kind(statement) in ("ThrowStatement", "ReturnStatement"):
                dead = True

    def walk_one(statement, dead: bool) -> None:
        name = kind(statement)
        if name == "BeginEndBlockStatement":
            walk(statement.StatementList.Statements, dead)
        elif name == "TryCatchStatement":
            tried, caught = list(statement.TryStatements.Statements), list(statement.CatchStatements.Statements)
            number = sum(1 for b in found.branches if b.startswith("try"))
            found.branches[f"try{number} completed"] = ("completed", span(tried[-1]),
                                                        (caught[0].StartOffset, span(caught[-1])[1]))
            found.branches[f"try{number} caught"] = ("reached", (caught[0].StartOffset, span(caught[-1])[1]))
            walk(tried, dead)
            walk(caught, dead)
        elif name in ("IfStatement", "WhileStatement"):
            note(statement)
            then = statement.ThenStatement if name == "IfStatement" else statement.Statement
            number = sum(1 for b in found.branches if b.startswith("if"))
            for taken in (True, False):
                found.branches[f"if{number} {taken}"] = ("if", statement.StartOffset, span(then), taken)
            walk_one(then, dead)
            if name == "IfStatement" and statement.ElseStatement is not None:
                walk_one(statement.ElseStatement, dead)
        elif name != "DeclareTableVariableStatement" and not (
                name == "DeclareVariableStatement" and not any(d.Value is not None for d in statement.Declarations)):
            note(statement)
            if dead:
                found.dead.add(statement.StartOffset)

    walk(procedure.StatementList.Statements, False)
    return found


def covered(space: Universe, events: list[int]) -> tuple[set[int], set[str]]:
    """The statements and branches one execution's event offsets (in characters, in order) show."""
    starts = sorted(space.statements)
    at = [max((s for s in starts if s <= offset + 1), default=None) for offset in events]
    statements = {s for s in at if s is not None}
    branches = set()

    def inside(offset, span) -> bool:
        return offset is not None and span[0] <= offset < span[1]

    for name, how in space.branches.items():
        if how[0] == "if":
            _, condition, then, taken = how
            for i, offset in enumerate(at):
                if offset == condition and inside(at[i + 1] if i + 1 < len(at) else None, then) == taken:
                    branches.add(name)
        elif how[0] == "reached":
            if any(inside(o, how[1]) for o in at):
                branches.add(name)
        elif any(inside(o, how[1]) for o in at) and not any(inside(o, how[2]) for o in at):
            branches.add(name)
    return statements, branches


# ---------------------------------------------------------------------------- running the original

class Original:
    def __init__(self, source):
        self.source = source
        with source._scratch.connect() as conn:
            self.object_id = int(conn.query("SELECT OBJECT_ID(@name) AS id", {"name": source._procedure_name})[0]["id"])

    def run(self, test_input) -> tuple[list[int], int | None, dict]:
        """The event offsets, the error's number and the seconds by phase of one input."""
        source, seconds = self.source, {}
        timings = common.Timings()
        with timings.of("reset"):
            source._revert()
        with source._scratch.connect() as conn:
            with timings.of("load"):
                source._load(conn, test_input)
            session = f"migrt_cover_{uuid.uuid4().hex[:10]}"
            spid = int(conn.query("SELECT @@SPID AS spid")[0]["spid"])
            with timings.of("events_open"):
                with source._master() as master:
                    master.query(f"CREATE EVENT SESSION {session} ON SERVER ADD EVENT sqlserver.sp_statement_starting("
                                 f"WHERE sqlserver.session_id = {spid}) ADD TARGET package0.event_file("
                                 f"SET filename = N'{session}.xel') "
                                 "WITH (MAX_DISPATCH_LATENCY = 1 SECONDS, EVENT_RETENTION_MODE = NO_EVENT_LOSS)")
                    master.query(f"ALTER EVENT SESSION {session} ON SERVER STATE = START")
            try:
                with timings.of("call"):
                    query, _ = source._call(test_input.arguments)
                    found = conn.execute(query, describe=True)
                with timings.of("collect"):
                    with source._master() as master:
                        master.query(f"ALTER EVENT SESSION {session} ON SERVER STATE = STOP")
                        rows = master.query("SELECT CAST(event_data AS nvarchar(max)) AS data FROM "
                                            f"sys.fn_xe_file_target_read_file('{session}*.xel', NULL, NULL, NULL)")
            finally:
                with source._master() as master:
                    master.query(f"DROP EVENT SESSION {session} ON SERVER")
        offsets = []
        for row in rows:
            data = {d.get("name"): d.findtext("value") for d in ElementTree.fromstring(row["data"]).iter("data")}
            if int(data["object_id"]) == self.object_id:
                offsets.append(int(data["offset"]) // 2)
        seconds = {k: sum(v) for k, v in timings.items()}
        return offsets, found.errors[0].number if found.errors else None, seconds


# ---------------------------------------------------------------------------- the generator

class Guided:
    def __init__(self, case, source, seed: int, literals: list[tuple[str, str]]):
        self.case, self.source, self.rng, self.literals = case, source, random.Random(seed), literals
        self.scalars = [p for p in case.all_parameters if p.name != case.definition.table_parameter]

    def fresh(self, rows: int):
        made = generator.generate(self.source.tables, self.rng.randrange(2**31), role="visible",
                                  accept=self.source.accept, parameters=tuple(self.scalars), case=None, rows=rows)
        test_input = made.input
        if self.case.definition.table_parameter:
            self.table_argument(test_input)
        return test_input

    def _column_values(self, test_input, wanted: str) -> list[str]:
        """Values of the columns named `wanted`, else of those whose name `wanted` ends with."""
        wanted = wanted.lstrip("@").casefold()
        named, ending = [], []
        for rows in test_input.tables.values():
            for at, column in enumerate(rows.columns):
                into = named if column.casefold() == wanted else ending if wanted.endswith(column.casefold()) else None
                if into is not None:
                    into.extend(r[at] for r in rows.rows if r[at] is not None)
        return named or ending

    def table_argument(self, test_input) -> None:
        """The table-valued parameter's one column, OrderID here, from the column of that name: none, one or a few of its
        values, sometimes with one that is in no row."""
        held = self._column_values(test_input, "OrderID")
        count = self.rng.choice([0, 1, 1, 3, 10])
        chosen = set(self.rng.sample(held, min(count, len(held))))
        if self.rng.random() < 0.25:
            chosen.add(str(self.rng.randint(1, 2**31 - 1)))
        test_input.arguments[self.case.definition.table_parameter] = ",".join(sorted(chosen, key=int))

    def mutate(self, parent):
        made = dataclasses.replace(parent, tables=dict(parent.tables), arguments=dict(parent.arguments))
        for _ in range(self.rng.choice([1, 1, 2, 3])):
            operator = self.rng.choice(["table_argument", "argument", "small", "nulls", "empty"]
                                       + (["literal"] * 2 if self.literals else []))
            if operator == "table_argument" and self.case.definition.table_parameter:
                self.table_argument(made)
            elif operator == "argument":
                p = self.rng.choice(self.scalars)
                held = self._column_values(made, p.name)
                made.arguments[p.name] = self.rng.choice((held[:50] or ["1"]) + [None, "0", "-1", "2147483647"]
                                                         + held[:50])
            elif operator == "literal":
                column, value = self.rng.choice(self.literals)
                for name, rows in made.tables.items():
                    at = next((i for i, c in enumerate(rows.columns) if c.casefold() == column.casefold()), None)
                    if at is not None and rows.rows:
                        changed = list(rows.rows)
                        row = self.rng.randrange(len(changed))
                        changed[row] = (*changed[row][:at], value, *changed[row][at + 1:])
                        made.tables[name] = TableRows(rows.columns, tuple(changed))
            elif operator == "small":                  # magnitudes that cannot overflow
                for spec in self.source.tables.tables:
                    rows = made.tables[spec.identity]
                    keyed = {c for k in spec.keys for c in k} | {c for f in spec.foreign_keys for c in f.columns}
                    plain = [i for i, c in enumerate(rows.columns) if c not in keyed
                             and spec.column(c).type.name in ("integer", "decimal", "money")]
                    made.tables[spec.identity] = TableRows(rows.columns, tuple(
                        tuple(str(self.rng.randint(1, 9)) if i in plain and v is not None else v
                              for i, v in enumerate(r)) for r in rows.rows))
            elif operator in ("nulls", "empty"):
                spec = self.rng.choice(self.source.tables.tables)
                rows = made.tables[spec.identity]
                if operator == "empty":                # a parent emptied would orphan its children: only leaves
                    if not any(f.references == spec.identity for t in self.source.tables.tables
                               for f in t.foreign_keys):
                        made.tables[spec.identity] = TableRows(rows.columns, ())
                else:
                    loose = [i for i, c in enumerate(rows.columns) if spec.column(c).nullable]
                    if loose:
                        at = self.rng.choice(loose)
                        made.tables[spec.identity] = TableRows(rows.columns, tuple(
                            tuple(None if i == at else v for i, v in enumerate(r)) for r in rows.rows))
        return made


def search(case, source, original, space: Universe, seed: int, literals: list) -> dict:
    guided = Guided(case, source, seed, literals)
    reachable = set(space.statements) - space.dead
    statements, branches, corpus, curve, errors = set(), set(), [], [], {}
    started = time.perf_counter()
    spent: dict[str, list] = {}
    for number in range(1, BUDGET + 1):
        if not corpus or guided.rng.random() < 0.2:
            test_input = guided.fresh(guided.rng.choice(SIZES))
        else:
            test_input = guided.mutate(guided.rng.choice(corpus))
        try:
            offsets, error, seconds = original.run(test_input)
        except Exception as failed:                    # an input the database refuses to load: it spends the budget
            errors["rejected"] = errors.get("rejected", 0) + 1
            errors.setdefault("first rejection", f"{type(failed).__name__}: {failed}"[:300])
            continue
        for phase, value in seconds.items():
            spent.setdefault(phase, []).append(value)
        errors[str(error)] = errors.get(str(error), 0) + 1
        now_statements, now_branches = covered(space, offsets)
        if now_statements - statements or now_branches - branches:
            statements |= now_statements
            branches |= now_branches
            corpus.append(test_input)
            empty = not test_input.arguments.get(case.definition.table_parameter)
            curve.append({"input": number, "statements": len(statements), "branches": len(branches),
                          "error": error, "empty_table_argument": empty})
        if reachable <= statements and len(branches) == len(space.branches):
            break
    return {"seed": seed, "literal_dictionary": bool(literals), "inputs": number, "curve": curve, "errors": errors,
            "seconds": time.perf_counter() - started, "per_input": {k: common.summary(v) for k, v in spent.items()},
            "statements_covered": len(statements), "statements": len(space.statements),
            "statements_dead": len(space.dead), "branches_covered": len(branches), "branches": len(space.branches),
            "missed_statements": [space.statements[s] for s in sorted(set(space.statements) - statements)],
            "missed_branches": sorted(set(space.branches) - branches)}


def main() -> None:
    timings = common.Timings()
    made = sides.open_sides("invoice", timings)
    case, source, target = made.case, made.source, made.target
    result: dict = {"case": case.identity, "searches": [], "sizes": []}
    try:
        space = universe(source.definition, source._level)
        original = Original(source)
        literals = sorted(set(re.findall(r"(\w+)\]?\s*=\s*N?'([^']*)'", source.definition)))
        result["literals"] = literals
        for seed in GENERATOR_SEEDS:
            for dictionary in (literals, []):
                found = search(case, source, original, space, seed, dictionary)
                result["searches"].append(found)
                common.write("validator", result)             # as it goes: a job cut short keeps what it measured
                print(f"seed {seed}, dictionary {bool(dictionary)}: {found['statements_covered']}/"
                      f"{found['statements']} statements, {found['branches_covered']}/{found['branches']} branches, "
                      f"{found['inputs']} inputs; missed {found['missed_statements']} {found['missed_branches']}",
                      flush=True)

        # What one validator input costs at each table size, both sides, on the success path.
        for size in TIMED_SIZES:
            for repeat in range(3 if size < 5000 else 1):
                entry: dict = {"rows": size, "repeat": repeat}
                try:
                    started = time.perf_counter()
                    test_input = common.inputs(case, source, 900 + repeat, repeat, "visible") if size == 50 else None
                    if test_input is None:
                        guided = Guided(case, source, 900 + repeat, literals)
                        made_input = generator.generate(
                            source.tables, 900 + repeat, role="visible", accept=source.accept, rows=size,
                            parameters=tuple(guided.scalars), case=0).input
                        test_input = common.SHAPES["invoice"](case, made_input, random.Random(repeat), repeat)
                    entry["generate"] = time.perf_counter() - started
                    entry["rows_total"] = sum(len(t.rows) for t in test_input.tables.values())
                    started = time.perf_counter()
                    expected = source.observe(test_input)
                    entry["source"] = time.perf_counter() - started
                    started = time.perf_counter()
                    actual, answer = target.observe(test_input)
                    entry["target"] = time.perf_counter() - started
                    entry["target_phases"] = answer["timings"]
                    started = time.perf_counter()
                    entry["differences"] = len(common.differences(case, expected, actual))
                    entry["compare"] = time.perf_counter() - started
                    entry["error"] = expected.error.number if expected.error else None
                except Exception as failed:                    # a size that cannot be run is a finding, not a crash
                    entry["failed"] = f"{type(failed).__name__}: {failed}"[:1000]
                result["sizes"].append(entry)
                common.write("validator", result)
                print(entry, flush=True)
    finally:
        made.close()


if __name__ == "__main__":
    main()
