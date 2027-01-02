"""Lowering of T-SQL queries into the logical plan (spec section 4, item 3).

A query keeps the source's names (aliases, common table expression names) and its order of
steps: the row sources (`read_table`, `named_query`, `call_table_function`, `read_values`,
`shred_xml`, `pivot`, `external_reference`) joined by `join` and `lateral_join`, then
`filter` for WHERE, then one `project` or `aggregate` step holding the key expressions, the
HAVING condition (`having`) and the select list (`output`), then `distinct`, `sort`, and `limit` or
`skip_and_limit`. A set operation is `union`, `intersect` or `except` over `left` and `right`.
FOR JSON is a `to_json` over all of these (`input`), with one output (`output_name`): `mode` "path" or "auto", `root`
(None without ROOT, "root" for a bare ROOT), `include_nulls`, `array_wrapper`, and `columns`, each column's `name` as
written and its `table`: under "auto" the alias, else the name as FROM writes it, of the row source of this query that
the column is read from; None for a computed column, and under "path".
Common table expressions are `named_query` children of the outermost step, role `definition`.

Roles: a step's input is `input` (`left` and `right` for a join, a set operation); a join's
`condition`; a sort key is `order`, with a `direction`; a limit's `count` and a skip's `skip`.
Columns of a select list can be read by name in ORDER BY through the relation `(output)`.
Table, join and query hints are kept as `hints` and `query_hints` and listed on the artefact.
"""
from __future__ import annotations

from ...core.ir import UNKNOWN, Node, VType
from ...core.scopes import is_global_temp_table
from . import names
from . import types as T
from .expressions import UNLOWERED, Expressions, Opaque, Relation, as_role, type_name, untyped, unwrapped
from .extractor import SOURCE
from .parser import ParseFailed, bounds, parse, walk

JOINS = {"Inner": "inner", "LeftOuter": "left", "RightOuter": "right", "FullOuter": "full"}
OUTPUT = "(output)"
JSON_OUTPUT = "JSON_F52E2B61-18A1-11d1-B105-00805F49916B"     # the name SQL Server gives the column FOR JSON returns
JSON_OPTIONS = {"Path", "Auto", "Root", "IncludeNullValues", "WithoutArrayWrapper"}
PIVOT_AGGREGATES = {"SUM": "sum", "AVG": "average", "MIN": "minimum", "MAX": "maximum", "COUNT": "count_values"}


# Why a read of a global temp table that nothing in the artefact creates is manual work.
GLOBAL_NOT_CREATED = ("the global temp table {0} is not created by any statement before this one in the artefact: it "
                      "depends on another session, so it is manual work")
GLOBAL_OUT_OF_SCOPE = ("the global temp table {0} is not in scope here under this name, so what is done with it here is "
                       "manual work")
GLOBAL_KEPT = ("the global temp table {0} is not in scope here: a statement that creates it is kept as written, so it "
               "declares nothing")


class Queries(Expressions):
    def __init__(self, *args):
        super().__init__(*args)
        self.ctes: list[dict[str, Relation]] = []
        self.last_frame: dict[str, Relation] = {}   # the row sources of the query specification lowered last
        self.trigger_table: str | None = None       # set while lowering a trigger: `inserted` and `deleted` read it

    # ------------------------------------------------------------------ statements and query expressions

    def select_statement(self, select, *, into: bool = False) -> tuple[Node, list[tuple[str, VType]]]:
        """A SELECT statement with its common table expressions, XML namespaces and query hints. `into` lets the
        caller take the INTO clause (a temp table), which is otherwise refused."""
        with_ = select.WithCtesAndXmlNamespaces
        self.ctes.append({})
        namespaces = self.xml_namespaces
        definitions: list[Node] = []
        try:
            if with_ is not None:
                if with_.XmlNamespaces is not None:
                    self.xml_namespaces = [self.text_of(x) for x in with_.XmlNamespaces.XmlNamespacesElements]
                for cte in with_.CommonTableExpressions:
                    definitions.append(self.common_table_expression(cte))
            if select.Into is not None and not into:
                raise Opaque(select, "SELECT INTO creates a table: it is not lowered")
            plan, outputs = self.query_expression(select.QueryExpression)
        finally:
            self.ctes.pop()
            self.xml_namespaces = namespaces        # a statement's XML namespaces end with it
        plan.children += definitions
        if select.OptimizerHints is not None and select.OptimizerHints.Count:
            plan.attrs = dict(plan.attrs, query_hints=[self.query_hint(h) for h in select.OptimizerHints])
        return plan, outputs

    def common_table_expression(self, cte) -> Node:
        name = str(cte.ExpressionName.Value)
        found = []

        def visit(f):
            if type_name(f) == "NamedTableReference" and f.SchemaObject.SchemaIdentifier is None \
                    and self.fold(str(f.SchemaObject.BaseIdentifier.Value)) == self.fold(name):
                found.append(f)
        walk(cte.QueryExpression, visit)
        if found:
            raise Opaque(cte, f"the common table expression {name} refers to itself: recursive named queries are "
                              "not lowered yet", "recursive_named_query")
        plan, outputs = self.query_expression(cte.QueryExpression)
        outputs = self.renamed(cte, plan, outputs, cte.Columns)
        holds_json = bool(self.json_clauses(cte.QueryExpression)) or self.reads_json(cte.QueryExpression)
        self.ctes[-1][self.fold(name)] = Relation(name, dict(outputs), None, json=holds_json)
        return Node("named_query", self.span(cte), None, {"name": name}, [as_role(plan, "query")], role="definition")

    def renamed(self, fragment, plan: Node | None, outputs, columns) -> list[tuple[str, VType]]:
        """The outputs under a column list written after a name (`AS t (a, b)`); a plan's output nodes take the names."""
        if columns is None or not columns.Count:
            return outputs
        if columns.Count != len(outputs):
            raise Opaque(fragment, "the column list names a different number of columns than the query returns")
        new_names = [str(c.Value) for c in columns]
        if plan is not None:
            self.rename_outputs(plan, new_names)
        return [(name, t) for name, (_, t) in zip(new_names, outputs)]

    def rename_outputs(self, plan: Node, new_names: list[str]) -> None:
        if plan.kind == "to_json":
            plan.attrs = dict(plan.attrs, output_name=new_names[0])
            return
        block = plan
        while block.kind not in ("project", "aggregate"):
            block = block.children_with("input" if block.children_with("input") else "left")[0]
        renamed = {}
        for output, new in zip(block.children_with("output"), new_names):
            renamed[output.attrs["output_name"]] = new
            output.attrs = dict(output.attrs, output_name=new)
        for node in plan.walk():
            if node.kind == "column" and node.attrs.get("relation") == OUTPUT:
                node.attrs = dict(node.attrs, column=renamed.get(node.attrs["column"], node.attrs["column"]))

    def query_expression(self, qe) -> tuple[Node, list[tuple[str, VType]]]:
        clause = qe.ForClause          # it can follow a set operation or a parenthesised query too
        kind = None if clause is None else type_name(clause)
        if kind == "JsonForClause":
            return self.json_query(qe, clause)
        if kind not in (None, "UpdateForClause", "ReadOnlyForClause"):     # those two are a cursor's (cursors.py)
            raise Opaque(qe, f"FOR {'BROWSE' if kind == 'BrowseForClause' else 'XML'} is not lowered yet")
        return self.rows_of(qe)

    def rows_of(self, qe) -> tuple[Node, list[tuple[str, VType]]]:
        """A query expression without its FOR clause."""
        kind = type_name(qe)
        if kind == "QuerySpecification":
            return self.specification(qe)
        if kind == "QueryParenthesisExpression":
            plan, outputs = self.query_expression(qe.QueryExpression)
        elif kind == "BinaryQueryExpression":
            plan, outputs = self.set_operation(qe)
        else:
            raise Opaque(qe, f"{kind} is not lowered yet")
        aliases = {self.fold(name): (name, t) for name, t in outputs}
        return self.finish(qe, plan, outputs, lambda element: self.output_key(element.Expression, aliases, outputs,
                                                                                True)), outputs

    def set_operation(self, qe) -> tuple[Node, list[tuple[str, VType]]]:
        # Only a statement's own query may have FOR JSON or FOR XML over a set operation. Where SQL Server refuses it,
        # the parser hangs the clause on the last SELECT, which must not be formatted by itself.
        last = qe
        while type_name(last) != "QuerySpecification":
            last = last.SecondQueryExpression if type_name(last) == "BinaryQueryExpression" else last.QueryExpression
            kind = None if last.ForClause is None else type_name(last.ForClause)
            if kind == "JsonForClause":
                raise Opaque(qe, "FOR JSON over a set operation is lowered only on the query of a statement, not here", "to_json")
            if kind == "XmlForClause":
                raise Opaque(qe, "FOR XML over a set operation is not lowered yet")
        left, left_outputs = self.query_expression(qe.FirstQueryExpression)
        right, right_outputs = self.query_expression(qe.SecondQueryExpression)
        if len(left_outputs) != len(right_outputs):
            raise Opaque(qe, "the queries of a set operation return different numbers of columns")
        outputs, rules = [], []
        for (name, a), (other, b) in zip(left_outputs, right_outputs):
            if "unknown" in (a.name, b.name):
                raise Opaque(qe, untyped(name if a.name == "unknown" else other))
            if T.needs_conversion(a, b) or a.name == "xml":
                raise Opaque(qe, f"a set operation over {a} and {b} needs conversions: not lowered yet")
            outputs.append((name, T.unified(a, b)))
            rules.append(self.rule_of_types(qe, a, b) if T.is_string(a) else None)
        operation = str(qe.BinaryQueryExpressionType)
        kind = {"Union": "union", "Intersect": "intersect", "Except": "except"}.get(operation)
        if kind is None:
            raise Opaque(qe, f"{operation} is not lowered yet")
        attrs: dict = {"all": bool(qe.All)} if kind == "union" else {}
        if any(rules) and not (kind == "union" and qe.All):
            attrs["rules"] = rules
        return Node(kind, self.span(qe), None, attrs, [as_role(left, "left"), as_role(right, "right")]), outputs

    # ------------------------------------------------------------------ FOR JSON

    def json_query(self, qe, clause) -> tuple[Node, list[tuple[str, VType]]]:
        def unlowered(form: str) -> Opaque:
            return Opaque(qe, f"FOR JSON {form} is not lowered yet", "to_json")

        # the query's own text, and every row source of an enclosing query, whose columns it can name
        outer = [r.ref for frame in self.scopes for r in frame.values() if r.ref is not None]
        if self.json_clauses(qe) - self.direct_json(qe) or self.reads_json(qe) \
                or any(self.json_clauses(ref) or self.reads_json(ref) for ref in outer):
            raise unlowered("over a query that holds another FOR JSON other than as a subquery column")
        options = {str(o.OptionKind): o.Value for o in clause.Options}
        unknown = sorted(set(options) - JSON_OPTIONS)
        if unknown:
            raise unlowered(f"with the option {', '.join(unknown)}")
        mode = "auto" if "Auto" in options else "path"
        if mode == "auto" and type_name(qe) == "QueryParenthesisExpression":
            raise unlowered("AUTO over a parenthesised query")
        plan, outputs = self.rows_of(qe)
        tables: list[str | None] = [None] * len(outputs)
        if mode == "auto":
            first = qe
            while type_name(first) != "QuerySpecification":
                first = first.QueryExpression if type_name(first) == "QueryParenthesisExpression" \
                    else first.FirstQueryExpression
            for item in first.SelectElements:
                if type_name(item) == "SelectScalarExpression" and item.ColumnName is None:
                    e = unwrapped(item.Expression)
                    if type_name(e) != "ColumnReferenceExpression" or str(e.ColumnType) != "Regular":
                        raise unlowered("AUTO with an output that has no name")
        if mode == "auto" and type_name(qe) == "QuerySpecification":
            frame = self.last_frame
            if any(r.recased for r in frame.values()):
                raise unlowered("AUTO over a common table expression named in another letter case than declared")
            for item in qe.SelectElements:
                if type_name(item) == "SelectScalarExpression" \
                        and self.may_become_a_column(unwrapped(item.Expression)):
                    raise unlowered("AUTO over a CASE, IIF, COALESCE or NULLIF that SQL Server may reduce to a column")
            block = plan
            while block.kind not in ("project", "aggregate"):
                block = block.child("input")
            for i, node in enumerate(block.children_with("output")):
                inner = node
                while inner.kind in ("convert", "try_convert", "convert_with_style") \
                        and inner.type == inner.child("argument").type:
                    inner = inner.child("argument")
                if inner is not node and inner.kind == "column":
                    raise unlowered("AUTO over a column converted to its own type")
                if node.kind == "column" and "collate" not in node.attrs:
                    relation = frame.get(self.fold(node.attrs["relation"]))
                    tables[i] = None if relation is None else relation.written
        root = None
        if "Root" in options:
            root = "root" if options["Root"] is None else str(options["Root"].Value)
        result = T.varchar(T.UNLIMITED, self.default_label, True)
        attrs = {"mode": mode, "root": root, "include_nulls": "IncludeNullValues" in options,
                 "array_wrapper": "WithoutArrayWrapper" not in options,
                 "columns": [{"name": name, "table": table} for (name, _), table in zip(outputs, tables)],
                 "output_name": JSON_OUTPUT}
        return Node("to_json", self.span(qe), result, attrs, [as_role(plan, "input")]), [(JSON_OUTPUT, result)]

    def json_clauses(self, fragment) -> set[int]:
        """Where each FOR JSON clause in a fragment starts."""
        found: set[int] = set()
        walk(fragment, lambda f: found.add(bounds(f)[0]) if type_name(f) == "JsonForClause" else None)
        return found

    def direct_json(self, qe, *, nested: bool = False) -> set[int]:
        """The FOR JSON clauses a FOR JSON query may hold: its own, and those of the FOR JSON subqueries that are its
        columns, at any depth. A `nested` query that has none of its own gives none."""
        found: set[int] = set()
        while True:
            if qe.ForClause is not None and type_name(qe.ForClause) == "JsonForClause":
                found.add(bounds(qe.ForClause)[0])
            if type_name(qe) != "QueryParenthesisExpression":
                break
            qe = qe.QueryExpression
        if type_name(qe) == "QuerySpecification" and (found or not nested):
            for item in qe.SelectElements:
                if type_name(item) == "SelectScalarExpression":
                    e = unwrapped(item.Expression)
                    if type_name(e) == "ScalarSubquery":
                        found |= self.direct_json(e.QueryExpression, nested=True)
        return found

    def reads_json(self, fragment) -> bool:
        """Whether a fragment reads a row source that may pass on the text of a FOR JSON: a common table expression, a
        view or an inline function that holds one."""
        found: list = []

        def visit(f):
            kind = type_name(f)
            if kind not in ("NamedTableReference", "SchemaObjectFunctionTableReference"):
                return
            obj = f.SchemaObject
            parts = tuple(str(i.Value) for i in obj.Identifiers)
            if obj.ServerIdentifier is not None or parts[-1].startswith("#"):
                return
            if kind == "NamedTableReference":
                if len(parts) == 1:
                    name = self.fold(parts[0])
                    relation = next((frame[name] for frame in reversed(self.ctes) if name in frame), None)
                    if relation is not None:
                        if relation.json:
                            found.append(f)
                        return
                kinds = {"table", "view"}
            else:
                kinds = {"inline_function", "table_function"}
            try:
                identity = self.reader.resolve(parts, dict(self.name_context, kinds=kinds))
            except names.AmbiguousName:
                return          # the reference itself is manual work
            if identity is not None and self.object_holds_json(identity, set()):
                found.append(f)
        walk(fragment, visit)
        return bool(found)

    def object_holds_json(self, identity: str, seen: set[str]) -> bool:
        """Whether a view or inline function may pass on the text of a FOR JSON: its own, or that of a view or inline
        function it reads. SQL Server embeds such a column as JSON, where the representation has a plain string. One
        whose text or references cannot be read is taken to."""
        kind = self.reader.kind_of(identity)
        if identity in seen or kind not in ("view", "inline_function"):
            return False
        seen.add(identity)
        if not self.reader.value(identity, "extractable"):
            return True
        level = self.reader.value(identity.split(".", 1)[0], "compatibility_level", SOURCE)
        try:
            parsed = parse(identity, str(self.reader.value(identity, "source_text")), level,
                           bool(self.reader.value(identity, "quoted_identifier", SOURCE)))
        except ParseFailed:
            return True
        if self.json_clauses(parsed.tree) or not self.reader.has_fact(identity, "references"):
            return True
        return any(r.get("resolved") and self.object_holds_json(r["resolved"], seen)
                   for r in self.reader.value(identity, "references"))

    def may_become_a_column(self, e) -> bool:
        """Whether SQL Server may rewrite an expression to a column it holds while compiling, which under AUTO moves
        the output to that column's table: a CASE, IIF, COALESCE or NULLIF with a part decided without reading a row,
        also under CAST or CONVERT."""
        while type_name(e) in ("CastCall", "ConvertCall", "TryCastCall", "TryConvertCall"):
            e = unwrapped(e.Parameter)

        def holds(fragment, *types: str) -> bool:
            found: list = []
            walk(fragment, lambda f: found.append(f) if type_name(f) in types else None)
            return bool(found)

        def reads(fragment) -> bool:
            return holds(fragment, "ColumnReferenceExpression", "VariableReference")

        def predicates(condition):
            kind = type_name(condition)
            if kind == "BooleanBinaryExpression":
                return predicates(condition.FirstExpression) + predicates(condition.SecondExpression)
            if kind in ("BooleanNotExpression", "BooleanParenthesisExpression"):
                return predicates(condition.Expression)
            return [condition]

        kind = type_name(e)
        if kind == "CoalesceExpression":
            return any(not reads(a) or holds(a, "NullLiteral") for a in list(e.Expressions)[:-1])
        if kind == "NullIfExpression":
            return holds(e.SecondExpression, "NullLiteral")
        if kind == "SimpleCaseExpression":
            return not reads(e.InputExpression) or holds(e.InputExpression, "NullLiteral") \
                or any(holds(w.WhenExpression, "NullLiteral") for w in e.WhenClauses)
        if kind == "IIfCall":
            conditions = [e.Predicate]
        elif kind == "SearchedCaseExpression":
            conditions = [w.WhenExpression for w in e.WhenClauses]
        else:
            return False
        return any(holds(c, "NullLiteral") or not all(reads(p) for p in predicates(c)) for c in conditions)

    # ------------------------------------------------------------------ one query specification

    def specification(self, spec) -> tuple[Node, list[tuple[str, VType]]]:
        source = Node("read_values", self.span(spec), None, {"columns": [], "rows": 1, "alias": None})
        self.scopes.append({})
        try:
            if spec.FromClause is not None:
                refs = [self.table_reference(r) for r in spec.FromClause.TableReferences]
                source = refs[0]
                for extra in refs[1:]:
                    source = Node("join", self.span(spec.FromClause), None, {"kind": "cross"},
                                  [as_role(source, "left"), as_role(extra, "right")])
            if spec.WhereClause is not None:
                condition = self.predicate(spec.WhereClause.SearchCondition)
                source = Node("filter", self.span(spec.WhereClause), None, {},
                              [as_role(source, "input"), as_role(condition, "condition")])
            block, outputs = self.select_block(spec, source)
            aliases = {self.fold(name): (name, t) for name, t in outputs}
            plan = block
            if str(spec.UniqueRowFilter) == "Distinct":
                rules = [self.rule_of_types(spec, t) if T.is_string(t) else None for _, t in outputs]
                plan = Node("distinct", self.span(spec), None, {"rules": rules} if any(rules) else {},
                            [as_role(plan, "input")])
            plan = self.finish(spec, plan, outputs, lambda element: self.output_key(element.Expression, aliases,
                                                                                   outputs, False))
            if spec.TopRowFilter is not None:
                top = spec.TopRowFilter
                count = self.expression(top.Expression)
                plan = Node("limit", self.span(top), None, {"percent": bool(top.Percent), "with_ties": bool(top.WithTies)},
                            [as_role(plan, "input"), as_role(count, "count")])
        finally:
            self.last_frame = self.scopes.pop()
        return plan, outputs

    def select_block(self, spec, source: Node) -> tuple[Node, list[tuple[str, VType]]]:
        grouping, having = spec.GroupByClause, spec.HavingClause
        items = list(spec.SelectElements)
        aggregating = grouping is not None or having is not None or any(
            self.contains_aggregate(i) for i in items) or (
            spec.OrderByClause is not None and self.contains_aggregate(spec.OrderByClause))
        children = [as_role(source, "input")]
        if grouping is not None:
            if str(grouping.GroupByOption) != "None" or grouping.All:
                raise Opaque(grouping, "GROUP BY options are not lowered yet")
            for specification in grouping.GroupingSpecifications:
                if type_name(specification) != "ExpressionGroupingSpecification":
                    raise Opaque(specification, f"{type_name(specification)} is not lowered yet")
                children.append(as_role(self.ruled(specification, self.expression(specification.Expression)), "key"))
        if having is not None:
            children.append(as_role(self.predicate(having.SearchCondition), "having"))
        outputs: list[tuple[str, VType]] = []
        for item in items:
            for node in self.select_item(item, len(outputs) + 1):
                children.append(node)
                outputs.append((node.attrs["output_name"], node.type or UNKNOWN))
        return Node("aggregate" if aggregating else "project", self.span(spec), None, {}, children), outputs

    def select_item(self, item, position: int) -> list[Node]:
        kind = type_name(item)
        if kind == "SelectStarExpression":
            return self.star(item)
        if kind == "SelectSetVariable":
            return [self.assigned_item(item)]
        if kind != "SelectScalarExpression":
            raise Opaque(item, f"{kind} is not lowered yet")
        expression = item.Expression
        plain = unwrapped(expression)
        if item.ColumnName is not None:
            name = str(item.ColumnName.Value)
        elif type_name(plain) == "ColumnReferenceExpression" and str(plain.ColumnType) == "Regular":
            name = str(list(plain.MultiPartIdentifier.Identifiers)[-1].Value)
        else:
            name = f"(column {position})"
        try:
            node = self.expression(expression)
        except Opaque as opaque:
            node = self.opaque(expression, opaque.reason, unlowered=opaque.unlowered)
        node.span = self.span(item)
        node.role = "output"
        node.attrs = dict(node.attrs, output_name=name)
        return [node]

    def assigned_item(self, item) -> Node:
        """`@v = expression` in a select list: an output named by the variable, converted to its type."""
        if str(item.AssignmentKind) != "Equals":
            raise Opaque(item, "a compound assignment in a SELECT list is not lowered yet",
                             unlowered="compound_assignment")
        name = str(item.Variable.Name)
        found = self.variables.get(name.casefold())
        if found is None:
            raise Opaque(item, f"{name} is not a parameter or a variable declared before this point in its batch")
        try:
            node = self.convert_toward(self.expression(item.Expression), found[1])
        except Opaque as opaque:
            node = self.opaque(item.Expression, opaque.reason, unlowered=opaque.unlowered)
        node.span = self.span(item)
        node.role = "output"
        node.attrs = dict(node.attrs, output_name=found[0])
        return node

    def star(self, item) -> list[Node]:
        if item.Qualifier is not None:
            alias = str(list(item.Qualifier.Identifiers)[-1].Value)
            relation = self.relation_of(alias)
            if relation is None:
                raise Opaque(item, f"{alias} is not a table or alias in scope")
            relations = [relation]
        else:
            relations = list(self.scopes[-1].values())
        out = []
        for relation in relations:
            if relation.columns is None:
                raise self.unknown_columns(item, relation)
            for name, t in relation.columns.items():
                if t.name == "unknown":
                    raise Opaque(item, untyped(f"{relation.alias}.{name}"))
                out.append(Node("column", self.span(item), t, {"relation": relation.alias, "table": relation.table,
                                                               "column": name, "output_name": name}, role="output"))
        return out

    # ------------------------------------------------------------------ ORDER BY, OFFSET

    def finish(self, qe, plan: Node, outputs, key_for) -> Node:
        """ORDER BY and OFFSET ... FETCH of a query expression, after its rows are formed."""
        clause = qe.OrderByClause
        if clause is not None:
            keys = []
            for element in clause.OrderByElements:
                key = self.ruled(element.Expression, key_for(element))
                key.attrs = dict(key.attrs, direction="descending" if str(element.SortOrder) == "Descending"
                                 else "ascending")
                keys.append(as_role(key, "order"))
            plan = Node("sort", self.span(clause), None, {}, [as_role(plan, "input")] + keys)
        offset = getattr(qe, "OffsetClause", None)
        if offset is not None:
            children = [as_role(plan, "input"), as_role(self.expression(offset.OffsetExpression), "skip")]
            if offset.FetchExpression is not None:
                children.append(as_role(self.expression(offset.FetchExpression), "count"))
            plan = Node("skip_and_limit", self.span(offset), None, {}, children)
        return plan

    def output_key(self, expression, aliases: dict, outputs: list, outputs_only: bool) -> Node:
        """A sort key: an output column by its position or its name, else (in a query specification)
        an expression over the query's own rows."""
        kind = type_name(expression)
        if kind == "IntegerLiteral":
            position = int(str(expression.Value))
            if not 1 <= position <= len(outputs):
                raise Opaque(expression, f"ORDER BY position {position} is not a column of the select list")
            name, t = outputs[position - 1]
            if t.name == "unknown":
                raise Opaque(expression, untyped(name))
            return Node("column", self.span(expression), t, {"relation": OUTPUT, "table": None, "column": name})
        if kind == "ColumnReferenceExpression" and len(expression.MultiPartIdentifier.Identifiers) == 1:
            found = aliases.get(self.fold(str(expression.MultiPartIdentifier.Identifiers[0].Value)))
            if found:
                if found[1].name == "unknown":
                    raise Opaque(expression, untyped(found[0]))
                return Node("column", self.span(expression), found[1], {"relation": OUTPUT, "table": None,
                                                                         "column": found[0]})
        if outputs_only:
            raise Opaque(expression, "ORDER BY of a set operation must name a column of the result")
        return self.expression(expression)

    # ------------------------------------------------------------------ row sources

    def table_reference(self, ref) -> Node:
        kind = type_name(ref)
        method = getattr(self, "t_" + kind, None)
        if method is None:
            raise Opaque(ref, f"{kind} is not lowered yet", unlowered=UNLOWERED.get(kind))
        return method(ref)

    def register(self, ref, relation: Relation) -> None:
        key = self.fold(relation.alias)
        if key in self.scopes[-1]:
            raise Opaque(ref, f"alias {relation.alias} is used twice")
        if getattr(ref, "Alias", None) is not None:
            relation.written = str(ref.Alias.Value)
        elif getattr(ref, "SchemaObject", None) is not None:
            relation.written = ".".join(str(i.Value) for i in ref.SchemaObject.Identifiers)
        elif getattr(ref, "Variable", None) is not None:
            relation.written = str(ref.Variable.Name)
        relation.ref = ref
        self.scopes[-1][key] = relation

    def hints_of(self, hints) -> list[str]:
        return [self.text_of(h) for h in hints] if hints is not None and hints.Count else []

    def external(self, ref, name: str, reason: str, alias: str | None = None) -> Node:
        alias = alias or name.split(".")[-1]
        self.register(ref, Relation(alias, None, None, external=name))
        return Node("external_reference", self.span(ref), None, {"name": name, "reason": reason, "alias": alias})

    def t_NamedTableReference(self, ref) -> Node:
        obj = ref.SchemaObject
        parts: tuple[str, ...] = tuple(str(i.Value) for i in obj.Identifiers)
        alias = str(ref.Alias.Value) if ref.Alias is not None else (parts[-1] if parts else "")
        if obj.ServerIdentifier is not None:
            return self.external(ref, ".".join(parts), "a linked server", alias)
        if parts[-1].startswith("#"):
            return self.temp_table_reference(ref, parts, alias)
        if ref.TemporalClause is not None or ref.TableSampleClause is not None:
            raise Opaque(ref, "FOR SYSTEM_TIME and TABLESAMPLE are not lowered yet",
                         unlowered="read_as_of" if ref.TableSampleClause is None else None)
        if len(parts) == 1:
            for frame in reversed(self.ctes):
                relation = frame.get(self.fold(parts[0]))
                if relation is not None:
                    self.register(ref, Relation(alias, relation.columns, None, recased=parts[0] != relation.alias))
                    attrs: dict = {"named_query": relation.alias, "alias": alias}
                    hints = self.hints_of(ref.TableHints)
                    return Node("read_table", self.span(ref), None, dict(attrs, **({"hints": hints} if hints else {})))
        if len(parts) == 1 and self.trigger_table and parts[0].casefold() in ("inserted", "deleted"):
            return self.changed_rows(ref, parts[0].casefold(), alias)
        context = dict(self.name_context, kinds={"table", "view"})
        try:
            table = self.reader.resolve(parts, context)
        except names.AmbiguousName as ambiguous:
            raise Opaque(ref, str(ambiguous)) from None
        if table is None:
            if parts[0].casefold() in ("sys", "information_schema"):
                return self.external(ref, ".".join(parts), "a system object", alias)
            if len(parts) >= 3 and not self.reader.snapshot.has(parts[0]):
                return self.external(ref, ".".join(parts), f"database {parts[0]}, which is not in the catalog", alias)
            raise Opaque(ref, f"{'.'.join(parts)} does not resolve to a table or view in the catalog")
        source_kind = self.reader.kind_of(table)
        shape = self.reader.value(table, "columns" if source_kind == "table" else "result_shape")
        self.register(ref, Relation(alias, {c["name"]: T.from_column(c) for c in shape}, table))
        attrs = {"table": table, "alias": alias, "source": source_kind}
        hints = self.hints_of(ref.TableHints)
        if hints:
            attrs["hints"] = hints
        return Node("read_table", self.span(ref), None, attrs)

    def refuse_unmade_global(self, ref, name: str) -> None:
        """Nothing reads or writes a global temp table that only a statement kept as written creates."""
        if name.casefold() in self.unmade_global_tables and name.casefold() not in self.temp_tables:
            raise Opaque(ref, GLOBAL_KEPT.format(name))

    def global_absent(self, written: str, name: str) -> str:
        """Why a global temp table that is not in scope is manual work."""
        template = GLOBAL_OUT_OF_SCOPE if name.casefold() in self.created_global_tables else GLOBAL_NOT_CREATED
        return template.format(written)

    def temp_table_reference(self, ref, parts: tuple[str, ...], alias: str) -> Node:
        base = parts[-1]
        found = self.temp_tables.get(base.casefold()) if len(parts) == 1 else None
        if found is None:
            self.refuse_unmade_global(ref, base)
        if is_global_temp_table(base):
            if found is None:       # made by another session: nothing here creates it, so this read is manual work
                node = self.external(ref, ".".join(parts), self.global_absent(".".join(parts), base), alias)
                node.attrs = dict(node.attrs, global_temp_table=base, manual=True)
                return node
            name, columns = found
            self.register(ref, Relation(alias, dict(columns), None))
            global_attrs: dict = {"global_temp_table": name, "alias": alias, "columns": list(columns),
                                  "source": "global_temp_table"}
            global_hints = self.hints_of(ref.TableHints)
            if global_hints:
                global_attrs["hints"] = global_hints
            return Node("read_table", self.span(ref), None, global_attrs)
        if found is None:
            raise Opaque(ref, f"the temp table {'.'.join(parts)} is not in scope here: no statement before this one "
                              "in its batch creates it (a table made by a calling procedure is not visible to "
                              "lowering)")
        name, columns = found
        self.register(ref, Relation(alias, dict(columns), None))
        attrs: dict = {"temp_table": name, "alias": alias, "columns": list(columns), "source": "temp_table"}
        hints = self.hints_of(ref.TableHints)
        if hints:
            attrs["hints"] = hints
        return Node("read_table", self.span(ref), None, attrs)

    def t_VariableTableReference(self, ref) -> Node:
        name = str(ref.Variable.Name)
        found = self.row_sets.get(name.casefold())
        if found is None:
            raise Opaque(ref, f"{name} is not a table variable declared before this point in its batch: it may "
                                  "have been declared by a definition kept as written, or in another batch")
        declared, columns = found
        alias = str(ref.Alias.Value) if ref.Alias is not None else declared
        self.register(ref, Relation(alias, dict(columns), None))
        return Node("read_table", self.span(ref), None, {"row_set": declared, "alias": alias,
                                                         "columns": list(columns), "source": "row_set"})

    def changed_rows(self, ref, which: str, alias: str) -> Node:
        """`inserted` and `deleted` in a trigger: the rows after, or before, the statement that fired it."""
        table = str(self.trigger_table)
        self.register(ref, Relation(alias, self.table_columns(table), table))
        return Node("read_changed_rows", self.span(ref), None, {"rows": which, "table": table, "alias": alias})

    def table_columns(self, identity: str) -> dict[str, VType]:
        kind = self.reader.kind_of(identity)
        shape = self.reader.value(identity, "columns" if kind == "table" else "result_shape")
        return {c["name"]: T.from_column(c) for c in shape}

    def t_JoinParenthesisTableReference(self, ref) -> Node:
        return self.table_reference(ref.Join)

    def t_QualifiedJoin(self, ref) -> Node:
        join_kind = JOINS.get(str(ref.QualifiedJoinType))
        if join_kind is None:
            raise Opaque(ref, f"{ref.QualifiedJoinType} join is not lowered yet")
        left = self.table_reference(ref.FirstTableReference)
        right = self.table_reference(ref.SecondTableReference)
        condition = self.predicate(ref.SearchCondition)
        attrs: dict = {"kind": join_kind}
        if str(ref.JoinHint) != "None":
            attrs["hints"] = [str(ref.JoinHint).upper()]
        return Node("join", self.span(ref), None, attrs,
                    [as_role(left, "left"), as_role(right, "right"), as_role(condition, "condition")])

    def t_UnqualifiedJoin(self, ref) -> Node:
        kind = str(ref.UnqualifiedJoinType)
        left = self.table_reference(ref.FirstTableReference)
        right = self.table_reference(ref.SecondTableReference)
        if kind == "CrossJoin":
            return Node("join", self.span(ref), None, {"kind": "cross"}, [as_role(left, "left"), as_role(right, "right")])
        if kind in ("CrossApply", "OuterApply"):
            return Node("lateral_join", self.span(ref), None, {"kind": "inner" if kind == "CrossApply" else "outer"},
                        [as_role(left, "left"), as_role(right, "right")])
        raise Opaque(ref, f"{kind} is not lowered yet")

    def t_QueryDerivedTable(self, ref) -> Node:
        if ref.Alias is None:
            raise Opaque(ref, "a derived table needs an alias")
        self.scopes.append({})
        try:
            plan, outputs = self.query_expression(ref.QueryExpression)
        finally:
            self.scopes.pop()
        outputs = self.renamed(ref, plan, outputs, ref.Columns)
        alias = str(ref.Alias.Value)
        self.register(ref, Relation(alias, dict(outputs), None))
        return Node("named_query", self.span(ref), None, {"name": alias}, [as_role(plan, "query")])

    def t_InlineDerivedTable(self, ref) -> Node:
        if ref.Alias is None or ref.Columns is None or not ref.Columns.Count:
            raise Opaque(ref, "a VALUES row source needs an alias and column names")
        rows = [[self.expression(v) for v in row.ColumnValues] for row in ref.RowValues]
        width = ref.Columns.Count
        if any(len(r) != width for r in rows):
            raise Opaque(ref, "the rows of VALUES have different numbers of values")
        converted = [self.meet(ref, *[row[j] for row in rows]) for j in range(width)]
        columns = [str(c.Value) for c in ref.Columns]
        types = [next((n.value_type for n in col if n.kind != "null"), T.INT) for col in converted]
        alias = str(ref.Alias.Value)
        self.register(ref, Relation(alias, dict(zip(columns, types)), None))
        cells = [as_role(converted[j][i], "value") for i in range(len(rows)) for j in range(width)]
        return Node("read_values", self.span(ref), None, {"columns": columns, "rows": len(rows), "alias": alias}, cells)

    def t_SchemaObjectFunctionTableReference(self, ref) -> Node:
        obj = ref.SchemaObject
        parts: tuple[str, ...] = tuple(str(i.Value) for i in obj.Identifiers)
        if len(parts) >= 2 and parts[-1].lower() == "nodes":
            return self.shred_xml(ref, list(parts[:-1]))
        context = dict(self.name_context, kinds={"inline_function", "table_function"})
        try:
            function = self.reader.resolve(parts, context)
        except names.AmbiguousName as ambiguous:
            raise Opaque(ref, str(ambiguous)) from None
        if function is None:
            raise Opaque(ref, f"{'.'.join(parts)} does not resolve to a table-valued function in the catalog")
        arguments = self.function_arguments(ref, function, list(ref.Parameters))
        shape = self.reader.value(function, "result_shape")
        outputs = [(c["name"], T.from_column(c)) for c in shape]
        outputs = self.renamed(ref, None, outputs, ref.Columns)
        alias = str(ref.Alias.Value) if ref.Alias is not None else str(obj.BaseIdentifier.Value)
        self.register(ref, Relation(alias, dict(outputs), None))
        return Node("call_table_function", self.span(ref), None,
                    {"function": function, "alias": alias, "columns": [name for name, _ in outputs]},
                    [as_role(a, "argument") for a in arguments])

    def shred_xml(self, ref, column: list[str]) -> Node:
        source = self.column(ref, column)
        if source.value_type.name != "xml":
            raise Opaque(ref, "nodes() on a column that is not xml is not lowered yet")
        params = list(ref.Parameters)
        path = self.expression(params[0]) if len(params) == 1 else None
        if path is None or path.kind != "literal" or "value" not in path.attrs or ref.Alias is None or ref.Columns is None or ref.Columns.Count != 1:
            raise Opaque(ref, "nodes() needs a string literal path, an alias and one column name")
        alias, name = str(ref.Alias.Value), str(ref.Columns[0].Value)
        self.register(ref, Relation(alias, {name: VType.of("xml")}, None))
        return Node("shred_xml", self.span(ref), None, {"path": path.attrs["value"], "alias": alias, "column": name,
                                                        "namespaces": list(self.xml_namespaces)},
                    [as_role(source, "argument")])

    def t_PivotedTableReference(self, ref) -> Node:
        if ref.Alias is None:
            raise Opaque(ref, "PIVOT needs an alias")
        self.scopes.append({})
        try:
            source = self.table_reference(ref.TableReference)
            relations = list(self.scopes[-1].values())
            if any(r.columns is None for r in relations):
                raise Opaque(ref, "PIVOT over an external reference is not lowered yet")
            function = self.text_of(ref.AggregateFunctionIdentifier).split(".")[-1].strip("[]").upper()
            operation = PIVOT_AGGREGATES.get(function)
            if operation is None or ref.ValueColumns.Count != 1:
                raise Opaque(ref, f"PIVOT with {function} is not lowered yet")
            value = self.expression(ref.ValueColumns[0])
            pivot = self.expression(ref.PivotColumn)
        finally:
            self.scopes.pop()
        result = {"sum": T.sum_type, "average": T.average_type, "minimum": lambda t: t, "maximum": lambda t: t,
                  "count_values": lambda t: T.INT}[operation](value.value_type)
        if result is None:
            raise Opaque(ref, f"PIVOT with {function} over {value.type} is not lowered yet")
        used = {(value.attrs["relation"], value.attrs["column"]), (pivot.attrs["relation"], pivot.attrs["column"])}
        columns: dict[str, VType] = {}
        for relation in relations:
            for name, t in (relation.columns or {}).items():
                if (relation.alias, name) in used:
                    continue
                if name in columns:
                    raise Opaque(ref, f"PIVOT over an input with two columns named {name} is not lowered yet")
                columns[name] = t
        values = [str(c.Value) for c in ref.InColumns]
        for v in values:
            columns[v] = result
        alias = str(ref.Alias.Value)
        self.register(ref, Relation(alias, columns, None))
        return Node("pivot", self.span(ref), None,
                    {"alias": alias, "aggregate": operation, "values": values, "columns": list(columns)},
                    [as_role(source, "input"), as_role(value, "argument"), as_role(pivot, "key")])

    def t_OpenQueryTableReference(self, ref) -> Node:
        return self.external(ref, str(ref.LinkedServer.Value), "a linked server (OPENQUERY)",
                             str(ref.Alias.Value) if ref.Alias is not None else None)
