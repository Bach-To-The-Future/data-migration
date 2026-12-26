"""PROTOTYPE (issue #84): mutation operators on generated-style Python, by the groups of the spec's table.

`mutants(source, function)` lists every mutant as (group, what, source text). Only the artefact function's body is
mutated. The silent-difference group is empty here: the conversions under test call no helper that handles one.
"""
from __future__ import annotations

import ast
import copy

SWAPPED = {ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt,
           ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Div, ast.Div: ast.Mult, ast.BitAnd: ast.BitOr,
           ast.BitOr: ast.BitAnd, ast.And: ast.Or, ast.Or: ast.And}
JOINS = {"left_anti": "left_semi", "left_semi": "left_anti", "left": "inner"}
AGGREGATES = {"sum": "max", "max": "min", "min": "max", "count": "countDistinct"}
STATEMENT_CALLS = ("insert", "update", "delete", "print", "throw", "rethrow", "create_table_variable",
                   "set_xact_abort", "begin_transaction", "commit_transaction", "rollback_transaction")


def _sites(function: ast.FunctionDef):
    """(group, what, node index, change) for every place a mutation applies."""
    nodes = list(ast.walk(function))
    columns = sorted({n.args[0].value for n in nodes if _is_column(n)})
    for i, node in enumerate(nodes):
        if isinstance(node, ast.Compare) and type(node.ops[0]) in SWAPPED:
            yield "comparisons", f"swap {type(node.ops[0]).__name__}", i, "op"
        elif isinstance(node, (ast.BinOp, ast.BoolOp)) and type(node.op) in SWAPPED:
            yield "comparisons", f"swap {type(node.op).__name__}", i, "op"
        elif isinstance(node, ast.If):
            yield "comparisons", "negate condition", i, "negate"
        elif isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            yield "constants", f"{node.value} + 1", i, "plus"
            yield "constants", f"{node.value} - 1", i, "minus"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            name = node.func.attr
            if name in ("where", "filter") and isinstance(node.func.value, ast.AST):
                yield "filters", "drop a filter", i, "receiver"
            if _is_column(node) and len(columns) > 1:
                yield "filters", f"swap column {node.args[0].value}", i, "column"
            if name in ("coalesce",) and node.args:
                yield "nulls", "remove NULL handling", i, "first"
            if name in ("isNotNull", "isNull"):
                yield "nulls", f"negate {name}", i, "nullness"
            if name == "join" and len(node.args) >= 2:
                yield "joins", "swap join type", i, "join"
            if name == "join" and len(node.args) == 2:
                yield "joins", "make join left", i, "outer"
            if name in AGGREGATES and isinstance(node.func.value, ast.Name) and node.func.value.id == "F":
                yield "joins", f"swap aggregate {name}", i, "aggregate"
            if name == "orderBy":
                yield "joins", "drop a sort", i, "receiver"
                yield "joins", "reverse a sort", i, "reverse"
            if name in STATEMENT_CALLS:
                yield "statements", f"drop {name}", i, "drop"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_numbered":
            yield "statements", "number from one", i, "unnumbered"
    for i, node in enumerate(nodes):
        if isinstance(node, ast.Assign):
            yield "statements", "drop an assignment", i, "drop_assign"
        if isinstance(node, ast.If) and ast.unparse(node.test) == "attempt.error":
            yield "statements", "swallow the error (drop the except branch)", i, "drop_if"


def _is_column(node) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "col"
            and len(node.args) == 1 and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str))


class _Apply(ast.NodeTransformer):
    def __init__(self, target: ast.AST, change: str, columns: list[str]):
        self.target, self.change, self.columns = target, change, columns

    def visit(self, node):
        if node is not self.target:
            return self.generic_visit(node)
        change = self.change
        if change == "op":
            if isinstance(node, ast.Compare):
                node.ops[0] = SWAPPED[type(node.ops[0])]()
            else:
                node.op = SWAPPED[type(node.op)]()
            return node
        if change == "negate":
            node.test = ast.UnaryOp(ast.Not(), node.test)
            return node
        if change in ("plus", "minus"):
            node.value += 1 if change == "plus" else -1
            return node
        if change == "receiver":
            return node.func.value
        if change == "column":
            here = node.args[0].value
            prefix = here.rpartition(".")[0]
            others = [c for c in self.columns if c != here and c.rpartition(".")[0] == prefix] or \
                     [c for c in self.columns if c != here]
            node.args[0].value = others[self.columns.index(here) % len(others)]
            return node
        if change == "first":
            return node.args[0]
        if change == "nullness":
            node.func.attr = "isNull" if node.func.attr == "isNotNull" else "isNotNull"
            return node
        if change == "join":
            how = node.args[2].value if len(node.args) > 2 else "inner"
            node.args[2:] = [ast.Constant(JOINS.get(how, "left_anti"))]
            return node
        if change == "outer":
            node.args.append(ast.Constant("left"))
            return node
        if change == "aggregate":
            node.func.attr = AGGREGATES[node.func.attr]
            return node
        if change == "reverse":
            node.args = [ast.Call(ast.Attribute(a, "desc"), [], []) for a in node.args]
            return node
        if change == "drop":
            return ast.Constant(None)
        if change == "unnumbered":                                    # the sequence is never drawn: numbers from 1
            node.func = ast.Name("_from_one")
            return node
        if change == "drop_assign":
            return ast.Pass()
        if change == "drop_if":
            return ast.Pass()
        raise ValueError(change)


FROM_ONE = '''
def _from_one(ss, frame, sequence, column, order, count):
    return frame.withColumn(column, F.row_number().over(Window.orderBy(*order)).cast("int"))
'''


def mutants(source: str, function: str) -> list[tuple[str, str, str]]:
    tree = ast.parse(source)
    found = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == function)
    out, seen = [], {ast.unparse(tree)}
    for group, what, index, change in list(_sites(found)):
        made = copy.deepcopy(tree)
        body = next(n for n in made.body if isinstance(n, ast.FunctionDef) and n.name == function)
        nodes = list(ast.walk(body))
        columns = sorted({n.args[0].value for n in nodes if _is_column(n)})
        made = _Apply(nodes[index], change, columns).visit(made)
        text = ast.unparse(ast.fix_missing_locations(made))
        if text not in seen:
            seen.add(text)
            out.append((group, what, text + (FROM_ONE if change == "unnumbered" else "")))
    return out
