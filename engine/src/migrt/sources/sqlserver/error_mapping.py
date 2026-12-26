"""The SQL Server half of the error mapping (ADR 0019; spec section 6, "Errors"): the core's neutral error classes to SQL
Server's error numbers, messages and severities, as data ([`error-mapping.json`]).

The engine reads it to check it, to flag a comparison against a number it does not cover, and to put it into every delivered
project, where the support library applies it at run time. Rendering is the library's, so there is one interpreter."""
from __future__ import annotations

import functools
import hashlib
import json
import pathlib

from ...core.ir import Artefact, Node

PATH = pathlib.Path(__file__).with_name("error-mapping.json")

# The numbers a program may raise itself (THROW takes 50000 and above; RAISERROR of a text is 50000). A comparison against
# one of them is about the program's own errors, which the generated code raises with the number the program gave.
USER_NUMBERS_FROM = 50000


@functools.cache
def _loaded() -> str:
    return PATH.read_text(encoding="utf-8")


def load() -> dict:
    return json.loads(_loaded())


def version() -> str:
    """The hash of the content, not of the file's bytes, so a checkout with other line endings has the same version (ADR 0023)."""
    canonical = json.dumps(load(), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def mapped_numbers() -> set[int]:
    """Every number the mapping can give, not counting the ones the program supplies itself."""
    found: set[int] = set()
    for entry in load()["classes"].values():
        for part in entry.get("variants", [entry]):
            if isinstance(part["number"], int):
                found.add(part["number"])
    return found


def statement_numbers() -> set[int]:
    """The numbers of the errors that end only their statement, in any variant: the next statement runs."""
    return {part["number"] for entry in load()["classes"].values() for part in entry.get("variants", [entry])
            if isinstance(part["number"], int) and part.get("ends", entry.get("ends")) == "statement"}


def carries_on(*artefacts: Artefact) -> frozenset[int]:
    """The errors after which a procedure carries on where its conversion stops (ADR 0004), given it and every procedure it
    calls, directly or further down: none where any of them handles errors, else those that end only their statement, and
    their own RAISERROR's."""
    nodes = [node for artefact in artefacts for node in artefact.nodes()]
    if any(n.kind in ("try_catch", "last_statement_error")
           or (n.kind == "set_abort_on_error" and n.attrs["value"]) for n in nodes):
        return frozenset()
    # A RAISERROR of a text message gives 50000 and ends its statement. A THROW may give 50000 too and ends the batch:
    # where one might, the number says neither, and what the run left is compared.
    raisers = [n for n in nodes if n.kind == "raise_error"]
    own = {USER_NUMBERS_FROM}
    counts = (any(n.attrs["form"] == "raiserror" for n in raisers)
              and not any(n.attrs["form"] == "throw" and _may_give(n.child("number"), USER_NUMBERS_FROM) for n in raisers))
    return frozenset(statement_numbers() - own | (own if counts else set()))


def _may_give(number: Node, value: int) -> bool:
    return number.kind != "literal" or str(number.attrs.get("value")) == str(value)


def reserved_number() -> int:
    return int(load()["reserved"]["number"])


def covers(number: int) -> bool:
    """Whether a comparison of an error number against `number` is about an error the mapping reproduces. Zero (no error),
    the numbers the mapping gives and the numbers a program raises itself are covered. Anything else, such as a deadlock or
    an error in the system's own range with no class, is not: the generated code cannot raise it, and the comparison is
    flagged."""
    return number == 0 or number in mapped_numbers() or number >= USER_NUMBERS_FROM
