"""Lowering of `FOR JSON` to the representation's `to_json` step (issue #244), and the ticket each remaining blocker names.

Expected values come from SQL Server's documented FOR JSON behaviour and the ticket's acceptance criteria, not from the
code under test. Each test is named after the criterion it judges."""
import re

import pytest

import generation_ir
from migrt.core import checker
from migrt.core.catalog import CatalogObject, Fact, Snapshot
from migrt.sources.sqlserver import lowering

from lowering_helpers import P, lower_text, of_kind, synthetic_module
from membership_helpers import MEMBERS
from test_corpus_blockers import PROCEDURE, TABLE, tiny, tool
from test_procedural_lowering import lower_module

OUTPUT_NAME = "JSON_F52E2B61-18A1-11d1-B105-00805F49916B"
ORDERS = "SELECT o.OrderId FROM sales.[Order] AS o"
LINES = "SELECT l.OrderId FROM sales.OrderLine AS l"
SEARCHES = [f"WideWorldImporters.Website.{n}" for n in
            ("SearchForPeople", "SearchForStockItems", "SearchForStockItemsByTags", "SearchForSuppliers")]


@pytest.fixture(scope="module")
def measured_corpus():
    return tool.measure(tool.extract_corpus())


def checked(artefact, reader):
    assert checker.check(artefact, lowering.columns_of(reader)) == []
    return artefact


def view(snapshot, select: str):
    return checked(*lower_text(snapshot, f"CREATE VIEW sales.vTest AS\n{select}"))


def procedure(snapshot, body: str):
    sql = f"CREATE PROCEDURE sales.uspTest AS BEGIN\n{body}\nEND"
    return checked(*lower_text(snapshot, sql, kind="procedure", name="uspTest"))


def chain(node) -> list[str]:
    out = [node.kind]
    while node.children_with("input"):
        node = node.child("input")
        out.append(node.kind)
    return out


def the_json(artefact):
    [node] = of_kind(artefact, "to_json")
    return node


def columns(node) -> list[tuple]:
    return [(c["name"], c["table"]) for c in node.attrs["columns"]]


def assert_json_string(type_) -> None:
    assert type_ is not None and type_.name == "string"
    assert (type_.param("length"), type_.param("unit")) == ("unlimited", "utf16_units")


# ---------------------------------------------------------------- criterion 1

OPTIONS = [                                                     # clause, mode, root, include_nulls, array_wrapper
    ("FOR JSON PATH", "path", None, False, True),
    ("FOR JSON AUTO", "auto", None, False, True),
    ("FOR JSON PATH, ROOT('Orders')", "path", "Orders", False, True),
    ("FOR JSON PATH, ROOT", "path", "root", False, True),
    ("FOR JSON AUTO, ROOT('')", "auto", "", False, True),
    ("FOR JSON PATH, INCLUDE_NULL_VALUES", "path", None, True, True),
    ("FOR JSON AUTO, WITHOUT_ARRAY_WRAPPER", "auto", None, False, False),
    ("FOR JSON AUTO, INCLUDE_NULL_VALUES, ROOT(N'a.b')", "auto", "a.b", True, True),
    ("FOR JSON PATH, WITHOUT_ARRAY_WRAPPER, INCLUDE_NULL_VALUES", "path", None, True, False),
]

STEPS = [                                                       # query, its steps from the outermost
    (f"{ORDERS} WHERE o.Status = 1 FOR JSON PATH", ["to_json", "project", "filter", "read_table"]),
    ("SELECT TOP (3) o.OrderId FROM sales.[Order] AS o ORDER BY o.OrderId FOR JSON PATH",
     ["to_json", "limit", "sort", "project", "read_table"]),
    (f"{ORDERS} ORDER BY o.OrderId OFFSET 2 ROWS FETCH NEXT 4 ROWS ONLY FOR JSON AUTO",
     ["to_json", "skip_and_limit", "sort", "project", "read_table"]),
    ("SELECT DISTINCT o.Status FROM sales.[Order] AS o FOR JSON PATH",
     ["to_json", "distinct", "project", "read_table"]),
    ("SELECT o.Status, COUNT(*) AS n FROM sales.[Order] AS o GROUP BY o.Status FOR JSON AUTO",
     ["to_json", "aggregate", "read_table"]),
]

STRINGS = "SELECT c.Name FROM ref.Customer AS c"
MORE_STRINGS = "SELECT p.Name FROM ref.Product AS p"

SET_OPERATIONS = [                                              # a statement's own query, steps, (name, table) of each column
    (f"{ORDERS} UNION ALL {LINES} FOR JSON PATH", ["to_json", "union"], [("OrderId", None)]),
    (f"{ORDERS} UNION ALL {LINES} FOR JSON AUTO", ["to_json", "union"], [("OrderId", None)]),
    (f"{ORDERS} UNION {LINES} ORDER BY OrderId FOR JSON AUTO", ["to_json", "sort", "union"], [("OrderId", None)]),
    (f"{ORDERS} INTERSECT {LINES} FOR JSON PATH, INCLUDE_NULL_VALUES", ["to_json", "intersect"], [("OrderId", None)]),
    (f"{ORDERS} EXCEPT {LINES} FOR JSON PATH, WITHOUT_ARRAY_WRAPPER", ["to_json", "except"], [("OrderId", None)]),
    (f"{STRINGS} UNION ALL {MORE_STRINGS} FOR JSON AUTO", ["to_json", "union"], [("Name", None)]),
]

REJECTED_PLACES = [                                             # kind of module, its text around the query
    ("view", "CREATE VIEW sales.vTest AS\n{}"),
    ("view", "CREATE VIEW sales.vTest AS\nSELECT d.j FROM ({}) AS d(j)"),
    ("inline_function", "CREATE FUNCTION sales.fnTest() RETURNS TABLE AS RETURN ({})"),
    ("procedure", "CREATE PROCEDURE sales.uspTest AS BEGIN\nDECLARE @j nvarchar(max) = ({});\nEND"),
    ("procedure", "CREATE PROCEDURE sales.uspTest AS BEGIN\nSELECT ({}) AS x;\nEND"),
]

COLUMNS = [                                                     # query, (name, table) of each column
    ("SELECT o.orderID, o.Status AS [State.Code], (o.CustomerId) AS c, +l.Quantity AS q, o.OrderId + 1 AS nxt, 7 AS k "
     "FROM sales.[Order] AS o JOIN sales.OrderLine AS l ON l.OrderId = o.OrderId FOR JSON AUTO",
     [("orderID", "o"), ("State.Code", "o"), ("c", "o"), ("q", "l"), ("nxt", None), ("k", None)]),
    ("SELECT c.Name COLLATE Latin1_General_BIN2 AS plain, c.Region FROM ref.Customer AS c FOR JSON AUTO",
     [("plain", None), ("Region", "c")]),
    ("SELECT OrderId FROM SALES.[ORDER] FOR JSON AUTO", [("OrderId", "SALES.ORDER")]),
    ("SELECT OrderId FROM [RetailSample].[sales].[Order] FOR JSON AUTO", [("OrderId", "RetailSample.sales.Order")]),
    ("SELECT * FROM sales.OrderLine AS ln FOR JSON AUTO",
     [(n, "ln") for n in ("OrderLineId", "OrderId", "ProductId", "Quantity", "UnitPrice", "DiscountPct")]),
    (f"SELECT d.OrderId FROM ({ORDERS}) AS d FOR JSON AUTO", [("OrderId", "d")]),
    (f"WITH Recent AS ({ORDERS}) SELECT OrderId FROM Recent FOR JSON AUTO", [("OrderId", "Recent")]),
    ("SELECT Sku FROM sales.fnOrderLines(1) FOR JSON AUTO", [("Sku", "sales.fnOrderLines")]),
    ("SELECT o.OrderId, f.Sku, a.n FROM sales.[Order] AS o CROSS APPLY sales.fnOrderLines(o.OrderId) AS f "
     "OUTER APPLY (SELECT l.Quantity AS n FROM sales.OrderLine AS l WHERE l.OrderId = o.OrderId) AS a FOR JSON AUTO",
     [("OrderId", "o"), ("Sku", "f"), ("n", "a")]),
    ("SELECT o.orderID, o.Status AS [a.b] FROM sales.[Order] AS o FOR JSON PATH", [("orderID", None), ("a.b", None)]),
]


def test_1_each_option_lowers_to_the_to_json_step(corpus_snapshot):
    for clause, mode, root, include_nulls, wrapper in OPTIONS:
        node = the_json(view(corpus_snapshot, f"{ORDERS} {clause}"))
        assert node.role == "query" and len(node.children_with("input")) == 1, clause
        assert {k: node.attrs[k] for k in ("mode", "root", "include_nulls", "array_wrapper", "output_name")} == {
            "mode": mode, "root": root, "include_nulls": include_nulls, "array_wrapper": wrapper,
            "output_name": OUTPUT_NAME}, clause
        assert node.attrs["include_nulls"] is include_nulls and node.attrs["array_wrapper"] is wrapper, clause


def test_1_to_json_is_the_outermost_step(corpus_snapshot):
    for select, steps in STEPS:
        artefact = view(corpus_snapshot, select)
        assert chain(artefact.body.child("query")) == steps, select
        assert of_kind(artefact, "opaque_fragment") == [], select

    [emit] = of_kind(procedure(corpus_snapshot, f"({ORDERS}) FOR JSON PATH, ROOT;"), "emit_result_set")
    assert chain(emit.child("query")) == ["to_json", "project", "read_table"]


def test_1_columns_carry_their_name_and_table(corpus_snapshot):
    for select, expected in COLUMNS:
        assert columns(the_json(view(corpus_snapshot, select))) == expected, select


def test_1_a_statements_own_set_operation_lowers_to_to_json(corpus_snapshot):
    for select, steps, expected in SET_OPERATIONS:
        artefact = procedure(corpus_snapshot, f"{select};")
        [emit] = of_kind(artefact, "emit_result_set")
        assert chain(emit.child("query")) == steps, select
        assert columns(emit.child("query")) == expected and of_kind(artefact, "opaque_fragment") == [], select

    own = f"{STRINGS} UNION {MORE_STRINGS} FOR JSON PATH;"
    for artefact in (
            checked(*lower_text(corpus_snapshot, f"CREATE TRIGGER sales.trTest ON sales.[Order] AFTER INSERT AS\n{own}",
                                kind="trigger", name="trTest")),
            checked(*lower_text(corpus_snapshot, own, kind="query_batch", name="union_json"))):
        assert chain(the_json(artefact)) == ["to_json", "union"]

    node = the_json(procedure(corpus_snapshot,
                              f"WITH c AS ({ORDERS}) SELECT c.OrderId FROM c UNION {LINES} FOR JSON PATH;"))
    assert [d.attrs["name"] for d in node.children_with("definition")] == ["c"]
    assert node.child("input").children_with("definition") == []


def test_1_procedures_triggers_and_subqueries_lower(corpus_snapshot):
    # in procedures: the statement's own query, and subqueries that are not output columns
    emitted = procedure(corpus_snapshot, "DECLARE @n int = 2;\n"
                        "SELECT o.OrderId, @n AS n FROM sales.[Order] AS o FOR JSON AUTO, ROOT('r');")
    node = the_json(emitted)
    assert columns(node) == [("OrderId", "o"), ("n", None)] and node.attrs["root"] == "r"
    [emit] = of_kind(emitted, "emit_result_set")
    assert emit.child("query") is node

    for body in (f"DECLARE @j nvarchar(max);\nSET @j = ({ORDERS} FOR JSON PATH);",
                 f"DECLARE @j nvarchar(max) = ({ORDERS} FOR JSON AUTO, ROOT);"):
        [scalar] = of_kind(procedure(corpus_snapshot, body), "scalar_query")
        assert scalar.child("query").kind == "to_json", body
        assert_json_string(scalar.type)

    temp = procedure(corpus_snapshot, "CREATE TABLE #t (Id int);\nSELECT Id FROM #t FOR JSON AUTO;")
    assert columns(the_json(temp)) == [("Id", "#t")]
    table_variable = procedure(corpus_snapshot, "DECLARE @t TABLE (Id int);\nSELECT Id FROM @t FOR JSON AUTO;")
    assert columns(the_json(table_variable)) == [("Id", "@t")]
    trigger = checked(*lower_text(corpus_snapshot, "CREATE TRIGGER sales.trTest ON sales.[Order] AFTER INSERT AS\n"
                                  "SELECT OrderId FROM Inserted FOR JSON AUTO;", kind="trigger", name="trTest"))
    assert columns(the_json(trigger)) == [("OrderId", "Inserted")]


def test_1_the_one_output_is_the_json_string(corpus_snapshot):
    # the query's one output is the JSON string: a column list names it, and leaves the JSON's own names alone
    for select in (f"SELECT * FROM ({ORDERS} FOR JSON PATH) AS d(j)",
                   f"WITH d(j) AS ({ORDERS} ORDER BY o.OrderId OFFSET 0 ROWS FOR JSON PATH) SELECT * FROM d"):
        artefact = view(corpus_snapshot, select)
        node = the_json(artefact)
        assert columns(node) == [("OrderId", None)], select
        assert [o.attrs["output_name"] for o in node.child("input").walk() if o.role == "output"] == ["OrderId"], select
        [output] = artefact.body.child("query").children_with("output")
        assert output.attrs["output_name"] == "j", select
        assert_json_string(output.type)


def test_1_for_xml_stays_opaque_and_for_update_is_unaffected(corpus_snapshot):
    for sql in (f"{ORDERS} UNION {LINES} FOR XML PATH('x');", f"({ORDERS}) FOR XML AUTO;"):
        [fragment] = of_kind(procedure(corpus_snapshot, sql), "opaque_fragment")
        assert "FOR XML" in fragment.attrs["reason"] and "FOR XML" in fragment.attrs["text"], sql
        assert "unlowered" not in fragment.attrs, sql

    cursor = procedure(corpus_snapshot, "DECLARE c CURSOR LOCAL FOR SELECT o.OrderId FROM sales.[Order] AS o FOR UPDATE;\n"
                                        "OPEN c;")
    assert of_kind(cursor, "opaque_fragment") == [] and of_kind(cursor, "to_json") == []
    assert len(of_kind(cursor, "declare_cursor")) == 1


@pytest.mark.parametrize("kind, text", REJECTED_PLACES,
                         ids=["view", "derived_table", "inline_function", "variable_subquery", "output_subquery"])
def test_1_a_set_operation_elsewhere_stays_an_opaque_fragment(corpus_snapshot, kind, text):
    # anywhere else, the set operation is kept whole: never a plan in which only its last branch is formatted
    for operator, left, right in (("UNION ALL", ORDERS, LINES), ("UNION", STRINGS, MORE_STRINGS),
                                  ("INTERSECT", STRINGS, MORE_STRINGS), ("EXCEPT", ORDERS, LINES)):
        for clause, unlowered, named in (("FOR JSON PATH", "to_json", r"set operat|union|intersect|except"),
                                         ("FOR XML PATH('x')", None, r"FOR XML")):
            sql = text.format(f"{left} {operator} {right} {clause}")
            artefact = checked(*lower_text(corpus_snapshot, sql, kind=kind,
                                           name={"view": "vTest", "inline_function": "fnTest",
                                                 "procedure": "uspTest"}[kind]))
            assert of_kind(artefact, "to_json") == [], sql
            [fragment] = of_kind(artefact, "opaque_fragment")
            assert fragment.attrs.get("unlowered") == unlowered, sql
            assert re.search(named, fragment.attrs["reason"], re.IGNORECASE), (sql, fragment.attrs["reason"])
            assert operator in fragment.attrs["text"] and clause in fragment.attrs["text"], sql


# ---------------------------------------------------------------- criterion 2

INNER = "SELECT l.Quantity FROM sales.OrderLine AS l WHERE l.OrderId = o.OrderId"


def test_2_a_for_json_subquery_output_column_is_a_scalar_query_over_to_json(corpus_snapshot):
    deepest = "SELECT p.Sku FROM ref.Product AS p WHERE p.ProductId = l.ProductId FOR JSON PATH"
    cases = [                                                   # query, scalar queries over to_json, all to_json
        (f"SELECT o.OrderId, ({INNER} FOR JSON PATH) AS Lines FROM sales.[Order] AS o", 1, 1),
        (f"SELECT o.OrderId, ({INNER} FOR JSON AUTO) AS Lines FROM sales.[Order] AS o FOR JSON PATH", 1, 2),
        (f"SELECT o.OrderId, ({INNER} FOR JSON PATH) AS a, ({INNER} FOR JSON AUTO, ROOT) AS b "
         "FROM sales.[Order] AS o FOR JSON AUTO", 2, 3),
        (f"SELECT o.OrderId, (SELECT l.Quantity, ({deepest}) AS Product FROM sales.OrderLine AS l "
         "WHERE l.OrderId = o.OrderId FOR JSON PATH) AS Lines FROM sales.[Order] AS o FOR JSON PATH", 2, 3),
    ]
    for select, scalar_count, json_count in cases:
        artefact = view(corpus_snapshot, select)
        scalars = of_kind(artefact, "scalar_query")
        assert len(scalars) == scalar_count and len(of_kind(artefact, "to_json")) == json_count, select
        assert of_kind(artefact, "opaque_fragment") == [], select
        for scalar in scalars:
            assert scalar.child("query").kind == "to_json", select
            assert_json_string(scalar.type)

    outer = view(corpus_snapshot, cases[2][0]).body.child("query")
    assert columns(outer) == [("OrderId", "o"), ("a", None), ("b", None)]

    # inside the inner query, the outer query's column belongs to no row source of its own
    correlated = view(corpus_snapshot, "SELECT (SELECT o.CustomerId, l.Quantity FROM sales.OrderLine AS l "
                      "WHERE l.OrderId = o.OrderId FOR JSON AUTO) AS x FROM sales.[Order] AS o")
    assert columns(the_json(correlated)) == [("CustomerId", None), ("Quantity", "l")]

    emitted = procedure(corpus_snapshot, f"SELECT ({ORDERS} FOR JSON PATH) AS J;")
    [scalar] = of_kind(emitted, "scalar_query")
    assert scalar.role == "output" and scalar.attrs["output_name"] == "J" and scalar.child("query").kind == "to_json"


# ---------------------------------------------------------------- criterion 3

JSON_LINES = f"{LINES} FOR JSON PATH"
NESTED = r"another|nest|contain|inside|within"
CAST = r"cast|convert|own type"
CASE = r"case|iif|condition"
CTE = r"common table|cte|letter case"
UNSUPPORTED = [                                                 # query, what its reason names
    (f"SELECT d.j FROM ({JSON_LINES}) AS d(j) FOR JSON PATH", NESTED),
    (f"WITH c(x) AS ({JSON_LINES}) SELECT c.x FROM c FOR JSON AUTO", NESTED),
    (f"SELECT o.OrderId, ISNULL(({JSON_LINES}), '[]') AS x FROM sales.[Order] AS o FOR JSON PATH", NESTED),
    (f"SELECT CASE WHEN o.Status = 1 THEN ({JSON_LINES}) END AS x FROM sales.[Order] AS o FOR JSON PATH", NESTED),
    (f"{ORDERS} WHERE ({JSON_LINES}) IS NOT NULL FOR JSON PATH", NESTED),
    ("SELECT CAST(o.OrderId AS int) AS i FROM sales.[Order] AS o FOR JSON AUTO", CAST),
    ("SELECT CONVERT(tinyint, o.Status) AS s FROM sales.[Order] AS o FOR JSON AUTO", CAST),
    ("SELECT TRY_CAST(c.Name AS nvarchar(100)) AS n FROM ref.Customer AS c FOR JSON AUTO", CAST),
    ("SELECT CASE WHEN 1 = 1 THEN o.OrderId END AS i FROM sales.[Order] AS o FOR JSON AUTO", CASE),
    ("SELECT IIF(2 > 1, o.OrderId, 0) AS i FROM sales.[Order] AS o FOR JSON AUTO", CASE),
    ("SELECT CASE 1 WHEN 2 THEN o.OrderId ELSE 0 END AS i FROM sales.[Order] AS o FOR JSON AUTO", CASE),
    (f"WITH Recent AS ({ORDERS}) SELECT OrderId FROM recent FOR JSON AUTO", CTE),
    (f"WITH recent AS ({ORDERS}) SELECT r.OrderId FROM RECENT AS r FOR JSON AUTO", CTE),
    ("SELECT o.OrderId + 1 FROM sales.[Order] AS o FOR JSON AUTO", r"name|alias"),
    # the unsupported form is a subquery that is an output column of a query with no FOR JSON
    ("SELECT (SELECT CAST(l.Quantity AS int) AS q FROM sales.OrderLine AS l FOR JSON AUTO) AS x", CAST),
]

NEAR_MISSES = [                                                 # like a form above, and still lowered
    "SELECT CAST(o.OrderId AS int) AS i FROM sales.[Order] AS o FOR JSON PATH",
    "SELECT CAST(o.OrderId AS bigint) AS i FROM sales.[Order] AS o FOR JSON AUTO",
    "SELECT CASE WHEN o.Status > 0 THEN o.OrderId END AS i FROM sales.[Order] AS o FOR JSON AUTO",
    "SELECT IIF(o.Status = 1, 1, 0) AS i FROM sales.[Order] AS o FOR JSON AUTO",
    "SELECT o.OrderId + 1 AS i FROM sales.[Order] AS o FOR JSON AUTO",
]


def test_3_unsupported_for_json_forms_say_so(corpus_snapshot):
    parenthesised = f"({ORDERS}) FOR JSON AUTO;"
    lowered = [(view(corpus_snapshot, select), select, named) for select, named in UNSUPPORTED]
    lowered.append((procedure(corpus_snapshot, parenthesised), parenthesised, r"parenthes"))
    for artefact, select, named in lowered:
        fragments = of_kind(artefact, "opaque_fragment")
        assert len(fragments) == 1 and of_kind(artefact, "to_json") == [], select
        [fragment] = fragments
        assert fragment.attrs.get("unlowered") == "to_json", select
        assert re.search(named, fragment.attrs["reason"], re.IGNORECASE), (select, fragment.attrs["reason"])
        assert "FOR JSON" in fragment.attrs["text"].upper(), select


def test_3_near_misses_lower_and_other_fragments_say_what_they_are(corpus_snapshot):
    for select in NEAR_MISSES:
        artefact = view(corpus_snapshot, select)
        assert of_kind(artefact, "opaque_fragment") == [] and len(of_kind(artefact, "to_json")) == 1, select

    variable = procedure(corpus_snapshot, "DECLARE @n int = 1;\nSELECT CASE WHEN @n = 1 THEN o.OrderId END AS i "
                                          "FROM sales.[Order] AS o FOR JSON AUTO;")
    assert of_kind(variable, "opaque_fragment") == [] and len(of_kind(variable, "to_json")) == 1

    recursive = "WITH r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r WHERE n < 5) SELECT n FROM r"
    for artefact in (view(corpus_snapshot, recursive), procedure(corpus_snapshot, f"{recursive};")):
        [fragment] = of_kind(artefact, "opaque_fragment")
        assert fragment.attrs.get("unlowered") == "recursive_named_query"

    for select in (f"{ORDERS} FOR XML AUTO",
                   "SELECT o.Status, COUNT(*) AS n FROM sales.[Order] AS o GROUP BY ROLLUP (o.Status)"):
        [fragment] = of_kind(view(corpus_snapshot, select), "opaque_fragment")
        assert "unlowered" not in fragment.attrs, select

    [fragment] = of_kind(procedure(corpus_snapshot, f"{ORDERS} FOR BROWSE;"), "opaque_fragment")
    assert "FOR BROWSE" in fragment.attrs["reason"] and "FOR XML" not in fragment.attrs["reason"]
    assert "unlowered" not in fragment.attrs


# SQL Server rewrites these to the column while compiling, so under AUTO the output moves to that column's table
FOLDED = [
    "COALESCE(NULL, o.OrderId)",
    "COALESCE(CAST(NULL AS int), NULL, o.OrderId)",
    "NULLIF(o.Status, NULL)",
    "IIF(1 = 1 OR o.Status = 1, o.OrderId, 0)",
    "IIF(o.Status = 1 AND 1 = 0, 0, o.OrderId)",
    "IIF(o.Status = NULL, 0, o.OrderId)",
    "CASE WHEN o.Status = 1 THEN 0 WHEN 1 = 1 THEN o.OrderId END",
    "CASE o.Status WHEN NULL THEN 0 ELSE o.OrderId END",
    "CAST(IIF(1 = 1, o.OrderId, 0) AS int)",
    "CONVERT(int, COALESCE(NULL, o.OrderId))",
]

NOT_FOLDED = [                                                  # computed: they stay at the query's own level
    "COALESCE(o.Status, 0)",
    "COALESCE(o.Status, NULL)",
    "NULLIF(o.Status, 0)",
    "IIF(o.Status = 1 OR o.OrderId = 2, o.OrderId, 0)",
    "IIF(o.Status IS NULL, 0, o.Status)",
    "CASE o.Status WHEN 1 THEN o.OrderId END",
]


def test_3_auto_over_an_expression_that_may_become_a_column_is_not_lowered(corpus_snapshot):
    for expression in FOLDED:
        artefact = view(corpus_snapshot, f"SELECT {expression} AS x FROM sales.[Order] AS o FOR JSON AUTO")
        assert of_kind(artefact, "to_json") == [], expression
        [fragment] = of_kind(artefact, "opaque_fragment")
        assert fragment.attrs.get("unlowered") == "to_json", expression
        assert "column" in fragment.attrs["reason"], (expression, fragment.attrs["reason"])
    for expression in NOT_FOLDED:
        artefact = view(corpus_snapshot, f"SELECT {expression} AS x FROM sales.[Order] AS o FOR JSON AUTO")
        assert of_kind(artefact, "opaque_fragment") == [], expression
        assert columns(the_json(artefact)) == [("x", None)], expression


JSON_LINES = "(SELECT l.Quantity FROM sales.OrderLine AS l WHERE l.OrderId = o.OrderId FOR JSON PATH)"
RESULT = [{"name": "Lines", "system_type": "nvarchar", "max_length": -1, "precision": 0, "scale": 0,
           "collation": "SQL_Latin1_General_CP1_CI_AS", "nullable": True}]


def with_modules(snapshot, *modules):
    """The snapshot with views and inline functions added: (kind, name, text, what it reads)."""
    for kind, name, text, reads in modules:
        reader, identity = synthetic_module(snapshot, text, kind=kind, name=name)
        module = reader.snapshot.get(identity)
        facts = module.facts + (Fact("skeleton", "result_shape", RESULT, P),
                                Fact("skeleton", "references", [{"resolved": r} for r in reads], P))
        added = CatalogObject(identity, kind, facts)
        snapshot = Snapshot.of("test", [o for o in reader.snapshot.objects if o.identity != identity] + [added])
    return snapshot


def test_3_for_json_over_a_row_source_holding_json_is_not_lowered(corpus_snapshot):
    snapshot = with_modules(
        corpus_snapshot,
        ("view", "vJson", f"CREATE VIEW sales.vJson AS SELECT {JSON_LINES} AS Lines FROM sales.[Order] AS o", []),
        ("view", "vOver", "CREATE VIEW sales.vOver AS SELECT Lines FROM sales.vJson",
         ["RetailSample.sales.vJson"]),
        ("inline_function", "fnJson", "CREATE FUNCTION sales.fnJson() RETURNS TABLE AS RETURN "
         f"SELECT {JSON_LINES} AS Lines FROM sales.[Order] AS o", []),
        ("view", "vPlain", "CREATE VIEW sales.vPlain AS SELECT CAST(o.Status AS nvarchar(max)) AS Lines "
         "FROM sales.[Order] AS o", ["RetailSample.sales.Order"]))
    embedded = [
        "SELECT v.Lines FROM sales.vJson AS v FOR JSON PATH",
        "SELECT v.Lines FROM sales.vOver AS v FOR JSON AUTO",
        "SELECT f.Lines FROM sales.fnJson() AS f FOR JSON PATH",
        "SELECT d.Lines FROM (SELECT Lines FROM sales.vJson) AS d FOR JSON PATH",
        "WITH c AS (SELECT Lines FROM sales.vJson) SELECT Lines FROM c FOR JSON PATH",
        "SELECT (SELECT v.Lines FOR JSON PATH) AS x FROM sales.vJson AS v",
        f"SELECT (SELECT d.Lines FOR JSON PATH) AS x FROM (SELECT {JSON_LINES} AS Lines FROM sales.[Order] AS o) AS d",
    ]
    for select in embedded:
        artefact = view(snapshot, select)
        assert not any("Lines" == c["name"] for n in of_kind(artefact, "to_json") for c in n.attrs["columns"]), select
        fragments = [f for f in of_kind(artefact, "opaque_fragment") if f.attrs.get("unlowered") == "to_json"]
        assert len(fragments) == 1, select
    for select in ("SELECT v.Lines FROM sales.vPlain AS v FOR JSON PATH",
                   "SELECT (SELECT v.Lines FOR JSON PATH) AS x FROM sales.vPlain AS v",
                   "SELECT v.Lines FROM sales.vJson AS v"):
        artefact = view(snapshot, select)
        assert of_kind(artefact, "opaque_fragment") == [], select


# ---------------------------------------------------------------- criterion 4

def test_4_generation_names_the_ticket_each_blocker_waits_for(corpus_snapshot):
    recursive = "WITH r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r WHERE n < 5) SELECT n FROM r;"
    cast = "SELECT CAST(o.OrderId AS int) AS i FROM sales.[Order] AS o FOR JSON AUTO"
    cases = [                                                   # artefact, ticket, has `unlowered`
        (procedure(corpus_snapshot, f"{ORDERS} FOR JSON PATH;"), "#48", False),
        (view(corpus_snapshot, f"{ORDERS} FOR JSON AUTO, ROOT"), "#48", False),
        (procedure(corpus_snapshot, f"{cast};"), "#273", True),
        (view(corpus_snapshot, f"SELECT ({cast}) AS x FROM sales.[Order] AS p"), "#273", True),
        (procedure(corpus_snapshot, recursive), "#245", True),
        (procedure(corpus_snapshot, f"{ORDERS} FOR XML AUTO;"), "#63", False),
    ]
    for artefact, ticket, unlowered in cases:
        items = generation_ir.generate(artefact).file.manual_items
        label = (artefact.artefact_type, ticket)
        assert [tuple(item.waits_for) for item in items] == [(ticket,)], label
        [item] = items
        assert not re.search(r"#\d", item.reason), (label, item.reason)
        if unlowered:
            assert "lowering assist" not in item.reason.lower(), (label, item.reason)
        if ticket == "#48":
            assert "JSON" in item.reason and "helper" in item.reason, (label, item.reason)


# ---------------------------------------------------------------- criterion 5

def test_5_the_blocker_table_tells_the_unlowered_fragments_apart(tmp_path):
    recursive = "WITH r AS (SELECT 1 AS id, 0 AS b UNION ALL SELECT id + 1, b FROM r WHERE id < 3) SELECT id, b FROM r"
    snapshot, members = tiny(
        tmp_path, TABLE.format("t"), f"CREATE VIEW dbo.rec AS {recursive}",
        PROCEDURE.format("json", "SELECT id, a FROM dbo.t FOR JSON PATH"),
        PROCEDURE.format("cast_json", "SELECT CAST(a AS int) AS a FROM dbo.t FOR JSON AUTO"),
        PROCEDURE.format("recurses", f"{recursive};"),
        PROCEDURE.format("xml", "SELECT id FROM dbo.t FOR XML PATH"),
        PROCEDURE.format("reader", "SELECT id, b FROM dbo.rec"))

    found = tool.measure(snapshot, members=members)

    assert {name.removeprefix("Db.dbo."): set(kinds) for name, kinds in found.blockers.items()} == {
        "json": {"to_json"}, "cast_json": {"opaque_fragment(to_json)"},
        "recurses": {"opaque_fragment(recursive_named_query)"}, "xml": {"opaque_fragment"}, "reader": set()}
    assert found.behind["Db.dbo.reader"].kinds == {"opaque_fragment(recursive_named_query)"}
    assert found.tickets == {"to_json": ("#48",), "opaque_fragment(to_json)": ("#273",),
                             "opaque_fragment(recursive_named_query)": ("#245",), "opaque_fragment": ("#63",)}


@pytest.mark.slow
def test_5_the_corpus_search_procedures_wait_for_to_json_and_keep_nothing_opaque(corpus_snapshot, measured_corpus):
    modules = {o.identity: o for o in corpus_snapshot.objects}
    for name in SEARCHES:
        with MEMBERS.withheld(name):
            artefact = checked(*lower_module(corpus_snapshot, modules[name]))
            assert of_kind(artefact, "to_json") and not of_kind(artefact, "opaque_fragment"), name

        kinds = measured_corpus.blockers[name]
        assert "to_json" in kinds and not [k for k in kinds if k.startswith("opaque_fragment")], (name, kinds)
    assert measured_corpus.tickets["to_json"] == ("#48",)


# ---------------------------------------------------------------- criterion 6

def test_6_like_and_concat_wait_for_the_string_helpers(corpus_snapshot):
    for body in ("DECLARE @s nvarchar(20) = N'abc', @n int = 0;\nIF @s LIKE N'%b_' SET @n = 1;",
                 "DECLARE @s nvarchar(20) = N'abc', @n int = 0;\nIF @s NOT LIKE N'[a-c]%' SET @n = 1;",
                 "DECLARE @s nvarchar(20) = N'abc', @t nvarchar(100);\nSET @t = CONCAT(@s, N'-', @s);"):
        items = generation_ir.generate(procedure(corpus_snapshot, body)).file.manual_items
        assert [tuple(item.waits_for) for item in items] == [("#47",)], (body, [i.reason for i in items])


@pytest.mark.slow
def test_6_no_blocker_of_the_corpus_search_procedures_is_without_a_ticket(measured_corpus):
    for name in SEARCHES:
        kinds = measured_corpus.blockers[name]
        assert "to_json" in kinds, (name, kinds)        # lowered, so what the query holds is no longer hidden
        assert [k for k in kinds if "none" in measured_corpus.tickets[k]] == [], name
