"""Valid T-SQL must not crash lowering: lowering catches only `Opaque` and a run has no per-artefact handler, so
anything else raised on valid T-SQL stops the whole run. Each test is named after its acceptance criterion.

Expected values come from T-SQL's documented behaviour (a method call or property set on a variable changes part of
its value, an IDENTITY seed and increment may be negative, an alias in a derived table is not visible outside it) and
from the rule that what is not lowered is a manual item (an opaque fragment) with its reason."""
import pytest

from lowering_helpers import lower_source_text, of_kind
from procedural_helpers import PROC, checked

ORDER = "RetailSample.sales.Order"


def lowered(snapshot, sql: str, kind: str = "procedure"):
    artefact, reader = lower_source_text(snapshot, sql, kind=kind, name="uspTest")
    assert checked(artefact, reader) == []
    return artefact


def body(snapshot, text: str):
    return lowered(snapshot, PROC.format(params="", body=text))


def statements(artefact):
    return artefact.body.children_with("statement")


def manual(artefact):
    return of_kind(artefact, "opaque_fragment")


def variable_uses(artefact, name: str):
    """The lowered reads and assignments of a variable."""
    return ([n for n in of_kind(artefact, "variable") if n.attrs["name"] == name]
            + [n for n in of_kind(artefact, "assign") if n.attrs["variable"] == name])


# ---------------------------------------------------------------- 1: aggregates with OVER

AGGREGATE_CALLS = [
    ("COUNT_BIG", "COUNT_BIG(*)", "OVER ()"),
    ("COUNT_BIG", "count_big(o.OrderId)", "OVER (PARTITION BY o.CustomerId)"),
    ("COUNT_BIG", "COUNT_BIG(*)", "OVER (ORDER BY o.OrderId ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)"),
    ("CHECKSUM_AGG", "CHECKSUM_AGG(o.CustomerId)", "OVER ()"),
    ("CHECKSUM_AGG", "Checksum_Agg(o.OrderId)", "OVER (PARTITION BY o.Status)"),
    ("STRING_AGG", "STRING_AGG(o.Status, ',')", "OVER ()"),
    ("STRING_AGG", "string_agg(o.OrderId, '; ')", "OVER (PARTITION BY o.CustomerId)"),
]
AGGREGATE_HOSTS = {
    "view": ("view", "CREATE VIEW sales.uspTest AS SELECT {call} AS A FROM sales.[Order] AS o"),
    "select": ("procedure", PROC.format(params="", body="SELECT {call} AS A FROM sales.[Order] AS o;")),
    "insert": ("procedure", PROC.format(
        params="", body="INSERT INTO ref.Customer (Name) SELECT {call} FROM sales.[Order] AS o;")),
}


@pytest.mark.parametrize("host", AGGREGATE_HOSTS)
@pytest.mark.parametrize("name, call, over", AGGREGATE_CALLS)
def test_1_an_aggregate_with_over_is_a_manual_item_naming_the_function(corpus_snapshot, host, name, call, over):
    kind, sql = AGGREGATE_HOSTS[host]

    artefact = lowered(corpus_snapshot, sql.replace("{call}", f"{call} {over}"), kind)

    assert any(name in n.attrs["reason"].upper() for n in manual(artefact)), [n.attrs["reason"] for n in manual(artefact)]


@pytest.mark.parametrize("host", AGGREGATE_HOSTS)
@pytest.mark.parametrize("name, call", sorted({(name, call) for name, call, _ in AGGREGATE_CALLS}))
def test_1_the_same_aggregate_without_over_is_a_manual_item_naming_the_function(corpus_snapshot, host, name, call):
    """The treatment the OVER form has to match."""
    kind, sql = AGGREGATE_HOSTS[host]

    artefact = lowered(corpus_snapshot, sql.replace("{call}", call), kind)

    assert any(name in n.attrs["reason"].upper() for n in manual(artefact))


# ---------------------------------------------------------------- 2: method calls and property sets on a variable

@pytest.mark.parametrize("declare, statement, variable", [
    ("DECLARE @x xml = '<r/>';", "SET @x.modify('insert <a/> into (/r)[1]');", "@x"),
    ("DECLARE @doc xml;", "SET @doc.modify('delete /r/a');", "@doc"),
    ("DECLARE @g geometry;", "SET @g.STSrid = 4326;", "@g"),
    ("DECLARE @where geography;", "SET @where.STSrid = 4269;", "@where"),
])
def test_2_a_method_call_or_property_set_on_a_variable_is_a_manual_item_not_an_assign(
        corpus_snapshot, declare, statement, variable):
    artefact = body(corpus_snapshot, f"{declare}\n{statement}")

    last = statements(artefact)[-1]
    assert last.kind == "opaque_fragment"
    assert statement.rstrip(";") in last.attrs["text"] and last.attrs["reason"]
    assert [n for n in of_kind(artefact, "assign") if n.attrs["variable"] == variable] == []


def test_2_a_method_call_inside_a_block_is_a_manual_item_and_no_assign(corpus_snapshot):
    artefact = body(corpus_snapshot,
                    "DECLARE @x xml, @i int = 0;\n"
                    "WHILE @i < 2\nBEGIN\n  SET @x.modify('insert <a/> into (/r)[1]');\n  SET @i += 1;\nEND")

    assert any(".modify(" in n.attrs["text"] for n in manual(artefact))
    assert [n.attrs["variable"] for n in of_kind(artefact, "assign")] == ["@i"]


# ---------------------------------------------------------------- 3: negative IDENTITY

IDENTITIES = [("IDENTITY(-1, -1)", -1, -1), ("IDENTITY(-100, 5)", -100, 5), ("IDENTITY(10, -2)", 10, -2),
              ("IDENTITY(-2147483648, 1)", -2147483648, 1), ("IDENTITY( - 7 , - 3 )", -7, -3)]


@pytest.mark.parametrize("create, operation", [
    ("DECLARE @t TABLE (Id int {identity} NOT NULL, Qty int NULL);", "declare_row_set_variable"),
    ("CREATE TABLE #t (Id int {identity} NOT NULL, Qty int NULL);", "create_temp_table"),
    ("CREATE TABLE ##t (Id int {identity} NOT NULL, Qty int NULL);", "create_global_temp_table"),
])
@pytest.mark.parametrize("identity, seed, increment", IDENTITIES)
def test_3_a_negative_identity_is_lowered_with_its_values(corpus_snapshot, create, operation, identity, seed,
                                                          increment):
    artefact = body(corpus_snapshot, create.format(identity=identity))

    [made] = statements(artefact)
    assert made.kind == operation
    assert made.attrs["columns"][0]["identity"] == {"seed": seed, "increment": increment}
    assert made.attrs["columns"][1]["identity"] is None


@pytest.mark.parametrize("identity", [identity for identity, _, _ in IDENTITIES])
def test_3_a_function_whose_return_table_has_a_negative_identity_is_lowered(corpus_snapshot, identity):
    """The representation records only a name and type for these columns: lowering it and passing the checker is all."""
    lowered(corpus_snapshot,
            f"CREATE FUNCTION sales.uspTest () RETURNS @t TABLE (Id int {identity} NOT NULL, Qty int NULL) "
            "AS BEGIN INSERT INTO @t (Qty) VALUES (1); RETURN END", "table_function")


# ---------------------------------------------------------------- 4: a write target named only inside a derived table

TEMP = "CREATE TABLE #t (Id int NOT NULL, Qty int NULL);\n"


@pytest.mark.parametrize("setup, write", [
    ("", "UPDATE o SET Status = 2 FROM (SELECT o.OrderId FROM sales.[Order] AS o) AS d;"),
    ("", "DELETE o FROM (SELECT o.OrderId FROM sales.[Order] AS o WHERE o.Status = 9) AS d;"),
    ("", "UPDATE sales.[Order] SET Status = 2 FROM (SELECT OrderId FROM sales.[Order]) AS d "
         "WHERE d.OrderId = 1;"),
    ("", "DELETE FROM sales.[Order] FROM (SELECT CustomerId FROM sales.[Order]) AS d WHERE d.CustomerId = 1;"),
    ("", "UPDATE o SET Status = 2 FROM ref.Customer AS c JOIN (SELECT o.CustomerId FROM sales.[Order] AS o) AS d "
         "ON d.CustomerId = c.CustomerId;"),
    ("", "DELETE o FROM (SELECT x.OrderId FROM (SELECT o.OrderId FROM sales.[Order] AS o) AS x) AS d;"),
    (TEMP, "UPDATE #t SET Qty = 1 FROM (SELECT Id FROM #t) AS d WHERE d.Id = 1;"),
    (TEMP, "DELETE FROM #t FROM (SELECT Id FROM #t) AS d WHERE d.Id = 1;"),
    (TEMP, "UPDATE a SET Qty = 1 FROM (SELECT a.Id FROM #t AS a) AS d;"),
    (TEMP, "DELETE a FROM (SELECT a.Id FROM #t AS a) AS d;"),
])
def test_4_a_write_whose_target_is_only_inside_a_derived_table_is_a_manual_item(corpus_snapshot, setup, write):
    artefact = body(corpus_snapshot, setup + write)

    last = statements(artefact)[-1]
    assert last.kind == "opaque_fragment"
    assert last.attrs["unlowered"] == "write_target_outside_from"
    assert of_kind(artefact, "update_rows") == [] and of_kind(artefact, "delete_rows") == []


# the derived table's `o` is another table than the outer `o`, so the target says which of the two was taken
INNER = "(SELECT o.CustomerId AS Id FROM ref.Customer AS o) AS d"
OUTER = "sales.[Order] AS o"


@pytest.mark.parametrize("write, operation", [
    (f"UPDATE o SET Status = 2 FROM {INNER} JOIN {OUTER} ON o.CustomerId = d.Id;", "update_rows"),
    (f"UPDATE o SET Status = 2 FROM {OUTER} JOIN {INNER} ON o.CustomerId = d.Id;", "update_rows"),
    (f"DELETE o FROM {INNER} JOIN {OUTER} ON o.CustomerId = d.Id;", "delete_rows"),
    (f"DELETE o FROM {OUTER} JOIN {INNER} ON o.CustomerId = d.Id;", "delete_rows"),
])
def test_4_a_name_the_outer_from_also_has_is_the_outer_target_and_is_lowered(corpus_snapshot, write, operation):
    artefact = body(corpus_snapshot, write)

    [lowered_write] = statements(artefact)
    assert lowered_write.kind == operation
    assert (lowered_write.attrs["target"], lowered_write.attrs["target_alias"]) == (ORDER, "o")


@pytest.mark.parametrize("write, operation", [
    ("UPDATE a SET Qty = 1 FROM (SELECT a.Id FROM #u AS a) AS d JOIN #t AS a ON a.Id = d.Id;", "update_rows"),
    ("DELETE a FROM (SELECT a.Id FROM #u AS a) AS d JOIN #t AS a ON a.Id = d.Id;", "delete_rows"),
])
def test_4_a_temp_table_the_outer_from_also_names_is_the_target(corpus_snapshot, write, operation):
    artefact = body(corpus_snapshot, TEMP + "CREATE TABLE #u (Id int NOT NULL);\n" + write)

    lowered_write = statements(artefact)[-1]
    assert lowered_write.kind == operation
    assert lowered_write.attrs["target"] == "#t"


# ---------------------------------------------------------------- 5: a statement kept as written declares nothing

FAILING_DECLARES = ["DECLARE @a int, @b dbo.SomeAliasType;",
                    "DECLARE @a int = 5, @b dbo.Code;",
                    "DECLARE @z bigint, @a int, @b dbo.OtherAlias = 'x';",
                    "DECLARE @b dbo.SomeAliasType, @a int;"]


@pytest.mark.parametrize("use", [
    "SET @a = 1;",
    "SET @a += 1;",
    "SELECT @a = 1;",
    "SELECT @a = o.Status FROM sales.[Order] AS o;",
])
@pytest.mark.parametrize("declare", FAILING_DECLARES)
def test_5_assigning_a_variable_of_a_declare_kept_as_written_is_a_manual_item(corpus_snapshot, declare, use):
    artefact = body(corpus_snapshot, f"{declare}\n{use}")

    first, last = statements(artefact)
    assert first.kind == "opaque_fragment" and last.kind == "opaque_fragment"
    assert of_kind(artefact, "assign") == [] and variable_uses(artefact, "@a") == []


@pytest.mark.parametrize("use", [
    "DECLARE @c int = 0;\nSET @c = @a + 1;",
    "DECLARE @c int = @a;",
    "IF @a = 1 SELECT o.OrderId FROM sales.[Order] AS o;",
    "SELECT o.OrderId FROM sales.[Order] AS o WHERE o.OrderId = @a;",
    "INSERT INTO ref.Customer (CustomerCode, Name) VALUES (@a, 'x');",
    "DECLARE c CURSOR LOCAL FOR SELECT o.OrderId FROM sales.[Order] AS o;\nOPEN c;\nFETCH NEXT FROM c INTO @a;",
])
def test_5_reading_a_variable_of_a_declare_kept_as_written_is_a_manual_item(corpus_snapshot, use):
    artefact = body(corpus_snapshot, f"DECLARE @a int, @b dbo.SomeAliasType;\n{use}")

    assert variable_uses(artefact, "@a") == []
    assert any("@a" in n.attrs["text"] for n in manual(artefact)[1:])


def test_5_a_declare_kept_as_written_in_a_block_declares_nothing_after_it(corpus_snapshot):
    artefact = body(corpus_snapshot,
                    "IF 1 = 1 BEGIN DECLARE @a int, @b dbo.SomeAliasType; END\nSET @a = 2;")

    assert statements(artefact)[-1].kind == "opaque_fragment"
    assert variable_uses(artefact, "@a") == []


@pytest.mark.parametrize("declare, use", [
    ("DECLARE @t TABLE (Id int, Qty int DEFAULT 0);", "INSERT INTO @t (Id) VALUES (1);"),
    ("DECLARE @t TABLE (Id int, CHECK (Id > 0));", "DELETE FROM @t;"),
    ("DECLARE @t TABLE (Id int, B dbo.SomeAliasType);", "UPDATE @t SET Id = 2;"),
    ("CREATE TABLE #t (Id int, Qty int DEFAULT 0);", "INSERT INTO #t (Id) VALUES (1);"),
    ("CREATE TABLE #t (Id int, CHECK (Id > 0));", "DELETE FROM #t;"),
    ("CREATE TABLE #t (Id int, B dbo.SomeAliasType);", "UPDATE #t SET Id = 2;"),
    ("DECLARE c CURSOR STATIC KEYSET FOR SELECT o.OrderId FROM sales.[Order] AS o;", "OPEN c;"),
])
def test_5_a_table_variable_temp_table_or_cursor_kept_as_written_declares_nothing(corpus_snapshot, declare, use):
    artefact = body(corpus_snapshot, f"{declare}\n{use}")

    assert [n.kind for n in statements(artefact)] == ["opaque_fragment", "opaque_fragment"]


# ---------------------------------------------------------------- 6: a return table lowering does not handle

@pytest.mark.parametrize("statements_text", ["RETURN", "INSERT INTO @t (A) VALUES (1); RETURN"])
@pytest.mark.parametrize("definition, why", [
    ("A int, B int DEFAULT 0", "default"),
    ("A int, B AS (A + 1)", "computed"),
    ("A int CHECK (A > 0)", "check"),
    ("A int, B int, CHECK (A < B)", "check"),
    ("A int, INDEX ix NONCLUSTERED (A)", "index"),
    ("A int, B dbo.SomeAliasType", "somealiastype"),
])
def test_6_a_return_table_lowering_does_not_handle_is_a_manual_item_with_its_reason(
        corpus_snapshot, definition, why, statements_text):
    artefact = lowered(corpus_snapshot,
                       f"CREATE FUNCTION sales.uspTest () RETURNS @t TABLE ({definition}) "
                       f"AS BEGIN {statements_text} END", "table_function")

    reasons = [n.attrs["reason"].lower() for n in manual(artefact)]
    assert any(why in reason for reason in reasons), reasons


# ---------------------------------------------------------------- 3: a seed or increment with a trailing dot

DOTTED_IDENTITIES = [("IDENTITY(-1., -1)", -1, -1), ("IDENTITY(1., 1.)", 1, 1), ("IDENTITY(100., -5.)", 100, -5),
                     ("IDENTITY(-10, -2.)", -10, -2), ("IDENTITY(-9999999999., 25.)", -9999999999, 25)]


@pytest.mark.parametrize("create", ["DECLARE @t TABLE (Id decimal(18, 0) {identity} NOT NULL);",
                                    "CREATE TABLE #t (Id numeric(18, 0) {identity} NOT NULL);",
                                    "CREATE TABLE ##t (Id decimal(18, 0) {identity} NOT NULL);"])
@pytest.mark.parametrize("identity, seed, increment", DOTTED_IDENTITIES)
def test_3_a_seed_or_increment_with_a_trailing_dot_is_recorded_as_an_integer(corpus_snapshot, create, identity,
                                                                             seed, increment):
    artefact = body(corpus_snapshot, create.format(identity=identity))

    [made] = statements(artefact)
    recorded = made.attrs["columns"][0]["identity"]
    assert recorded == {"seed": seed, "increment": increment}
    assert [type(v) for v in recorded.values()] == [int, int]


@pytest.mark.parametrize("identity", [identity for identity, _, _ in DOTTED_IDENTITIES])
def test_3_a_return_table_with_a_trailing_dot_identity_does_not_crash(corpus_snapshot, identity):
    lowered(corpus_snapshot,
            f"CREATE FUNCTION sales.uspTest () RETURNS @t TABLE (Id decimal(18, 0) {identity} NOT NULL, Qty int) "
            "AS BEGIN INSERT INTO @t (Qty) VALUES (1); RETURN END", "table_function")


# ---------------------------------------------------------------- 7: a column definition with no data type

UNTYPED = ["a int, timestamp", "a int, b bigint, TIMESTAMP", "a int, TimeStamp, b varchar(5) NULL",
           "a int NOT NULL, timestamp NOT NULL"]


def names_the_untyped_column(reason: str) -> bool:
    return "timestamp" in reason.lower() or "data type" in reason.lower()


@pytest.mark.parametrize("create, use", [
    ("DECLARE @t TABLE ({columns});", "INSERT INTO @t (a) VALUES (1);"),
    ("CREATE TABLE #t ({columns});", "INSERT INTO #t (a) VALUES (1);"),
    ("CREATE TABLE ##t ({columns});", "DELETE FROM ##t;"),
])
@pytest.mark.parametrize("columns", UNTYPED)
def test_7_a_column_with_no_data_type_makes_the_statement_a_manual_item(corpus_snapshot, columns, create, use):
    artefact = body(corpus_snapshot, f"{create.format(columns=columns)}\n{use}")

    made = statements(artefact)[0]
    assert made.kind == "opaque_fragment"
    assert names_the_untyped_column(made.attrs["reason"]), made.attrs["reason"]


@pytest.mark.parametrize("statements_text", ["RETURN", "INSERT INTO @t (a) VALUES (1); RETURN"])
@pytest.mark.parametrize("columns", UNTYPED)
def test_7_a_return_table_column_with_no_data_type_is_a_manual_item(corpus_snapshot, columns, statements_text):
    artefact = lowered(corpus_snapshot,
                       f"CREATE FUNCTION sales.uspTest () RETURNS @t TABLE ({columns}) "
                       f"AS BEGIN {statements_text} END", "table_function")

    reasons = [n.attrs["reason"] for n in manual(artefact)]
    assert any(names_the_untyped_column(reason) for reason in reasons), reasons



# ---------------------------------------------------------------- 5: a global temp table whose creation is kept as written

GLOBAL_CREATIONS = [
    "CREATE TABLE ##t (Id int, Qty int DEFAULT 0);",
    "CREATE TABLE ##t (Id int, Qty AS (Id + 1));",
    "CREATE TABLE ##t (Id int, CHECK (Id > 0));",
    "CREATE TABLE ##t (Id int, B dbo.SomeAliasType);",
    "CREATE TABLE ##t (Id int, timestamp);",
    "SELECT o.OrderId AS Id INTO ##t FROM nowhere.Missing AS o;",
    "SELECT o.OrderId AS Id INTO ##t FROM sales.[Order] AS o WHERE QUOTENAME(o.Status) = 'x';",
]


def is_manual_work(statement) -> bool:
    return any(n.kind == "opaque_fragment" or (n.kind == "external_reference" and n.attrs.get("manual"))
               for n in statement.walk())


@pytest.mark.parametrize("write", [
    "INSERT INTO ##t (Id) VALUES (1);",
    "UPDATE ##t SET Id = 2;",
    "UPDATE x SET Id = 2 FROM ##t AS x;",
    "DELETE FROM ##t WHERE Id = 1;",
    "MERGE ##t AS x USING (SELECT OrderId AS Id FROM sales.[Order]) AS s ON x.Id = s.Id "
    "WHEN MATCHED THEN UPDATE SET Id = s.Id WHEN NOT MATCHED THEN INSERT (Id) VALUES (s.Id);",
])
@pytest.mark.parametrize("creation", GLOBAL_CREATIONS)
def test_5_a_write_to_a_global_temp_table_whose_creation_is_kept_as_written_is_a_manual_item(
        corpus_snapshot, creation, write):
    artefact = body(corpus_snapshot, f"{creation}\n{write}")

    made, written = statements(artefact)
    assert made.kind == "opaque_fragment" and written.kind == "opaque_fragment"


@pytest.mark.parametrize("read", [
    "SELECT x.Id FROM ##t AS x;",
    "SELECT Id FROM ##t WHERE Id = 1;",
    "INSERT INTO ref.Customer (Name) SELECT x.Id FROM ##t AS x;",
    "MERGE ref.Customer AS c USING ##t AS x ON c.CustomerId = x.Id WHEN MATCHED THEN DELETE;",
])
@pytest.mark.parametrize("creation", GLOBAL_CREATIONS)
def test_5_a_read_of_a_global_temp_table_whose_creation_is_kept_as_written_is_a_manual_item(
        corpus_snapshot, creation, read):
    artefact = body(corpus_snapshot, f"{creation}\n{read}")

    made, reading = statements(artefact)
    assert made.kind == "opaque_fragment" and is_manual_work(reading)


# ---------------------------------------------------------------- 8: a statement kept as written stays so

RECEIVE = "RECEIVE TOP (1) message_body FROM dbo.SomeQueue INTO @m"
KEPT_WITH_INTO = [
    RECEIVE,
    "RECEIVE message_body FROM dbo.SomeQueue INTO @m WHERE conversation_handle = @h",
    "WAITFOR (RECEIVE TOP (1) message_body FROM dbo.SomeQueue INTO @m), TIMEOUT 1000",
    "FETCH NEXT FROM GLOBAL nowhere_cursor INTO @n",
    "FETCH NEXT FROM @cursor INTO @n",
    "INSERT INTO ##made_elsewhere (Id) VALUES (1)",
    "DELETE FROM nowhere.Missing OUTPUT deleted.message_body INTO @m",
    "SELECT o.OrderId INTO #s FROM nowhere.Missing AS o",
]
KEPT_PRELUDE = ("DECLARE @m TABLE (message_body varbinary(max) NULL);\n"
                "DECLARE @n int = 0, @h uniqueidentifier, @cursor CURSOR;\n")


@pytest.mark.parametrize("block", ["{kept};", "BEGIN TRY\n  {kept};\nEND TRY\nBEGIN CATCH\n  SET @n = 1;\nEND CATCH;"],
                         ids=["plain", "in_try"])
@pytest.mark.parametrize("kept", KEPT_WITH_INTO)
def test_8_a_statement_kept_as_written_with_an_into_clause_stays_kept_as_written(corpus_snapshot, block, kept):
    artefact = body(corpus_snapshot, f"{KEPT_PRELUDE}{block.format(kept=kept)}\nSET @n = 2;")

    assert any(kept in n.attrs["text"] and n.attrs["reason"] for n in manual(artefact))
    later = statements(artefact)[-1]
    assert (later.kind, later.attrs["variable"]) == ("assign", "@n")


def test_8_a_receive_into_a_table_variable_of_a_declare_kept_as_written_stays_kept_as_written(corpus_snapshot):
    artefact = body(corpus_snapshot,
                    f"DECLARE @m TABLE (message_body varbinary(max) DEFAULT 0x00);\n{RECEIVE};\n{RECEIVE};\nSELECT 1;")

    assert [n.kind for n in statements(artefact)] == ["opaque_fragment"] * 3 + ["emit_result_set"]
