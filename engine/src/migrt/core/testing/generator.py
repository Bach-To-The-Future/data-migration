"""The blind generator, minimal version (spec "Reconciliation", Data generation; ADR 0005).

It sees a catalog slice and a seed, nothing else: never generated code or anything derived from it. It fills every table
with `ROWS` rows, parents before children:

- **Types by construction**, in each type's canonical text (inputs.py), with discriminating values: non-zero, unequal,
  of varied magnitude. A nullable column is NULL in about one row in ten. Edge-case pools are not drawn yet.
- **Keys distinct**, compared as the most lenient collation would (ignoring case and trailing spaces), so no key value
  collides under any collation. A NULL counts as a value, as SQL Server's unique constraints count it.
- **Foreign keys** take the referenced columns of an existing parent row; a nullable one is sometimes NULL.
- **A table's foreign key to itself** is NULL where it can be. Where it is NOT NULL, each row refers to a row at or before
  it in load order, so the first refers to itself; a row for which no such reference keeps the keys distinct and the
  checks met is left out, and the notes say so. Tables referencing one another in a cycle cannot be filled.
- **Identity columns** hold what the engine gives an empty table: seed, seed + increment, and so on. Computed columns
  are left to the engine and are not part of the input.
- **Check constraints** are met by rejection sampling: `accept` (the source, evaluating its own constraints on the
  candidate rows) names the checks each row fails, and the columns those checks read are drawn again, within a budget.
  A row still failing after it is left out, and the table has fewer rows; the notes say so.

**A procedure's arguments** are drawn after the tables, by the input's position (`case`): the first passes every
parameter a value that is not NULL; the second leaves out every parameter with a default; the third passes NULL to every
nullable one; later ones mix per parameter. A value is often one of the generated rows', of a column named like the
parameter first, else of its vocabulary type, so that filters on a parameter match rows.

**A trigger's statement** (`trigger`, `event`, `count`) affects `count` rows. The rows of an insert or a delete are drawn
with the table's own and kept from the tables that reference it, so they meet the same keys, foreign keys and checks and
nothing refers to them: an insert's are held back from the load, and a delete's are loaded, so that no reference stops it
before the trigger runs. An update or delete names rows by the table's first key that is not computed, and an update's
has no nullable column. An update draws new values for every column that is not in a key or a foreign key, not an
identity and not computed.

Anything it cannot fill raises CannotGenerate with the reason; a column it fills with NULL only is noted. The same slice
and seed always give the same input: each table draws from its own generator seeded by the seed and the table.
"""
from __future__ import annotations

import dataclasses
import datetime
import decimal
import random
import string
from typing import Callable

from ..ir import VType
from .inputs import (CatalogSlice, ColumnSpec, Dml, ParameterSpec, TableRows, TableSpec, TestInput, TriggerSpec,
                     fraction_digits)

# Part of the test definition's fingerprint: change it whenever the inputs a seed gives change.
VERSION = "minimal-3"
ROWS = 50
NULL_SHARE = 0.1
CHECK_ROUNDS = 25
KEY_ATTEMPTS = 50
TAKEN_SHARE = 0.75               # how often an argument is a value of the generated rows, where one fits
ALPHABET = string.ascii_letters + string.digits
SHORT_STRING = 20               # the longest string drawn, whatever the declared length
# The largest integer part of money and smallmoney: 922,337,203,685,477.5807 and 214,748.3647.
MONEY_WHOLE = {19: 922_337_203_685_476, 10: 214_747}
FIRST_DAY, LAST_DAY = datetime.date(1900, 1, 1), datetime.date(2079, 6, 5)   # inside every source date type's range

# Rows of a table as the source sees them: column name -> canonical text or None.
Row = dict[str, "str | None"]
# The source's evaluation of check constraints: for each candidate row, the names of the checks it fails.
Accept = Callable[[str, list[Row]], list[set[str]]]


class CannotGenerate(Exception):
    """The generator cannot fill the slice: a column of a type it cannot draw, or a foreign key it cannot satisfy."""


@dataclasses.dataclass(frozen=True)
class Generated:
    input: TestInput
    notes: list[dict]           # what it could not do fully, each {"table", "text"}: listed in the verdict


def generate(tables: CatalogSlice, seed: int, *, role: str, accept: Accept, rows: int = ROWS,
             parameters: tuple[ParameterSpec, ...] = (), case: int | None = None,
             trigger: TriggerSpec | None = None, event: str | None = None, count: int = 0) -> Generated:
    notes: list[dict] = []
    made: dict[str, list[Row]] = {}
    order = load_order(tables)
    held: list[Row] = []                  # an insert's or a delete's rows: drawn apart, so that nothing refers to them
    for table in order:
        extra = count if trigger and event in ("insert", "delete") and table.identity == trigger.table else 0
        drawn = _Table(table, random.Random(f"{seed}:{table.identity}"), made, notes).fill(rows + extra, accept)
        if extra:
            drawn, held = drawn[:-extra], drawn[-extra:]
        made[table.identity] = drawn
    if trigger and event == "delete":                       # loaded, once every referencing table has its rows
        made[trigger.table] = made[trigger.table] + held
    filled = {t.identity: TableRows(_columns(t), tuple(tuple(r[c] for c in _columns(t)) for r in made[t.identity]))
              for t in order}
    arguments = _arguments(parameters, order, made, seed, case, notes)
    dml = _dml(next(t for t in order if t.identity == trigger.table), event, count, seed, order, made, held, accept,
               notes) if trigger and event else None
    return Generated(TestInput(seed, role, filled, arguments, dml), notes)


def a_statement(event: str) -> str:
    return f"a {event}" if event == "delete" else f"an {event}"


def dml_shape(table: TableSpec, event: str) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """The columns and key of the statement of `event` on `table`, or None where the table has none to make it with."""
    given = tuple(c.name for c in table.columns if not c.computed and not c.identity)
    if event == "insert":
        return (given, ()) if given else None
    # The support library tells an updated row apart, for a trigger, only by columns that cannot be null.
    key = next((k for k in table.keys if not any(table.column(c).computed or event == "update" and table.column(c).nullable
                                                 for c in k)), None)
    if key is None:
        return None
    if event == "delete":
        return (), key
    fixed = {c for k in table.keys for c in k} | {c for fk in table.foreign_keys for c in fk.columns}
    changed = tuple(c for c in given if c not in fixed)
    return (changed, key) if changed else None


def _dml(table: TableSpec, event: str, count: int, seed: int, order: list[TableSpec], made: dict[str, list[Row]],
         held: list[Row], accept: Accept, notes: list[dict]) -> Dml:
    shape = dml_shape(table, event)
    if shape is None:
        raise CannotGenerate(f"{table.identity} has no key or column to make the {event} with")
    columns, key = shape
    rng = random.Random(f"{seed}:{table.identity}:{event}:{count}")
    filler = _Table(table, rng, made, notes)
    if event == "insert":
        rows = [tuple(r[c] for c in columns) for r in held]
    elif event == "delete":
        rows = [tuple(r[c] for c in key) for r in held if all(r[c] is not None for c in key)]
        if rows and any(fk.references == table.identity for other in order for fk in other.foreign_keys):
            filler.note(f"{table.identity}: a delete takes rows no other row refers to, so no ON DELETE action of a "
                        "foreign key that references it was exercised")
    else:
        loaded = [r for r in made[table.identity] if all(r[c] is not None for c in key)]
        rng.shuffle(loaded)
        filler.note(f"{table.identity}: every update names all of {', '.join(columns)}, so no update leaves one of them "
                    "out")
        rows = []
        for _ in range(CHECK_ROUNDS):
            if len(rows) >= count or not loaded:
                break
            changed = [{**r, **{c: filler.value(table.column(c)) for c in columns}} for r in loaded]
            failing = accept(table.identity, changed) if table.checks else [set()] * len(changed)
            rows += [tuple(r[c] for c in (*key, *columns)) for r, failed in zip(changed, failing) if not failed]
            loaded = [r for r, failed in zip(loaded, failing) if failed]
        rows = rows[:count]
    if len(rows) < count:
        filler.note(f"{table.identity}: only {len(rows)} rows could be made for {a_statement(event)} meant to affect {count}")
    return Dml(table.identity, event, columns, key, tuple(rows))


def _arguments(parameters: tuple[ParameterSpec, ...], order: list[TableSpec], made: dict[str, list[Row]], seed: int,
               case: int | None, notes: list[dict]) -> dict[str, str | None]:
    columns = [(c, [v for r in made[t.identity] if (v := r[c.name]) is not None])
               for t in order for c in t.columns if not c.computed]
    arguments: dict[str, str | None] = {}
    for p in parameters:
        rng = random.Random(f"{seed}:{p.name}")
        chosen = "value"
        if case == 1 and p.has_default:
            chosen = "omitted"
        elif case == 2 and p.nullable:
            chosen = "null"
        elif case is None or case > 2:
            chosen = rng.choice(["value"] + ["omitted"] * p.has_default + ["null"] * p.nullable)
        if chosen == "null":
            arguments[p.name] = None
        if chosen != "value":
            continue
        fitting = [(c.name.casefold() == p.name.lstrip("@").casefold(), fitted)
                   for c, values in columns for v in values if (fitted := _as_type(p.type, c.type, v)) is not None]
        pool = [v for named, v in fitting if named] or [v for _, v in fitting]
        if pool and rng.random() < TAKEN_SHARE:
            arguments[p.name] = rng.choice(pool)
            continue
        drawn = _Table(TableSpec(p.name, ()), rng, made, notes).draw(p.type)
        if drawn is not None:
            arguments[p.name] = drawn
            continue
        if not (p.nullable or p.has_default):
            raise CannotGenerate(f"the parameter {p.name} is NOT NULL, has no default and is of type {p.type.name}, which "
                                 "the generator does not draw yet")
        if p.nullable:
            arguments[p.name] = None
        notes.append({"text": f"The parameter {p.name} is {'NULL' if p.nullable else 'left out'} where a value was due: "
                              f"the generator does not draw values of type {p.type.name} yet.",
                      "waits_for": ["#53"]})
    return arguments


def _as_type(wanted: VType, held: VType, text: str) -> str | None:
    """A column's value as a parameter's type holds it, or None where it does not fit without loss."""
    if wanted.name != held.name or (wanted.name in ("local_timestamp", "time_of_day") and wanted != held):
        return None
    if wanted.name == "integer":
        bits, signed = wanted.int_param("bits"), wanted.param("signed")
        low, high = (-2**(bits - 1), 2**(bits - 1) - 1) if signed else (0, 2**bits - 1)
        return text if low <= int(text) <= high else None
    if wanted.name in ("decimal", "money"):
        money = wanted.name == "money"
        scale = 4 if money else wanted.int_param("scale")
        limit = (MONEY_WHOLE[wanted.int_param("precision")] + 1 if money
                 else 10**(wanted.int_param("precision") - scale))
        with decimal.localcontext() as context:
            context.prec = 80
            value = decimal.Decimal(text)
            at_scale = value.quantize(decimal.Decimal(1).scaleb(-scale))
        return f"{at_scale:f}" if at_scale == value and abs(at_scale) < limit else None
    if wanted.name in ("string", "binary"):
        length, per = wanted.length(), 2 if wanted.name == "binary" else 1
        if length == "unlimited":
            return text
        width = int(length) * per
        if len(text) > width:
            return None
        return text.ljust(width, "0" if per == 2 else " ") if wanted.flag("fixed") else text
    return text


def load_order(tables: CatalogSlice) -> list[TableSpec]:
    """Parents before children; raises CannotGenerate for a foreign key to a table outside the slice, or a cycle."""
    by_name = {t.identity: t for t in tables.tables}
    needs: dict[str, set[str]] = {}
    for t in tables.tables:
        needs[t.identity] = set()
        for fk in t.foreign_keys:
            if fk.references not in by_name:
                raise CannotGenerate(f"{t.identity} has a foreign key to {fk.references}, which is not in the catalog "
                                     "slice, so no parent row can be generated for it")
            if fk.references != t.identity:
                needs[t.identity].add(fk.references)
    order: list[TableSpec] = []
    while needs:
        ready = sorted(name for name, parents in needs.items() if not parents)
        if not ready:
            cyclic = sorted(name for name in needs if name in _reached(needs, name))     # not what only depends on them
            raise CannotGenerate("the tables " + ", ".join(cyclic) + " reference one another in a cycle, which "
                                 "the generator cannot fill yet")
        for name in ready:
            order.append(by_name[name])
            del needs[name]
        for parents in needs.values():
            parents.difference_update(ready)
    return order


def _reached(needs: dict[str, set[str]], start: str) -> set[str]:
    found: set[str] = set()
    pending = list(needs[start])
    while pending:
        name = pending.pop()
        if name not in found:
            found.add(name)
            pending += needs[name]
    return found


def _columns(table: TableSpec) -> tuple[str, ...]:
    return tuple(c.name for c in table.columns if not c.computed)


def _key_text(value: str | None) -> str | None:
    return None if value is None else value.casefold().rstrip()


class _Table:
    def __init__(self, table: TableSpec, rng: random.Random, made: dict[str, list[Row]], notes: list[dict]):
        self.table, self.rng, self.made, self.notes = table, rng, made, notes
        self.fk_columns = {c for fk in table.foreign_keys for c in fk.columns}
        self.self_keys = [fk for fk in table.foreign_keys if fk.references == table.identity
                          and not all(table.column(c).nullable for c in fk.columns)]
        # Columns another table's foreign key decides: a reference to the table itself has to agree with them.
        self.parent_columns = {c for fk in table.foreign_keys if fk.references != table.identity for c in fk.columns}
        self.key_columns = {c for key in table.keys for c in key}
        self.identity = next((c for c in table.columns if c.identity), None)
        self.noted: set[str] = set()
        self.used: list[set[tuple]] = [set() for _ in table.keys]

    def note(self, text: str) -> None:
        if text not in self.noted:
            self.noted.add(text)
            self.notes.append({"table": self.table.identity, "text": text})

    # ---------------------------------------------------------------- rows

    def fill(self, count: int, accept: Accept) -> list[Row]:
        rows: list[Row] = []
        for i in range(count):
            row = self.unique_row(i)
            if row is None:
                self.note(f"{self.table.identity} has {len(rows)} rows, not {count}: no further row with distinct keys "
                          f"was found in {KEY_ATTEMPTS} attempts")
                break
            rows.append(row)
        if self.table.checks:
            rows = self.meet_checks(rows, accept)
        if self.self_keys:
            return self.refer(rows, accept)
        for i, row in enumerate(rows):         # rows left out: number the rest as the engine would
            self.number(row, i)
        return rows

    def number(self, row: Row, index: int) -> None:
        if self.identity is not None:
            seed, step = self.identity.identity or (1, 1)
            row[self.identity.name] = str(seed + index * step)

    def refer(self, rows: list[Row], accept: Accept) -> list[Row]:
        """Points each NOT NULL reference of the table to itself at a row at or before the referring one, keeping the
        keys distinct and the check constraints met."""
        kept: list[Row] = []
        self.used = [set() for _ in self.table.keys]
        for row in rows:
            self.number(row, len(kept))
            # For each reference, the rows it may point at; the row itself, where it may, is the last.
            choices = [[p for p in [*kept, row] if all(
                p[r] is not None and ((c != r and c not in self.parent_columns) or p[r] == row[c])
                for c, r in zip(fk.columns, fk.referenced_columns))] for fk in self.self_keys]
            if not all(choices):
                continue
            picks = [[self.rng.choice(c) for c in choices] for _ in range(CHECK_ROUNDS)] + [[c[-1] for c in choices]]
            tried = [{**row, **{c: p[r] for fk, p in zip(self.self_keys, pick)
                                for c, r in zip(fk.columns, fk.referenced_columns)
                                if c != r and c not in self.parent_columns}} for pick in picks]
            failing = accept(self.table.identity, tried) if self.table.checks else [set()] * len(tried)
            found = next((t for t, failed in zip(tried, failing) if not failed and self.take(t)), None)
            if found is not None:
                kept.append(found)
        if len(kept) < len(rows):
            self.note(f"{self.table.identity}: {len(rows) - len(kept)} rows were left out, since no row at or before them "
                      "satisfies their reference to the table itself with distinct keys and the check constraints met, so "
                      f"the table has {len(kept)} rows")
        return kept

    def keys_of(self, row: Row) -> list[tuple]:
        return [tuple(_key_text(row[c]) for c in key) for key in self.table.keys]

    def take(self, row: Row) -> bool:
        keys = self.keys_of(row)
        if any(k in used for k, used in zip(keys, self.used)):
            return False
        for k, used in zip(keys, self.used):
            used.add(k)
        return True

    def release(self, row: Row) -> None:
        for k, used in zip(self.keys_of(row), self.used):
            used.discard(k)

    def unique_row(self, index: int, columns: set[str] | None = None, base: Row | None = None) -> Row | None:
        """A row whose keys are not taken yet: all its columns drawn, or only `columns` of `base`."""
        for _ in range(KEY_ATTEMPTS):
            row = dict(base) if base else {}
            if columns is None:
                row.update(self.draw_row(index))
            else:
                row.update({c: self.value(self.table.column(c)) for c in columns})
            if self.take(row):
                return row
        return None

    def draw_row(self, index: int) -> Row:
        row: Row = {}
        for fk in self.table.foreign_keys:
            nullable = all(self.table.column(c).nullable for c in fk.columns)
            if fk.references == self.table.identity and not nullable:
                continue                        # the row refers to itself until `refer` chooses
            parents = self.made.get(fk.references, [])
            if fk.references == self.table.identity or not parents or (nullable and self.rng.random() < NULL_SHARE):
                if not nullable:
                    raise CannotGenerate(f"{self.table.identity}: the foreign key on {', '.join(fk.columns)} needs a "
                                         f"row of {fk.references}, and there is none")
                if fk.references == self.table.identity:
                    self.note(f"{self.table.identity}: the foreign key on {', '.join(fk.columns)} references its own "
                              "table and is always NULL")
                row.update({c: None for c in fk.columns})
                continue
            parent = self.rng.choice(parents)
            row.update({c: parent[p] for c, p in zip(fk.columns, fk.referenced_columns)})
        for column in self.table.columns:
            if column.computed or column.name in row:
                continue
            if column.identity:
                seed, step = column.identity
                row[column.name] = str(seed + index * step)
            else:
                row[column.name] = self.value(column)
        for fk in self.self_keys:
            row.update({c: row[r] for c, r in zip(fk.columns, fk.referenced_columns) if c not in self.parent_columns})
        return row

    def meet_checks(self, rows: list[Row], accept: Accept) -> list[Row]:
        checks = {c.name: c for c in self.table.checks}
        pointed = {c for fk in self.self_keys for c in fk.columns}
        later = {c.name for c in self.table.checks if pointed & set(c.columns)}      # `refer` meets these
        failing: list[set[str]] = []
        for _ in range(CHECK_ROUNDS):
            failing = [failed - later for failed in accept(self.table.identity, rows)]
            if not any(failing):
                return rows
            for i, failed in enumerate(failing):
                if not failed:
                    continue
                read = {c for name in failed for c in checks[name].columns}
                free = {c for c in read if c not in self.fk_columns and c not in self.key_columns
                        and not self.table.column(c).identity and not self.table.column(c).computed}
                self.release(rows[i])
                redrawn = (self.unique_row(i, free, rows[i]) if free and free == read else None) or self.unique_row(i)
                if redrawn is None:
                    self.take(rows[i])
                else:
                    rows[i] = redrawn
        kept = [row for row, failed in zip(rows, failing) if not failed]
        for name in sorted({n for failed in failing for n in failed}):
            left = sum(1 for failed in failing if name in failed)
            self.note(f"{self.table.identity}: {left} rows still failed the check constraint {name} after "
                      f"{CHECK_ROUNDS} rounds of rejection sampling and were left out, so the table has {len(kept)} rows")
        return kept

    # ---------------------------------------------------------------- values

    def value(self, column: ColumnSpec) -> str | None:
        if column.nullable and self.rng.random() < NULL_SHARE:
            return None
        drawn = self.draw(column.type)
        if drawn is not None:
            return drawn
        if column.nullable:
            self.note(f"{self.table.identity}.{column.name} is always NULL: the generator does not draw values of "
                      f"type {column.type.name} yet")
            return None
        raise CannotGenerate(f"{self.table.identity}.{column.name} is NOT NULL and of type {column.type.name}, which the "
                             "generator does not draw yet")

    def magnitude(self, limit: int) -> int:
        """A positive number up to `limit`, as often small as middling or large."""
        bound = self.rng.choice([9, 999, 10**6, limit])
        return self.rng.randint(1, max(1, min(bound, limit)))

    def draw(self, t: VType) -> str | None:
        rng = self.rng
        if t.name == "integer":
            bits = t.int_param("bits")
            if not t.param("signed"):
                return str(self.magnitude(2**bits - 1))
            value = self.magnitude(2**(bits - 1) - 1)
            return str(-value if rng.random() < 0.3 else value)
        if t.name == "boolean":
            return rng.choice(["true", "false"])
        if t.name in ("decimal", "money"):
            if t.name == "money":           # the integer part stays below the type's bound, whatever the fraction
                scale, largest = 4, MONEY_WHOLE[t.int_param("precision")]
            else:
                scale = t.int_param("scale")
                largest = 10**(t.int_param("precision") - scale) - 1
            integer = self.magnitude(largest) if largest else 0
            fraction = rng.randint(0, 10**scale - 1) if scale else 0
            sign = "-" if rng.random() < 0.3 and (integer or fraction) else ""
            return f"{sign}{integer}" + (f".{fraction:0{scale}d}" if scale else "")
        if t.name == "float":
            value = self.magnitude(2**20) / 2**rng.randint(0, 8)    # exact in single and double precision
            return repr(-value if rng.random() < 0.3 else value)
        if t.name == "date":
            return self.day().isoformat()
        if t.name == "local_timestamp":
            return self.timestamp(t)
        if t.name == "time_of_day":
            digits = t.int_param("digits")
            clock = f"{rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}:{rng.randint(0, 59):02d}"
            return clock + (f".{rng.randint(0, 10**digits - 1):0{digits}d}" if digits else "")
        if t.name == "string":
            length = t.length()
            longest = SHORT_STRING if length == "unlimited" else min(int(length), SHORT_STRING)
            text = "".join(rng.choice(ALPHABET) for _ in range(rng.randint(1, longest)))
            return text.ljust(int(length)) if t.flag("fixed") and length != "unlimited" else text
        if t.name == "binary":
            length = t.length()
            size = (int(length) if t.flag("fixed") and length != "unlimited"
                    else rng.randint(1, 16 if length == "unlimited" else min(int(length), 16)))
            return bytes(rng.getrandbits(8) for _ in range(size)).hex()
        if t.name == "guid":
            h = f"{rng.getrandbits(128):032x}"
            return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"
        return None

    def day(self) -> datetime.date:
        return FIRST_DAY + datetime.timedelta(days=self.rng.randint(0, (LAST_DAY - FIRST_DAY).days))

    def timestamp(self, t: VType) -> str:
        rng = self.rng
        moment = f"{self.day().isoformat()}T{rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}"
        if t.str_param("rounding") == "minute":
            return moment + ":00"
        moment += f":{rng.randint(0, 59):02d}"
        if t.str_param("rounding") == "1/300 second":       # whole hundredths are exact on the 1/300-second grid
            return moment + f".{rng.randint(0, 99) * 10:03d}"
        digits = fraction_digits(t)
        if digits > 6:
            self.note(f"{self.table.identity}: the generator draws timestamps to the microsecond, so digits beyond the "
                      "sixth are always 0")
            return moment + f".{rng.randint(0, 999_999):06d}" + "0" * (digits - 6)
        return moment + (f".{rng.randint(0, 10**digits - 1):0{digits}d}" if digits else "")
