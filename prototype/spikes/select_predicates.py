"""PROTOTYPE (issue #84), S3: the 10 hardest predicates of the development corpus, by a score fixed before any of them
was encoded (criteria.md). The release hold-out is never read. Run in the toolbox; prints JSON."""
from __future__ import annotations

import json
import re
import sys

import common

sys.path.insert(0, str(common.ROOT / "tools"))
import corpus_blockers  # noqa: E402
from migrt.sources.sqlserver import parser  # noqa: E402

DATE_FUNCTIONS = {"DATEADD", "DATEDIFF", "DATEPART", "GETDATE", "SYSDATETIME", "EOMONTH", "DATEFROMPARTS", "YEAR",
                  "MONTH", "DAY"}


CATALOG = re.compile(r"\bsys\.|\bschema_id\b", re.IGNORECASE)


def children(node):
    for prop in node.GetType().GetProperties():
        if prop.GetIndexParameters().Length or prop.Name == "ScriptTokenStream":
            continue
        value = getattr(node, prop.Name, None)
        if value is None or isinstance(value, (str, int, bool)):
            continue
        if hasattr(value, "StartOffset"):
            yield value
        elif hasattr(value, "Count"):
            for item in value:
                if hasattr(item, "StartOffset"):
                    yield item


def walk(node):
    yield node
    for child in children(node):
        yield from walk(child)


def kind(node) -> str:
    return str(node.GetType().Name)


def predicates(tree):
    for node in walk(tree):
        name = kind(node)
        if name in ("WhereClause", "HavingClause") and node.SearchCondition is not None:
            yield name[:-6].upper(), node.SearchCondition
        elif name in ("IfStatement", "WhileStatement"):
            yield name[:-9].upper(), node.Predicate
        elif name == "SearchedWhenClause":
            yield "CASE WHEN", node.WhenExpression
        elif name == "QualifiedJoin":
            yield "JOIN", node.SearchCondition


def score(predicate) -> tuple[int, dict]:
    parts: dict[str, int] = {}

    def add(what: str, points: int) -> None:
        parts[what] = parts.get(what, 0) + points

    for node in walk(predicate):
        name = kind(node)
        if name in ("ExistsPredicate", "ScalarSubquery", "SubqueryComparisonPredicate"):
            add("subquery", 4)
        elif name == "InPredicate" and node.Subquery is None:
            add("atom", 1)
        elif name == "LikePredicate":
            add("like", 3)
        elif name in ("FunctionCall", "CastCall", "ConvertCall", "CoalesceExpression", "NullIfExpression", "IIfCall",
                      "LeftFunctionCall", "RightFunctionCall", "TryCastCall", "TryConvertCall"):
            add("function", 2)
            if name == "FunctionCall" and node.FunctionName.Value.upper() in DATE_FUNCTIONS:
                add("date", 2)
        elif name == "StringLiteral":
            add("string literal", 2)
        elif name in ("GlobalVariableExpression", "NextValueForExpression", "ParameterlessCall"):
            add("session value", 2)
        elif name in ("BooleanComparisonExpression", "BooleanIsNullExpression", "BooleanTernaryExpression"):
            add("atom", 1)
        elif name in ("BooleanNotExpression", "BinaryExpression"):
            add("operator", 1)
    return sum(parts.values()), parts


def select() -> dict:
    snapshot = corpus_blockers.extract_corpus()
    members = corpus_blockers.membership.Membership.load()
    found = []
    for obj in sorted(snapshot.objects, key=lambda o: o.identity):
        if not obj.has_fact("source_text"):
            continue
        try:
            if members.held_out(obj.identity):
                continue
        except corpus_blockers.membership.MembershipError:         # not one of the corpus's artefacts
            continue
        text = str(obj.fact("source_text").value)
        try:
            tree = parser.parse(obj.identity, text, 160, True).tree
        except parser.ParseFailed:
            continue
        for where, predicate in predicates(tree):
            points, parts = score(predicate)
            written = text[predicate.StartOffset:predicate.StartOffset + predicate.FragmentLength]
            found.append({"artefact": obj.identity, "clause": where, "line": predicate.StartLine, "score": points,
                          "parts": parts, "text": written})
    found.sort(key=lambda p: (-p["score"], p["artefact"], p["line"]))
    def top(candidates: list) -> list:
        chosen, per = [], {}
        for p in candidates:
            if per.get(p["artefact"], 0) < 2 and len(chosen) < 10 and p["text"] not in [c["text"] for c in chosen]:
                chosen.append(p)
                per[p["artefact"]] = per.get(p["artefact"], 0) + 1
        return chosen

    # "chosen" is the list criteria.md fixes. "chosen_data" was added after seeing that six of those ten read SQL
    # Server's catalog views, which no test data can reach: it is reported beside the verdict, and never decides it.
    return {"predicates": len(found), "chosen": top(found),
            "chosen_data": top([p for p in found if not CATALOG.search(p["text"])])}


def main() -> None:
    print(json.dumps(select(), indent=1))


if __name__ == "__main__":
    main()
