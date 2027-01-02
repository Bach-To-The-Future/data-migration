"""A value that was not lowered must not stop the run: a column kept as written has no type, so whatever reads it is a
manual item too, not an expression the checker refuses. Each test is named after its acceptance criterion.

The values used here (an aggregate or a ranking function with OVER, QUOTENAME) are ones lowering keeps as written;
`Boxed`, `Ranked` and `HowMany` name them and occur in no other reason."""
import dataclasses
import re

import pytest

from generation_helpers import generate_text
from lowering_helpers import lower_source_text, of_kind, synthetic_module
from procedural_helpers import PROC, checked

from migrt.core import report
from migrt.core.catalog import Snapshot
from migrt.sources.sqlserver import lowering
from migrt.targets.pyspark import untranslatable

ORDERS = "sales.[Order]"
# A derived table's body: a column of each unlowered value beside two of known type.
BOXED = f"SELECT QUOTENAME(p.Note) AS Boxed, p.OrderId, p.Note FROM {ORDERS} AS p"
RANKED = f"SELECT PERCENT_RANK() OVER (ORDER BY p.OrderId) AS Ranked, p.OrderId FROM {ORDERS} AS p"
COUNTED = f"SELECT COUNT_BIG(*) OVER (PARTITION BY p.CustomerId) AS HowMany, p.OrderId FROM {ORDERS} AS p"
# wordings that give a table's creation, or a value's type, a cause that is not so
NOT_CREATED = re.compile(r"\bnot created\b|\bnever creates\b|\bno (earlier )?statement\b[^:;]*\bcreates\b")
FALSE_CAUSE = re.compile(r"kept as written|\ba null\b|\bnull literal\b|\buntyped null\b")
NO_TYPE = re.compile(r"\btype|unknown")


def proc_text(body: str) -> str:
    return PROC.format(params="", body=body)


def view_text(query: str) -> str:
    return f"CREATE VIEW sales.uspTest AS {query}"


def lowered(snapshot, sql: str, kind: str = "procedure"):
    artefact, reader = lower_source_text(snapshot, sql, kind=kind, name="uspTest")
    assert checked(artefact, reader) == []
    return artefact


def manual(artefact):
    return of_kind(artefact, "opaque_fragment")


def reasons(artefact) -> list[str]:
    return [n.attrs["reason"] for n in manual(artefact)]


def generated(snapshot, sql: str, kind: str = "procedure"):
    result = generate_text(snapshot, sql, kind=kind, name="uspTest")
    assert result.layer1.passed, result.layer1.failures
    return result


def assert_manual_naming(snapshot, sql: str, column: str, kind: str = "procedure"):
    artefact = lowered(snapshot, sql, kind)
    assert any(column.lower() in reason.lower() for reason in reasons(artefact)), reasons(artefact)
    assert generated(snapshot, sql, kind).file.manual_items


# ---------------------------------------------------------------- 1: through a derived table or CTE

READS = {
    # by name, qualified name and star
    "name": (f"SELECT Boxed FROM ({BOXED}) AS d", "Boxed"),
    "qualified": (f"SELECT d.Ranked, d.OrderId FROM ({RANKED}) AS d", "Ranked"),
    "star": (f"SELECT * FROM ({COUNTED}) AS d", "HowMany"),
    "alias_star": (f"SELECT d.*, o.Status FROM {ORDERS} AS o JOIN ({RANKED}) AS d ON d.OrderId = o.OrderId",
                   "Ranked"),
    "cte_name": (f"WITH c AS ({COUNTED}) SELECT HowMany FROM c", "HowMany"),
    "cte_qualified": (f"WITH c AS ({BOXED}) SELECT x.Boxed FROM c AS x", "Boxed"),
    "cte_star": (f"WITH c AS ({RANKED}) SELECT * FROM c", "Ranked"),
    "cte_alias_star": (f"WITH c AS ({BOXED}) SELECT c.* FROM c", "Boxed"),
    "cte_column_list": (f"WITH c (Hidden, Id, Memo) AS ({BOXED}) SELECT Hidden FROM c", "Hidden"),
    "derived_column_list": (f"SELECT d.Hidden FROM ({BOXED}) AS d (Hidden, Id, Memo)", "Hidden"),
    "two_levels": (f"SELECT e.Boxed FROM (SELECT d.Boxed FROM ({BOXED}) AS d) AS e", "Boxed"),
    "cte_over_cte": (f"WITH c AS ({COUNTED}), e AS (SELECT * FROM c) SELECT e.HowMany FROM e", "HowMany"),
    # clauses
    "where": (f"SELECT d.OrderId FROM ({BOXED}) AS d WHERE d.Boxed = N'[x]'", "Boxed"),
    "where_is_null": (f"SELECT d.OrderId FROM ({BOXED}) AS d WHERE Boxed IS NOT NULL", "Boxed"),
    "cte_where": (f"WITH c AS ({COUNTED}) SELECT OrderId FROM c WHERE HowMany > 1", "HowMany"),
    "join_on": (f"SELECT o.OrderId FROM {ORDERS} AS o JOIN ({BOXED}) AS d ON o.Note = d.Boxed", "Boxed"),
    "group_by": (f"SELECT COUNT(*) AS n FROM ({BOXED}) AS d GROUP BY d.Boxed", "Boxed"),
    "having": (f"SELECT d.OrderId FROM ({COUNTED}) AS d GROUP BY d.OrderId HAVING MAX(d.HowMany) > 2", "HowMany"),
    "order_by": (f"SELECT d.OrderId FROM ({RANKED}) AS d ORDER BY d.Ranked DESC", "Ranked"),
    # larger expressions
    "arithmetic": (f"SELECT d.HowMany + 1 AS More FROM ({COUNTED}) AS d", "HowMany"),
    "function": (f"SELECT UPPER(d.Boxed) AS Big FROM ({BOXED}) AS d", "Boxed"),
    "isnull": (f"SELECT ISNULL(d.Boxed, N'') AS Filled FROM ({BOXED}) AS d", "Boxed"),
    "case": (f"SELECT CASE WHEN d.Ranked > 0.5 THEN 1 ELSE 0 END AS Upper_ FROM ({RANKED}) AS d", "Ranked"),
    "case_result": (f"SELECT CASE WHEN d.OrderId > 1 THEN d.HowMany ELSE 0 END AS v FROM ({COUNTED}) AS d",
                    "HowMany"),
    "concatenation": (f"SELECT d.Boxed + N'!' AS v FROM ({BOXED}) AS d", "Boxed"),
    "aggregate": (f"SELECT SUM(d.HowMany) AS v FROM ({COUNTED}) AS d", "HowMany"),
}


@pytest.mark.parametrize("read", READS)
def test_1_a_read_of_an_unlowered_column_is_a_manual_item_naming_it_in_a_procedure(corpus_snapshot, read):
    query, column = READS[read]

    assert_manual_naming(corpus_snapshot, proc_text(f"{query};"), column)


@pytest.mark.parametrize("read", ["name", "star", "cte_alias_star", "two_levels", "where", "join_on", "group_by",
                                  "function"])
def test_1_a_read_of_an_unlowered_column_is_a_manual_item_naming_it_in_a_view(corpus_snapshot, read):
    query, column = READS[read]

    assert_manual_naming(corpus_snapshot, view_text(query), column, "view")


# ---------------------------------------------------------------- 2: through a temp table

INTO_T = (f"SELECT QUOTENAME(o.Note) AS Boxed, o.OrderId, o.CustomerId INTO #t FROM {ORDERS} AS o;\n")
LATER = {
    "select": "SELECT Boxed FROM #t;",
    "select_qualified": "SELECT s.Boxed, s.OrderId FROM #t AS s;",
    "select_star": "SELECT * FROM #t;",
    "select_alias_star": f"SELECT s.* FROM {ORDERS} AS o JOIN #t AS s ON s.OrderId = o.OrderId;",
    "select_where": "SELECT OrderId FROM #t WHERE Boxed = N'[x]';",
    "select_order_by": "SELECT OrderId FROM #t ORDER BY Boxed;",
    "select_group_by": "SELECT COUNT(*) AS n FROM #t GROUP BY Boxed;",
    "update_value": "UPDATE #t SET CustomerId = LEN(Boxed);",
    "update_where": "UPDATE #t SET CustomerId = 0 WHERE Boxed IS NULL;",
    "update_from": f"UPDATE o SET Note = s.Boxed FROM {ORDERS} AS o JOIN #t AS s ON s.OrderId = o.OrderId;",
    "insert_select": "INSERT INTO ref.Customer (CustomerCode, Name, Region) SELECT 'a', Boxed, 'north' FROM #t;",
    "insert_temp": "CREATE TABLE #u (v nvarchar(300));\nINSERT INTO #u (v) SELECT Boxed FROM #t;",
    "assign_select": "DECLARE @v nvarchar(300);\nSELECT @v = Boxed FROM #t;",
    "assign_set": "DECLARE @v nvarchar(300);\nSET @v = (SELECT TOP (1) Boxed FROM #t);",
    "assign_expression": "DECLARE @v int;\nSELECT @v = LEN(s.Boxed) FROM #t AS s;",
    "through_another": "SELECT Boxed INTO #u FROM #t;\nSELECT Boxed FROM #u;",
    "through_a_cte": "WITH c AS (SELECT * FROM #t) SELECT c.Boxed FROM c;",
    "in_a_block": "IF 1 = 1\nBEGIN\n  SELECT Boxed FROM #t;\nEND",
}


@pytest.mark.parametrize("later", LATER)
def test_2_a_later_read_of_an_unlowered_temp_table_column_is_a_manual_item_naming_it(corpus_snapshot, later):
    assert_manual_naming(corpus_snapshot, proc_text(INTO_T + LATER[later]), "Boxed")


@pytest.mark.parametrize("into, column", [
    (f"SELECT d.* INTO #t FROM ({COUNTED}) AS d;", "HowMany"),
    (f"WITH c AS ({RANKED}) SELECT Ranked, OrderId INTO #t FROM c;", "Ranked"),
])
def test_2_an_unlowered_column_carried_into_a_temp_table_through_a_derived_table_is_named(corpus_snapshot, into,
                                                                                          column):
    assert_manual_naming(corpus_snapshot, proc_text(f"{into}\nSELECT {column} FROM #t;"), column)


# ---------------------------------------------------------------- 3: subqueries, set operations, ORDER BY an alias

SUBQUERIES = {
    "set_count": f"DECLARE @n bigint;\nSET @n = (SELECT TOP (1) COUNT_BIG(*) FROM {ORDERS});",
    "set_quotename": f"DECLARE @v nvarchar(300);\nSET @v = (SELECT TOP (1) QUOTENAME(o.Note) FROM {ORDERS} AS o);",
    "set_in_arithmetic": f"DECLARE @n bigint;\nSET @n = (SELECT COUNT_BIG(*) FROM {ORDERS}) + 1;",
    "declare_initial": f"DECLARE @n bigint = (SELECT COUNT_BIG(*) FROM {ORDERS});",
    "select_list": f"SELECT (SELECT COUNT_BIG(*) FROM {ORDERS}) AS Total;",
    "correlated": (f"SELECT o.OrderId, (SELECT QUOTENAME(c.Name) FROM ref.Customer AS c "
                   f"WHERE c.CustomerId = o.CustomerId) AS v FROM {ORDERS} AS o;"),
    "in_where": f"SELECT OrderId FROM {ORDERS} WHERE OrderId > (SELECT COUNT_BIG(*) FROM ref.Customer);",
    "in_if": f"IF (SELECT COUNT_BIG(*) FROM {ORDERS}) > 0\n  SELECT 1 AS one;",
    "in_list": f"SELECT o.OrderId FROM {ORDERS} AS o WHERE o.Note IN (SELECT QUOTENAME(p.Note) FROM {ORDERS} AS p);",
    "not_in_list": (f"SELECT o.OrderId FROM {ORDERS} AS o WHERE o.OrderId NOT IN "
                    f"(SELECT COUNT_BIG(*) FROM {ORDERS} AS p GROUP BY p.CustomerId);"),
    "union": f"SELECT QUOTENAME(o.Note) AS v FROM {ORDERS} AS o UNION SELECT o.Note FROM {ORDERS} AS o;",
    "union_all_second": (f"SELECT o.OrderId AS v FROM {ORDERS} AS o UNION ALL "
                         f"SELECT COUNT_BIG(*) OVER () FROM {ORDERS};"),
    "except": f"SELECT o.Note FROM {ORDERS} AS o EXCEPT SELECT QUOTENAME(p.Note) FROM {ORDERS} AS p;",
    "intersect": f"SELECT COUNT_BIG(*) AS v FROM {ORDERS} INTERSECT SELECT OrderId FROM {ORDERS};",
}


@pytest.mark.parametrize("subquery", SUBQUERIES)
def test_3_an_unlowered_value_met_through_a_subquery_or_set_operation_is_a_manual_item(corpus_snapshot, subquery):
    sql = proc_text(SUBQUERIES[subquery])

    assert manual(lowered(corpus_snapshot, sql))
    assert generated(corpus_snapshot, sql).file.manual_items


@pytest.mark.parametrize("query, column", [
    (f"SELECT u.Boxed FROM (SELECT QUOTENAME(o.Note) AS Boxed FROM {ORDERS} AS o "
     f"UNION ALL SELECT p.Note FROM {ORDERS} AS p) AS u", "Boxed"),
    (f"SELECT (SELECT TOP (1) d.HowMany FROM ({COUNTED}) AS d) AS v", "HowMany"),
    (f"SELECT o.OrderId FROM {ORDERS} AS o WHERE o.Note IN (SELECT d.Boxed FROM ({BOXED}) AS d)", "Boxed"),
    (f"SELECT d.Boxed FROM ({BOXED}) AS d UNION SELECT o.Note FROM {ORDERS} AS o", "Boxed"),
])
def test_3_a_named_unlowered_column_in_a_subquery_or_branch_is_named(corpus_snapshot, query, column):
    assert_manual_naming(corpus_snapshot, proc_text(f"{query};"), column)


@pytest.mark.parametrize("sql, kind, column", [
    (proc_text(f"SELECT QUOTENAME(o.Note) AS Boxed, o.OrderId FROM {ORDERS} AS o ORDER BY Boxed;"),
     "procedure", "Boxed"),
    (proc_text(f"SELECT o.OrderId, PERCENT_RANK() OVER (ORDER BY o.OrderId) AS Ranked FROM {ORDERS} AS o "
               "ORDER BY Ranked DESC, o.OrderId;"), "procedure", "Ranked"),
    (view_text(f"SELECT TOP (5) COUNT_BIG(*) OVER (PARTITION BY o.CustomerId) AS HowMany, o.OrderId "
               f"FROM {ORDERS} AS o ORDER BY [HowMany]"), "view", "HowMany"),
])
def test_3_order_by_the_alias_of_an_unlowered_output_is_a_manual_item_naming_it(corpus_snapshot, sql, kind, column):
    assert_manual_naming(corpus_snapshot, sql, column, kind)


# ---------------------------------------------------------------- 4: guard, columns of known type


def column_types(artefact, name: str) -> list[str]:
    return [str(n.type and n.type.name) for n in of_kind(artefact, "column") if n.attrs["column"] == name]


@pytest.mark.parametrize("query", [
    f"SELECT d.OrderId FROM ({BOXED}) AS d",
    f"SELECT OrderId FROM ({BOXED}) AS d WHERE d.OrderId > 3 ORDER BY OrderId",
    f"WITH c AS ({BOXED}) SELECT c.OrderId FROM c WHERE c.Note IS NULL",
    f"SELECT o.Status FROM {ORDERS} AS o JOIN ({BOXED}) AS d ON d.OrderId = o.OrderId",
])
def test_4_a_known_column_beside_an_unlowered_one_is_lowered_as_today(corpus_snapshot, query):
    artefact = lowered(corpus_snapshot, proc_text(f"{query};"))

    assert [n.attrs["text"] for n in manual(artefact)] == ["QUOTENAME(p.Note)"]
    assert column_types(artefact, "OrderId") and set(column_types(artefact, "OrderId")) == {"integer"}


@pytest.mark.parametrize("later", [
    "SELECT OrderId FROM #t;",
    "UPDATE #t SET CustomerId = OrderId WHERE OrderId > 1;",
    "DECLARE @v int;\nSELECT @v = OrderId FROM #t;",
    "SELECT s.OrderId INTO #u FROM #t AS s;\nSELECT OrderId FROM #u;",
    "SELECT COUNT(*) AS n FROM #t;",
])
def test_4_a_known_temp_table_column_beside_an_unlowered_one_is_lowered_as_today(corpus_snapshot, later):
    artefact = lowered(corpus_snapshot, proc_text(INTO_T + later))

    assert [n.attrs["text"] for n in manual(artefact)] == ["QUOTENAME(o.Note)"]


@pytest.mark.parametrize("body", [
    # the same name on another relation, which has a type
    f"SELECT o.Note FROM {ORDERS} AS o JOIN (SELECT QUOTENAME(p.Name) AS Note, p.CustomerId FROM ref.Customer AS p) "
    "AS d ON d.CustomerId = o.CustomerId;",
    # the same name on another temp table, which has a type
    INTO_T + f"SELECT o.Note AS Boxed INTO #u FROM {ORDERS} AS o;\nSELECT Boxed FROM #u;",
    # the column is declared: what was inserted does not change its type
    f"CREATE TABLE #d (Boxed nvarchar(300));\nINSERT INTO #d (Boxed) SELECT QUOTENAME(o.Note) FROM {ORDERS} AS o;\n"
    "SELECT Boxed FROM #d;",
    # nothing reads the unlowered column
    f"SELECT COUNT(*) AS n FROM ({BOXED}) AS d;",
], ids=["same_name_elsewhere", "other_temp_table", "declared", "not_read"])
def test_4_only_the_unlowered_value_itself_is_manual_work(corpus_snapshot, body):
    artefact = lowered(corpus_snapshot, proc_text(body))

    assert len(manual(artefact)) == 1 and manual(artefact)[0].attrs["text"].startswith("QUOTENAME(")


# ---------------------------------------------------------------- 5: reading a global temp table the artefact creates

CREATED = "CREATE TABLE ##t (x int);\n"
GLOBAL_READS = {
    "plain": (CREATED, "SELECT x FROM ##t;"),
    "star": (CREATED, "SELECT * FROM ##t AS g WHERE g.x > 0;"),
    "ordered": (CREATED, "SELECT x FROM ##t ORDER BY x DESC;"),
    "grouped": (CREATED, "SELECT x, COUNT(*) AS n FROM ##t GROUP BY x;"),
    "select_into": (f"SELECT o.OrderId AS x INTO ##t FROM {ORDERS} AS o;\n", "SELECT x FROM ##t;"),
}


@pytest.mark.parametrize("read", GLOBAL_READS)
def test_5_a_read_of_a_created_global_temp_table_is_manual_work_for_the_write_forms(corpus_snapshot, read):
    create, query = GLOBAL_READS[read]
    sql = proc_text(create + query)
    lowered(corpus_snapshot, sql)

    items = generated(corpus_snapshot, sql).file.manual_items

    # the read is on line 3 of the module
    on_the_read = [m for m in items if m.source_position.startswith("L3:")]
    assert any(untranslatable.WRITE_FORMS in m.waits_for for m in on_the_read), items


@pytest.mark.parametrize("query", [
    f"SELECT o.OrderId, g.x FROM {ORDERS} AS o JOIN ##t AS g ON g.x = o.OrderId;",
    f"SELECT o.OrderId FROM {ORDERS} AS o LEFT JOIN ##t AS g ON g.x = o.OrderId WHERE g.x IS NULL;",
    "SELECT d.x FROM (SELECT x FROM ##t) AS d;",
    "WITH c AS (SELECT x FROM ##t) SELECT x FROM c;",
    f"SELECT x FROM ##t UNION ALL SELECT OrderId FROM {ORDERS};",
    f"SELECT OrderId FROM {ORDERS} WHERE OrderId IN (SELECT g.x FROM ##t AS g);",
    f"SELECT OrderId FROM {ORDERS} AS o WHERE EXISTS (SELECT 1 FROM ##t AS g WHERE g.x = o.OrderId);",
    "DECLARE @n int;\nSET @n = (SELECT TOP (1) x FROM ##t);",
    "DECLARE @n int;\nSELECT @n = x FROM ##t;",
    "INSERT INTO ref.Customer (CustomerCode, Name, Region) SELECT 'a', N'b', 'c' FROM ##t;",
])
def test_5_a_created_global_temp_table_read_joined_in_a_subquery_or_in_a_write_generates(corpus_snapshot, query):
    sql = proc_text(CREATED + query)
    lowered(corpus_snapshot, sql)

    items = generated(corpus_snapshot, sql).file.manual_items

    assert [m for m in items if not m.source_position.startswith("L2:")], items


# ---------------------------------------------------------------- 6: writing a global temp table nothing creates

UNCREATED_WRITES = [
    "INSERT INTO ##stage (Id) VALUES (1);",
    "INSERT INTO ##stage VALUES (1, 2);",
    f"INSERT INTO ##stage (Id) SELECT OrderId FROM {ORDERS};",
    "UPDATE ##stage SET Id = 2;",
    "UPDATE ##stage SET Id = Id + 1 WHERE Qty > 0;",
    "UPDATE s SET Id = 2 FROM ##stage AS s;",
    "DELETE FROM ##stage;",
    "DELETE ##stage WHERE Id = 1;",
    "DELETE s FROM ##stage AS s WHERE s.Id = 1;",
    "TRUNCATE TABLE ##stage;",
]
CREATIONS_ELSEWHERE = {"none": "", "tempdb_dot_dot": "CREATE TABLE tempdb..##stage (Id int, Qty int);\n",
                       "tempdb_dbo": "CREATE TABLE tempdb.dbo.##stage (Id int, Qty int);\n"}


def assert_kept_with_a_true_reason(snapshot, body: str, write: str, created: bool = False):
    sql = proc_text(body)
    artefact = lowered(snapshot, sql)
    [kept] = [n for n in manual(artefact) if "##stage" in n.attrs["text"] and n.attrs["text"].startswith(write[:6])]
    reason = kept.attrs["reason"].lower()
    # a truncate is not lowered for any temp table, so saying so is true without naming this one
    assert ("temp table" if write.startswith("TRUNCATE") else "##stage") in reason, reason
    assert "not a column" not in reason, reason
    assert not (created and NOT_CREATED.search(reason)), reason
    assert generated(snapshot, sql).file.manual_items


@pytest.mark.parametrize("creation", CREATIONS_ELSEWHERE)
@pytest.mark.parametrize("write", UNCREATED_WRITES)
def test_6_a_write_to_a_global_temp_table_nothing_creates_is_a_manual_item(corpus_snapshot, write, creation):
    assert_kept_with_a_true_reason(corpus_snapshot, CREATIONS_ELSEWHERE[creation] + write, write,
                                   created=bool(CREATIONS_ELSEWHERE[creation]))


@pytest.mark.parametrize("block", ["IF 1 = 1\nBEGIN\n  {write}\nEND",
                                   "BEGIN TRY\n  {write}\nEND TRY\nBEGIN CATCH\n  SELECT 1 AS one;\nEND CATCH;"],
                         ids=["if", "try"])
@pytest.mark.parametrize("write", ["DELETE FROM ##stage;", "UPDATE ##stage SET Id = 2;"])
def test_6_a_nested_write_to_a_global_temp_table_nothing_creates_is_a_manual_item(corpus_snapshot, block, write):
    assert_kept_with_a_true_reason(corpus_snapshot, block.format(write=write), write)


# ---------------------------------------------------------------- 3, amendment: no false "not created"

CREATED_SOMEHOW = {
    "tempdb_dot_dot": "CREATE TABLE tempdb..##t (x int);",
    "dbo": "CREATE TABLE dbo.##t (x int);",
    "three_part_other_case": "CREATE TABLE tempdb.dbo.##T (x int);",
    "dropped": "CREATE TABLE ##t (x int);\nDROP TABLE ##t;",
    "select_into_dropped": f"SELECT OrderId AS x INTO ##t FROM {ORDERS};\nDROP TABLE IF EXISTS ##t;",
}
USES = {
    "select": "SELECT x FROM ##t;",
    "join": f"SELECT o.OrderId FROM {ORDERS} AS o JOIN ##t AS g ON g.x = o.OrderId;",
    "if_exists": "IF EXISTS (SELECT 1 FROM ##t WHERE x = 1)\n  SELECT 1 AS one;",
    "insert": "INSERT INTO ##t (x) VALUES (1);",
    "update": "UPDATE ##t SET x = 1;",
    "count": "SELECT COUNT(*) AS n FROM ##t;",
}


def listed(artefact) -> list[dict]:
    return report.global_temp_tables(artefact.body, treatment="a scratch table", caveat="not reproduced")


@pytest.mark.parametrize("use", USES)
@pytest.mark.parametrize("creation", CREATED_SOMEHOW)
def test_3_nothing_says_a_table_is_not_created_when_a_statement_creates_it(corpus_snapshot, creation, use):
    sql = proc_text(f"{CREATED_SOMEHOW[creation]}\n{USES[use]}")
    artefact = lowered(corpus_snapshot, sql)

    said = (reasons(artefact) + [m.reason for m in generated(corpus_snapshot, sql).file.manual_items]
            + [entry.get("text", "") for entry in listed(artefact)])

    assert said and not [text for text in said if NOT_CREATED.search(text.lower())], said


# ---------------------------------------------------------------- 3 and 7, amendment: a column with no recorded type


def without_the_type_of_note(snapshot) -> Snapshot:
    """sales.[Order].Note as folder extraction records a computed column: no type."""
    order = snapshot.get("RetailSample.sales.Order")
    blank = dict.fromkeys(("declared_type", "system_type", "max_length", "precision", "scale", "collation"))
    facts = tuple(dataclasses.replace(f, value=[{**c, **blank, "computed": True} if c["name"] == "Note" else c
                                                for c in f.value]) if f.name == "columns" else f
                  for f in order.facts)
    return Snapshot.of("test", [dataclasses.replace(order, facts=facts) if o.identity == order.identity else o
                                for o in snapshot.objects])


UNTYPED_READS = {
    "select": f"SELECT o.Note FROM {ORDERS} AS o;",
    "star": f"SELECT * FROM {ORDERS};",
    "is_null": f"SELECT o.OrderId FROM {ORDERS} AS o WHERE o.Note IS NULL;",
    "comparison": f"SELECT o.OrderId FROM {ORDERS} AS o WHERE o.Note = N'x';",
    "derived": f"SELECT d.Note FROM (SELECT o.Note FROM {ORDERS} AS o) AS d;",
    "temp_table": f"SELECT o.Note INTO #t FROM {ORDERS} AS o;\nSELECT Note FROM #t;",
    "assign": f"DECLARE @v nvarchar(200);\nSELECT @v = o.Note FROM {ORDERS} AS o;",
    "set_subquery": f"DECLARE @v nvarchar(200);\nSET @v = (SELECT TOP (1) o.Note FROM {ORDERS} AS o);",
    "insert": f"INSERT INTO ref.Customer (CustomerCode, Name, Region) SELECT 'a', o.Note, 'n' FROM {ORDERS} AS o;",
    "update": f"UPDATE {ORDERS} SET Note = UPPER(Note);",
    "group_by": f"SELECT COUNT(*) AS n FROM {ORDERS} GROUP BY Note;",
    "order_by_alias": f"SELECT ISNULL(o.Note, N'') AS v FROM {ORDERS} AS o ORDER BY v;",
    "case": f"SELECT CASE WHEN o.OrderId > 1 THEN o.Note ELSE N'' END AS v FROM {ORDERS} AS o;",
}


def assert_manual_for_want_of_a_type(snapshot, sql: str, kind: str = "procedure"):
    artefact = lowered(snapshot, sql, kind)
    said = [reason.lower() for reason in reasons(artefact)]
    assert any(NO_TYPE.search(reason) for reason in said), said
    assert not [reason for reason in said if FALSE_CAUSE.search(reason)], said
    assert generated(snapshot, sql, kind).file.manual_items


@pytest.mark.parametrize("read", UNTYPED_READS)
def test_7_a_read_of_a_column_with_no_recorded_type_is_a_manual_item(corpus_snapshot, read):
    assert_manual_for_want_of_a_type(without_the_type_of_note(corpus_snapshot), proc_text(UNTYPED_READS[read]))


def test_7_a_view_of_a_column_with_no_recorded_type_is_a_manual_item(corpus_snapshot):
    assert_manual_for_want_of_a_type(without_the_type_of_note(corpus_snapshot),
                                     view_text(f"SELECT o.Note FROM {ORDERS} AS o"), "view")


# ---------------------------------------------------------------- 4, amendment: guard, targets that only look global

ALIASED = {
    "table_update": ("", "UPDATE {a} SET Name = N'x' FROM ref.Customer AS {a} WHERE {a}.CustomerId = 1;",
                     ("update_rows", "table", "RetailSample.ref.Customer")),
    "table_delete": ("", "DELETE {a} FROM ref.Customer AS {a} WHERE {a}.CustomerId = 1;",
                     ("delete_rows", "table", "RetailSample.ref.Customer")),
    "joined": ("", f"UPDATE {{a}} SET Name = N'x' FROM {ORDERS} AS o JOIN ref.Customer AS {{a}} "
                   "ON {a}.CustomerId = o.CustomerId;", ("update_rows", "table", "RetailSample.ref.Customer")),
    "temp_table": ("CREATE TABLE #s (x int);\n", "UPDATE {a} SET x = 1 FROM #s AS {a};",
                   ("update_rows", "temp_table", "#s")),
    "table_variable": ("DECLARE @s TABLE (x int);\n", "DELETE {a} FROM @s AS {a};",
                       ("delete_rows", "row_set", "@s")),
    "shadowing_a_global": ("CREATE TABLE ##a (x int);\n", "UPDATE {a} SET Name = N'x' FROM ref.Customer AS {a};",
                           ("update_rows", "table", "RetailSample.ref.Customer")),
}


def writes(artefact) -> list[tuple]:
    return [(n.kind, n.attrs["target_kind"], n.attrs["target"]) for n in artefact.nodes()
            if n.kind in ("update_rows", "delete_rows")]


@pytest.mark.parametrize("case", ALIASED)
def test_4_a_write_to_an_alias_that_begins_with_two_hashes_is_lowered_and_generated_as_today(corpus_snapshot, case):
    before, write, expected = ALIASED[case]
    hashed, plain = (proc_text(before + write.replace("{a}", alias)) for alias in ("##a", "a"))
    artefact = lowered(corpus_snapshot, hashed)

    assert not manual(artefact) and writes(artefact) == [expected]
    assert ([m.waits_for for m in generated(corpus_snapshot, hashed).file.manual_items]
            == [m.waits_for for m in generated(corpus_snapshot, plain).file.manual_items])


@pytest.mark.parametrize("write, kind", [
    ("UPDATE tempdb..##t SET x = 1 FROM ##t;", "update_rows"),
    ("UPDATE tempdb..##t SET x = y FROM ##t AS a WHERE a.y = 2;", "update_rows"),
    ("UPDATE tempdb.dbo.##t SET x = 1 FROM ##t;", "update_rows"),
    ("DELETE tempdb..##t FROM ##t;", "delete_rows"),
    ("DELETE FROM tempdb..##t FROM ##t AS a WHERE a.x = 1;", "delete_rows"),
])
def test_4_a_qualified_write_to_a_created_global_temp_table_is_lowered_as_today(corpus_snapshot, write, kind):
    sql = proc_text(f"CREATE TABLE ##t (x int, y int);\n{write}")
    artefact = lowered(corpus_snapshot, sql)

    assert not manual(artefact) and writes(artefact) == [(kind, "global_temp_table", "##t")]
    assert {m.waits_for for m in generated(corpus_snapshot, sql).file.manual_items} == {("#121",)}


# ---------------------------------------------------------------- 6, amendment: guard, the report's list


@pytest.mark.parametrize("body, names", [
    ("CREATE TABLE tempdb..##t (x int);\nSELECT x FROM ##t;", {"##t"}),
    ("CREATE TABLE dbo.##t (x int);\nSELECT x FROM ##t;", {"##t"}),
    ("CREATE TABLE tempdb.dbo.##T (x int);\nSELECT x FROM [##t];", {"##t"}),
    ("CREATE TABLE tempdb..##t (x int);\nIF EXISTS (SELECT 1 FROM ##t)\n  SELECT 1 AS one;", {"##t"}),
    ("CREATE TABLE dbo.##t (x int);\nIF NOT EXISTS (SELECT 1 FROM ##t)\n  SELECT 1 AS one;", {"##t"}),
    ("CREATE TABLE ##u (x int);\nCREATE TABLE dbo.##t (x int);\nSELECT x FROM ##t;", {"##t", "##u"}),
    ("SELECT x FROM ##t;", {"##t"}),
])
def test_6_the_report_still_lists_every_global_temp_table_it_named(corpus_snapshot, body, names):
    artefact = lowered(corpus_snapshot, proc_text(body))

    assert {entry["name"].casefold() for entry in listed(artefact)} == names


# ---------------------------------------------------------------- 7, amendment: no expression is left without a type

# name: (the value, the type that holds it). json and vector are SQL Server 2025 types.
TYPELESS = {
    "dateadd_day": ("DATEADD(day, 1, NULL)", "datetime"),
    "dateadd_year": ("DATEADD(year, -2, NULL)", "datetime"),
    "lag": ("LAG(DATEADD(day, 1, NULL)) OVER (ORDER BY o.OrderId)", "datetime"),
    "lead": ("LEAD(DATEADD(day, 1, NULL), 2) OVER (ORDER BY o.OrderId)", "datetime"),
    "first_value": ("FIRST_VALUE(DATEADD(day, 1, NULL)) OVER (ORDER BY o.OrderId)", "datetime"),
    "last_value": ("LAST_VALUE(DATEADD(day, 1, NULL)) OVER (ORDER BY o.OrderId)", "datetime"),
    "json": ("CAST(CAST('{}' AS json) AS nvarchar(100))", "nvarchar"),
    "vector": ("CAST(CAST('[1]' AS vector(1)) AS nvarchar(100))", "nvarchar"),
}
RETURNS = {"datetime": {"declared_type": "datetime", "system_type": "datetime", "max_length": 8, "precision": 23,
                        "scale": 3, "collation": None},
           "nvarchar": {"declared_type": "nvarchar", "system_type": "nvarchar", "max_length": 200, "precision": 0,
                        "scale": 0, "collation": "SQL_Latin1_General_CP1_CI_AS"}}


def in_a_host(host: str, value: str) -> str:
    rows = f"FROM {ORDERS} AS o"
    # a window function may not stand in SET or RETURN: a subquery holds it there
    alone = f"(SELECT TOP (1) {value} {rows})" if " OVER " in value else value
    return {"view": view_text(f"SELECT {value} AS V {rows}"),
            "select": proc_text(f"SELECT {value} AS V {rows};"),
            "insert": proc_text(f"INSERT INTO ref.Customer (CustomerCode, Name, Region) SELECT 'a', {value}, 'n' {rows};"),
            "update": proc_text(f"UPDATE {ORDERS} SET Note = {alone};"),
            "assign": proc_text(f"DECLARE @v nvarchar(100);\nSET @v = {alone};"),
            "return": alone}[host]


@pytest.mark.parametrize("host", ["view", "select", "insert", "update", "assign"])
@pytest.mark.parametrize("value", TYPELESS)
def test_7_a_value_of_no_established_type_is_a_manual_item(corpus_snapshot, host, value):
    sql = in_a_host(host, TYPELESS[value][0])

    assert_manual_for_want_of_a_type(corpus_snapshot, sql, "view" if host == "view" else "procedure")


@pytest.mark.parametrize("value", TYPELESS)
def test_7_a_scalar_function_returning_a_value_of_no_established_type_is_a_manual_item(corpus_snapshot, value):
    text, held = TYPELESS[value]
    returned = in_a_host("return", text)
    sql = f"CREATE FUNCTION sales.uspTest () RETURNS {held}{'(100)' if held == 'nvarchar' else ''} " \
          f"AS BEGIN RETURN {returned} END"
    reader, identity = synthetic_module(corpus_snapshot, sql, "scalar_function", name="uspTest", returns=RETURNS[held])
    artefact = lowering.lower_source(reader, identity)

    assert checked(artefact, reader) == []
    assert any(NO_TYPE.search(reason.lower()) for reason in reasons(artefact)), reasons(artefact)
    result = generate_text(corpus_snapshot, sql, kind="scalar_function", name="uspTest", returns=RETURNS[held])
    assert result.layer1.passed and result.file.manual_items


@pytest.mark.parametrize("body", [
    "DECLARE @j json;\nIF @j IS NULL\n  SELECT 1 AS one;",
    "DECLARE @j json;\nIF @j IS NOT NULL\n  SELECT 1 AS one;",
    "DECLARE @d datetime = DATEADD(day, 1, NULL);",
    f"SELECT OrderId FROM {ORDERS} WHERE DATEADD(day, 1, NULL) IS NULL;",
], ids=["json_is_null", "json_is_not_null", "initial_value", "where_is_null"])
def test_7_a_later_test_or_initial_value_of_no_established_type_is_a_manual_item(corpus_snapshot, body):
    assert_manual_for_want_of_a_type(corpus_snapshot, proc_text(body))


# ---------------------------------------------------------------- 6: writing a global temp table after dropping it

DROPPED = {
    "created": "CREATE TABLE ##t (x int);\nDROP TABLE ##t;",
    "if_exists": "CREATE TABLE ##t (x int);\nDROP TABLE IF EXISTS ##t;",
    "select_into": f"SELECT OrderId AS x INTO ##t FROM {ORDERS};\nDROP TABLE ##t;",
}
WRITES_AFTER_DROP = [
    "INSERT INTO ##t (x) VALUES (1);",
    f"INSERT INTO ##t (x) SELECT OrderId FROM {ORDERS};",
    "UPDATE ##t SET x = 1;",
    "UPDATE a SET x = x + 1 FROM ##t AS a WHERE a.x > 0;",
    "DELETE FROM ##t;",
    "DELETE ##t WHERE x = 1;",
    "DELETE a FROM ##t AS a;",
]


def assert_kept_after_a_drop(snapshot, body: str, write: str):
    sql = proc_text(body)
    artefact = lowered(snapshot, sql)
    [kept] = [n for n in manual(artefact) if "##t" in n.attrs["text"] and n.attrs["text"].startswith(write[:6])]
    items = generated(snapshot, sql).file.manual_items

    assert items
    said = [kept.attrs["reason"]] + [m.reason for m in items]
    assert not [text for text in said if NOT_CREATED.search(text.lower())], said


@pytest.mark.parametrize("dropped", DROPPED)
@pytest.mark.parametrize("write", WRITES_AFTER_DROP)
def test_6_a_write_to_a_global_temp_table_after_its_drop_is_a_manual_item(corpus_snapshot, write, dropped):
    assert_kept_after_a_drop(corpus_snapshot, f"{DROPPED[dropped]}\n{write}", write)


@pytest.mark.parametrize("write", ["INSERT INTO ##t (x) VALUES (1);", "UPDATE ##t SET x = 1;", "DELETE FROM ##t;"])
def test_6_a_nested_write_to_a_global_temp_table_after_its_drop_is_a_manual_item(corpus_snapshot, write):
    body = f"{DROPPED['created']}\nIF 1 = 1\nBEGIN\n  {write}\nEND"

    assert_kept_after_a_drop(corpus_snapshot, body, write)


# ---------------------------------------------------------------- 7, amendment B: a DECLARE with a value of no type

# name: (the declaration, the variable whose value has no established type)
DECLARATIONS = {
    "json_last": ("DECLARE @k int = 1, @j json = '{}';", ["@k", "@j"], "@j"),
    "json_first": ("DECLARE @j json = '{}', @k int = 1;", ["@j", "@k"], "@j"),
    "json_between": ("DECLARE @m int = 5, @j json = '[1]', @k int = 1;", ["@m", "@j", "@k"], "@j"),
    "vector_last": ("DECLARE @k int = 1, @v vector(1) = '[1]';", ["@k", "@v"], "@v"),
    "datetime_first": ("DECLARE @d datetime = DATEADD(day, 1, NULL), @k int = 1;", ["@d", "@k"], "@d"),
    "datetime_last": ("DECLARE @k int = 1, @d datetime = DATEADD(year, -2, NULL);", ["@k", "@d"], "@d"),
}
AFTER_DECLARE = {
    "select": "SELECT @k AS k;",
    "set": "SET @k = 2;",
    "if": "IF @k > 0\n  SET @k = @k + 1;",
    "while": "WHILE @k < 3\n  SET @k += 1;",
}


def shape(artefact) -> list[tuple]:
    """The statements other than the declarations, with what each is made of."""
    return [(n.kind, n.attrs.get("variable"), [(c.role, c.kind) for c in n.children])
            for n in artefact.body.children_with("statement") if n.kind != "declare_variable"]


def assert_only_the_value_is_manual(artefact, declared: list[str], typeless: str):
    made = {n.attrs["name"]: n for n in of_kind(artefact, "declare_variable")}
    assert list(made) == declared
    [kept] = manual(artefact)
    assert any(n is kept for n in made[typeless].walk()), (kept.attrs["text"], kept.attrs["reason"])
    assert NO_TYPE.search(kept.attrs["reason"].lower()), kept.attrs["reason"]


@pytest.mark.parametrize("later", AFTER_DECLARE)
@pytest.mark.parametrize("declaration", DECLARATIONS)
def test_7_a_declared_value_of_no_type_leaves_the_variables_declared(corpus_snapshot, declaration, later):
    text, declared, typeless = DECLARATIONS[declaration]
    sql = proc_text(f"{text}\n{AFTER_DECLARE[later]}")
    artefact = lowered(corpus_snapshot, sql)

    assert_only_the_value_is_manual(artefact, declared, typeless)
    assert shape(artefact) == shape(lowered(corpus_snapshot, proc_text(f"DECLARE @k int = 1;\n{AFTER_DECLARE[later]}")))
    assert generated(corpus_snapshot, sql).file.manual_items


@pytest.mark.parametrize("declaration", DECLARATIONS)
def test_7_a_declared_value_of_no_type_in_a_script_leaves_the_variables_declared(corpus_snapshot, declaration):
    text, declared, typeless = DECLARATIONS[declaration]
    sql = f"{text}\nSET @k = 2;\nSELECT @k AS k;"
    artefact = lowered(corpus_snapshot, sql, "query_batch")

    assert_only_the_value_is_manual(artefact, declared, typeless)
    assert generated(corpus_snapshot, sql, "query_batch").file.manual_items


@pytest.mark.parametrize("declaration", DECLARATIONS)
def test_7_a_declared_value_of_no_type_in_a_function_leaves_the_variables_declared(corpus_snapshot, declaration):
    text, declared, typeless = DECLARATIONS[declaration]
    sql = f"CREATE FUNCTION sales.uspTest () RETURNS int AS BEGIN {text} SET @k += 1; RETURN @k END"
    returns = {"declared_type": "int", "system_type": "int", "max_length": 4, "precision": 10, "scale": 0,
               "collation": None}
    reader, identity = synthetic_module(corpus_snapshot, sql, "scalar_function", name="uspTest", returns=returns)
    artefact = lowering.lower_source(reader, identity)

    assert checked(artefact, reader) == []
    assert_only_the_value_is_manual(artefact, declared, typeless)
    result = generate_text(corpus_snapshot, sql, kind="scalar_function", name="uspTest", returns=returns)
    assert result.layer1.passed and result.file.manual_items


# ---------------------------------------------------------------- 4, amendment B: a DROP that a rollback undoes

CREATE_T = "CREATE TABLE ##t (x int);\n"
UNDONE = {
    "rollback": "BEGIN TRAN;\nDROP TABLE ##t;\nROLLBACK;",
    "named": "BEGIN TRANSACTION work;\nDROP TABLE ##t;\nROLLBACK TRANSACTION work;",
    "save_point": "BEGIN TRAN;\nSAVE TRAN s;\nDROP TABLE IF EXISTS ##t;\nROLLBACK TRAN s;",
    "in_try": "BEGIN TRY\n  BEGIN TRAN;\n  DROP TABLE ##t;\n  ROLLBACK;\nEND TRY\nBEGIN CATCH\n"
              "  SELECT 1 AS one;\nEND CATCH;",
    "in_catch": "BEGIN TRAN;\nBEGIN TRY\n  DROP TABLE ##t;\n  THROW 50000, N'x', 1;\nEND TRY\nBEGIN CATCH\n"
                "  ROLLBACK;\nEND CATCH;",
    "in_if": "IF 1 = 1\nBEGIN\n  BEGIN TRAN;\n  DROP TABLE ##t;\n  ROLLBACK;\nEND",
}
WRITES_OF_T = {
    "delete": ("DELETE FROM ##t;", "delete_rows"),
    "delete_where": ("DELETE FROM ##t WHERE x = 1;", "delete_rows"),
    "update": ("UPDATE ##t SET x = 1;", "update_rows"),
    "insert": ("INSERT INTO ##t (x) VALUES (1);", "insert_rows"),
}
# what is lowered today: after a rollback in the same batch level only the DELETE of every row, otherwise all four
LOWERED_TODAY = ([(undo, "delete") for undo in ("rollback", "named", "save_point")]
                 + [(undo, write) for undo in ("in_try", "in_catch", "in_if") for write in WRITES_OF_T])


@pytest.mark.parametrize("undo, write", LOWERED_TODAY)
def test_4_a_write_after_a_rolled_back_drop_is_lowered_as_today(corpus_snapshot, undo, write):
    statement, kind = WRITES_OF_T[write]
    sql = proc_text(f"{CREATE_T}{UNDONE[undo]}\n{statement}")
    artefact = lowered(corpus_snapshot, sql)
    written = artefact.body.children_with("statement")[-1]

    assert not manual(artefact)
    assert (written.kind, written.attrs.get("target_kind"), written.attrs.get("target")) == (
        kind, "global_temp_table", "##t")
    line = f"L{sql[:sql.rindex(statement)].count(chr(10)) + 1}:"
    items = generated(corpus_snapshot, sql).file.manual_items
    assert [m.waits_for for m in items if m.source_position.startswith(line)] == [("#121",)], items


@pytest.mark.parametrize("write", ["delete_where", "update", "insert"])
@pytest.mark.parametrize("undo", ["rollback", "named", "save_point"])
def test_4_a_write_after_a_rolled_back_drop_is_not_said_to_write_an_uncreated_table(corpus_snapshot, undo, write):
    sql = proc_text(f"{CREATE_T}{UNDONE[undo]}\n{WRITES_OF_T[write][0]}")
    artefact = lowered(corpus_snapshot, sql)

    said = reasons(artefact) + [m.reason for m in generated(corpus_snapshot, sql).file.manual_items]

    assert not [text for text in said if NOT_CREATED.search(text.lower())], said


# ---------------------------------------------------------------- 6, amendment B: no entry contradicts itself


@pytest.mark.parametrize("use", [
    "SELECT COUNT(*) AS n FROM ##t;",
    "SELECT 1 AS one FROM ##t;",
    f"SELECT o.OrderId FROM {ORDERS} AS o CROSS JOIN ##t;",
    "SELECT MAX(x) AS m FROM ##t;",
    "IF EXISTS (SELECT 1 FROM ##t)\n  SELECT 1 AS one;",
    "SELECT COUNT(*) AS n FROM ##t;\nSELECT x FROM ##t;",
])
@pytest.mark.parametrize("creation", CREATED_SOMEHOW)
def test_6_no_entry_of_the_report_says_both_created_and_not_created_here(corpus_snapshot, creation, use):
    artefact = lowered(corpus_snapshot, proc_text(f"{CREATED_SOMEHOW[creation]}\n{use}"))

    for entry in listed(artefact):
        says_it_is_created = re.search(r"\bcreat", NOT_CREATED.sub("", entry.get("text", "").lower()))
        assert not (says_it_is_created and entry["created_in_artefact"] is False), entry
