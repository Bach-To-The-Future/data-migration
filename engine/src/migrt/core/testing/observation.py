"""The observation format (glossary "Observation"), shared by every source and target: what one execution of an artefact
produced. Each runner returns one; neither runner compares anything.

Values are canonical text (inputs.py) as far as the runner's side can give it; comparison brings both to the original's
precision. A column's `type` is the side's own description: a source gives the vocabulary type
(`{"vocabulary": {...}}`), a target its own type name (such as `{"spark": "int"}`), and the type mapping the caller gives
the comparison relates the two.
"""
from __future__ import annotations

import dataclasses
import json


@dataclasses.dataclass(frozen=True)
class Column:
    name: str
    type: dict


@dataclasses.dataclass(frozen=True)
class ResultSet:
    columns: tuple[Column, ...]
    rows: tuple[tuple[str | None, ...], ...]

    def to_data(self) -> dict:
        return {"columns": [{"name": c.name, "type": c.type} for c in self.columns], "rows": [list(r) for r in self.rows]}

    @staticmethod
    def from_data(data: dict) -> "ResultSet":
        return ResultSet(tuple(Column(c["name"], c["type"]) for c in data["columns"]), tuple(tuple(r) for r in data["rows"]))


@dataclasses.dataclass(frozen=True)
class Failure:
    """An error the execution raised. A source gives its number, severity and state; a target gives what its own
    failure carries (the number its error mapping gives, where it gave one) and the text."""
    number: int | None
    severity: int | None
    state: int | None
    text: str


@dataclasses.dataclass(frozen=True)
class Observation:
    result_sets: tuple[ResultSet, ...] = ()
    error: Failure | None = None
    messages: tuple[str, ...] = ()
    row_counts: tuple[int, ...] = ()
    output_parameters: dict = dataclasses.field(default_factory=dict)
    return_value: int | None = None
    after_state: dict[str, ResultSet] = dataclasses.field(default_factory=dict)   # by identity: every table written, and for a procedure read
    later_errors: tuple[Failure, ...] = ()           # errors after the first, kept; the first is the one compared

    def to_json(self) -> str:
        return json.dumps({
            "result_sets": [r.to_data() for r in self.result_sets],
            "error": dataclasses.asdict(self.error) if self.error else None,
            "messages": list(self.messages), "row_counts": list(self.row_counts),
            "output_parameters": self.output_parameters, "return_value": self.return_value,
            "after_state": {name: r.to_data() for name, r in self.after_state.items()},
            "later_errors": [dataclasses.asdict(e) for e in self.later_errors],
        }, ensure_ascii=False, sort_keys=True)

    @staticmethod
    def from_json(text: str) -> "Observation":
        data = json.loads(text)
        return Observation(
            result_sets=tuple(ResultSet.from_data(r) for r in data["result_sets"]),
            error=Failure(**data["error"]) if data["error"] else None,
            messages=tuple(data["messages"]), row_counts=tuple(data["row_counts"]),
            output_parameters=data["output_parameters"], return_value=data["return_value"],
            after_state={name: ResultSet.from_data(r) for name, r in data["after_state"].items()},
            later_errors=tuple(Failure(**e) for e in data.get("later_errors", [])))
