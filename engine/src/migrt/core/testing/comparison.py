"""Comparing two observations (spec "Reconciliation", Comparing), first cut: the rules the reconciliation tracer needs.

- **Rows** are compared as multisets, in every result set and in the after-state of every table written.
- **Column names** exactly; **types** through the type mapping, which the caller gives as `same_type`: the core
  knows neither side's types.
- **Values** in canonical text (`normalise`): the original's are brought to their type's precision and scale
  (decimals and money at their scale, timestamps at the fractional digits the type keeps); the generated code's are
  written the same way only where that loses nothing, so a digit it has beyond the original's precision is a
  difference, never cut off. Strings exactly, case and trailing spaces included.
- **Output parameters**, where neither side raised an error: names, types through the type mapping, and values by the
  same rules as a result set's cells.
- **Errors**: one side only is a difference; on both, the number and severity must match (the text is not deciding).
  Messages are not compared yet. Where the original raised an error it carries on after and the conversion stops at
  (ADR 0004), the testing module's layers compare the error alone.

Every difference has its data-quality dimension. A row that differs in one value shows as one missing and one extra
row, classed under completeness: pairing rows by key to class a value under accuracy, tolerances, exclusions,
plan-dependent properties and the error and message rules in full are the full comparison rules, not built yet.
"""
from __future__ import annotations

import collections
import dataclasses
import decimal
from typing import Callable

from ..ir import VType
from .inputs import fraction_digits
from .observation import Observation, ResultSet

# Part of the test definition's fingerprint: change it whenever a rule here changes.
VERSION = "tracer-3"
DIMENSIONS = ("Completeness", "Uniqueness", "Validity", "Accuracy", "Consistency", "Conformity", "Timeliness")

SameType = Callable[[dict, dict], bool]


@dataclasses.dataclass(frozen=True)
class Difference:
    dimension: str
    what: str
    text: str
    where: str = ""                    # "result set 1", "output parameter @name", or the table of an after-state
    rows: tuple[tuple[str | None, ...], ...] = ()

    def to_json(self) -> dict:
        return {"dimension": self.dimension, "what": self.what, "text": self.text, "where": self.where,
                "rows": [list(r) for r in self.rows]}


def leading(differences: list[Difference]) -> str | None:
    """The first dimension hit, in the spec's order: what a failure leads with."""
    hit = {d.dimension for d in differences}
    return next((d for d in DIMENSIONS if d in hit), None)


def compare(expected: Observation, actual: Observation, *, same_type: SameType) -> list[Difference]:
    """The differences between the original's observation (`expected`) and the generated code's (`actual`)."""
    found = _errors(expected, actual)
    if len(expected.result_sets) != len(actual.result_sets):
        found.append(Difference("Completeness", "result sets",
                                f"the original gave {len(expected.result_sets)} result sets and the generated code "
                                f"{len(actual.result_sets)}"))
    else:
        for i, (e, a) in enumerate(zip(expected.result_sets, actual.result_sets), start=1):
            found += _rows(e, a, f"result set {i}", same_type)
    for table in sorted(set(expected.after_state) | set(actual.after_state)):
        if table not in expected.after_state or table not in actual.after_state:
            side = "the original" if table in expected.after_state else "the generated code"
            found.append(Difference("Completeness", "table written", f"only {side} wrote {table}", table))
        else:
            found += _rows(expected.after_state[table], actual.after_state[table], table, same_type)
    if expected.error is None and actual.error is None:
        found += _outputs(expected.output_parameters, actual.output_parameters, same_type)
    return found


def _outputs(expected: dict, actual: dict, same_type: SameType) -> list[Difference]:
    found = []
    for name in sorted(set(expected) | set(actual)):
        where = f"output parameter {name}"
        if name not in expected or name not in actual:
            side = "the original" if name in expected else "the generated code"
            found.append(Difference("Completeness", "output parameter", f"only {side} gave a value of {name}", where))
            continue
        e, a = expected[name], actual[name]
        if not same_type(e["type"], a["type"]):
            found.append(Difference("Validity", "output parameter type",
                                    f"{name}: the original's type {e['type']} does not map to the generated code's "
                                    f"{a['type']}", where))
            continue
        t = VType.from_json(e["type"]["vocabulary"]) if "vocabulary" in e["type"] else None
        if normalise(t, e["value"], original=True) != normalise(t, a["value"], original=False):
            found.append(Difference("Accuracy", "output parameter", f"the original left {name} as {e['value']!r}, the "
                                                                    f"generated code as {a['value']!r}", where))
    return found


def _errors(expected: Observation, actual: Observation) -> list[Difference]:
    e, a = expected.error, actual.error
    if e is None and a is None:
        return []
    if e is None or a is None:
        raised, text = ("the generated code", a.text) if a is not None else ("the original", e.text if e else "")
        return [Difference("Validity", "error", f"only {raised} raised an error: {text}")]
    if (e.number, e.severity) != (a.number, a.severity):
        return [Difference("Validity", "error", f"the original raised error {e.number} at severity {e.severity} "
                                                f"({e.text}); the generated code error {a.number} at severity "
                                                f"{a.severity} ({a.text})")]
    return []


def _rows(expected: ResultSet, actual: ResultSet, where: str, same_type: SameType) -> list[Difference]:
    names_e, names_a = [c.name for c in expected.columns], [c.name for c in actual.columns]
    if names_e != names_a:
        return [Difference("Validity", "column name", f"the original's columns are {names_e}, the generated code's "
                                                      f"{names_a}", where)]
    found = [Difference("Validity", "column type", f"column {e.name}: the original's type {e.type} does not map to "
                                                   f"the generated code's {a.type}", where)
             for e, a in zip(expected.columns, actual.columns) if not same_type(e.type, a.type)]
    if found:
        return found
    types = [VType.from_json(c.type["vocabulary"]) if "vocabulary" in c.type else None for c in expected.columns]

    def counted(rs: ResultSet, original: bool) -> collections.Counter:
        return collections.Counter(tuple(normalise(t, v, original=original) for t, v in zip(types, row))
                                   for row in rs.rows)

    e, a = counted(expected, True), counted(actual, False)
    missing: list[tuple] = []
    extra: list[tuple] = []
    duplicated: list[tuple] = []
    for row in sorted(e.keys() | a.keys(), key=repr):
        if a[row] < e[row]:
            missing += [row] * (e[row] - a[row])
        elif a[row] > e[row]:
            if e[row]:
                duplicated.append(row)
            else:
                extra += [row] * a[row]
    if missing:
        found.append(Difference("Completeness", "missing row", f"{len(missing)} rows of the original's are missing "
                                                               "from the generated code's", where, tuple(missing)))
    if extra:
        found.append(Difference("Completeness", "extra row", f"{len(extra)} rows of the generated code's are not in "
                                                             "the original's", where, tuple(extra)))
    if duplicated:
        found.append(Difference("Uniqueness", "duplicate row", f"{len(duplicated)} rows appear more often in the "
                                                               "generated code's than in the original's", where,
                                tuple(duplicated)))
    return found


def normalise(t: VType | None, text: str | None, *, original: bool) -> str | None:
    """A value's canonical text at the original's precision and scale (`t` is the original's type). The original's
    value is brought to it; the generated code's only where nothing is lost, and is otherwise left as it is."""
    if text is None or t is None:
        return text
    if t.name in ("decimal", "money"):
        scale = 4 if t.name == "money" else t.int_param("scale")
        with decimal.localcontext() as context:
            context.prec = 80                            # wider than any decimal: nothing rounds by accident
            value = decimal.Decimal(text)
            at_scale = value.quantize(decimal.Decimal(1).scaleb(-scale))
        return str(at_scale) if original or at_scale == value else text
    if t.name == "local_timestamp":
        digits = fraction_digits(t)
        whole, _, fraction = text.partition(".")
        if not original:
            fraction = fraction.rstrip("0")
            if len(fraction) > digits:
                return text
        return whole + (f".{fraction[:digits].ljust(digits, '0')}" if digits else "")
    if t.name == "guid":
        return text.lower()
    if t.name == "float":
        return repr(float(text))
    return text
