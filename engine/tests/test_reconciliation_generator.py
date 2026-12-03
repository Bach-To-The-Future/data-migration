"""The testing module's blind generator (spec "Reconciliation", Data generation; ADR 0005): it fills the tables of a
catalog slice, satisfying types, keys and foreign keys, with check constraints met by rejection sampling against the
source. It sees the catalog slice and a seed, nothing else. Needs no server."""
import datetime
import decimal
import re

import pytest

from migrt.core.ir import VType
from migrt.core.testing import generator
from migrt.core.testing.inputs import CatalogSlice, Check, ColumnSpec, ForeignKey, TableSpec

INT = VType.of("integer", bits=32, signed=True)
SMALLINT = VType.of("integer", bits=16, signed=True)
TINYINT = VType.of("integer", bits=8, signed=False)
BIT = VType.of("boolean")
MONEY = VType.of("money", precision=19)
DECIMAL = VType.of("decimal", precision=8, scale=2)
DATETIME = VType.of("local_timestamp", rounding="1/300 second")
DATE = VType.of("date")
GUID = VType.of("guid")
XML = VType.of("xml")


def string(length, fixed=False, unit="utf16_units"):
    return VType.of("string", length=length, unit=unit, fixed=fixed, collation="SQL_Latin1_General_CP1_CI_AS",
                    origin="column")


PARENT = TableSpec(
    "Db.s.Parent",
    columns=(ColumnSpec("Id", INT, nullable=False, identity=(100, 10)),
             ColumnSpec("Code", string(6, fixed=True), nullable=False),
             ColumnSpec("Name", string(50), nullable=False),
             ColumnSpec("Price", MONEY, nullable=False),
             ColumnSpec("Weight", DECIMAL, nullable=True),
             ColumnSpec("Flag", BIT, nullable=False),
             ColumnSpec("Level", TINYINT, nullable=False),
             ColumnSpec("Stock", SMALLINT, nullable=False),
             ColumnSpec("Since", DATETIME, nullable=False),
             ColumnSpec("Born", DATE, nullable=True),
             ColumnSpec("Row", GUID, nullable=False),
             ColumnSpec("Doc", XML, nullable=True),
             ColumnSpec("Twice", INT, nullable=True, computed=True)),
    keys=(("Id",), ("Name",), ("Row",)),
)
CHILD = TableSpec(
    "Db.s.Child",
    columns=(ColumnSpec("ParentId", INT, nullable=False), ColumnSpec("Other", INT, nullable=True),
             ColumnSpec("Seq", INT, nullable=False), ColumnSpec("Qty", INT, nullable=False)),
    keys=(("ParentId", "Seq"),),
    foreign_keys=(ForeignKey(("ParentId",), "Db.s.Parent", ("Id",)), ForeignKey(("Other",), "Db.s.Parent", ("Id",))),
    checks=(Check("CK_Child_Qty", ("Qty",)),),
)
# The child comes first: the generator orders tables by their foreign keys itself.
SLICE = CatalogSlice((CHILD, PARENT))


def positive_quantities(table, rows):
    """A stand-in for the source evaluating CK_Child_Qty (Qty > 0) on candidate rows."""
    return [{"CK_Child_Qty"} if table == "Db.s.Child" and int(row["Qty"]) <= 0 else set() for row in rows]


def rows_of(test_input, table) -> list[dict]:
    t = test_input.tables[table]
    return [dict(zip(t.columns, row)) for row in t.rows]


def test_every_table_gets_its_rows_with_values_in_the_canonical_text_of_their_types():
    made = generator.generate(SLICE, seed=7, role="visible", accept=positive_quantities)
    parents = rows_of(made.input, "Db.s.Parent")

    assert len(parents) == generator.ROWS == 50
    assert "Twice" not in made.input.tables["Db.s.Parent"].columns        # computed: left to the engine
    for row in parents:
        assert -2**31 <= int(row["Id"]) < 2**31
        assert len(row["Code"]) == 6                                      # a fixed-length string is padded
        assert 1 <= len(row["Name"]) <= 50
        assert re.fullmatch(r"-?\d+\.\d{4}", row["Price"])
        assert row["Weight"] is None or re.fullmatch(r"-?\d{1,6}\.\d{2}", row["Weight"])
        assert row["Flag"] in ("true", "false")
        assert 0 <= int(row["Level"]) <= 255 and -2**15 <= int(row["Stock"]) < 2**15
        since = datetime.datetime.fromisoformat(row["Since"])
        assert since.microsecond % 10_000 == 0                            # on the 1/300-second grid exactly
        assert row["Born"] is None or datetime.date.fromisoformat(row["Born"])
        assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", row["Row"])
        assert row["Doc"] is None
        assert abs(decimal.Decimal(row["Price"])) <= decimal.Decimal("922337203685477.5807")   # money's range
    assert any(r["Weight"] is None for r in parents) and any(r["Weight"] is not None for r in parents)
    assert [n for n in made.notes if "Doc" in n["text"]], "a column filled with NULL only is said so"


def test_identity_values_are_the_ones_the_engine_would_give_an_empty_table():
    made = generator.generate(SLICE, seed=7, role="visible", accept=positive_quantities)
    assert [int(r["Id"]) for r in rows_of(made.input, "Db.s.Parent")] == [100 + 10 * i for i in range(50)]


def test_keys_are_distinct_even_where_a_collation_ignores_case_and_trailing_spaces():
    made = generator.generate(SLICE, seed=3, role="visible", accept=positive_quantities)
    parents = rows_of(made.input, "Db.s.Parent")
    names = [r["Name"].casefold().rstrip() for r in parents]
    assert len(set(names)) == len(names)
    assert len({r["Row"] for r in parents}) == len(parents)
    children = rows_of(made.input, "Db.s.Child")
    assert len({(r["ParentId"], r["Seq"]) for r in children}) == len(children)


def test_foreign_keys_point_at_rows_that_exist():
    made = generator.generate(SLICE, seed=11, role="visible", accept=positive_quantities)
    ids = {r["Id"] for r in rows_of(made.input, "Db.s.Parent")}
    children = rows_of(made.input, "Db.s.Child")
    assert children and all(r["ParentId"] in ids for r in children)
    assert all(r["Other"] is None or r["Other"] in ids for r in children)
    assert list(made.input.tables) == ["Db.s.Parent", "Db.s.Child"]      # in the order they load


def test_check_constraints_are_met_by_rejection_sampling_against_the_source():
    made = generator.generate(SLICE, seed=5, role="visible", accept=positive_quantities)
    children = rows_of(made.input, "Db.s.Child")
    assert len(children) == 50 and all(int(r["Qty"]) > 0 for r in children)


def test_a_check_it_cannot_meet_within_its_budget_leaves_the_table_short_and_says_so():
    def never(table, rows):
        return [{"CK_Child_Qty"} if table == "Db.s.Child" else set() for _ in rows]

    made = generator.generate(SLICE, seed=5, role="visible", accept=never)
    assert rows_of(made.input, "Db.s.Child") == []
    [note] = [n for n in made.notes if "CK_Child_Qty" in n["text"]]
    assert note["table"] == "Db.s.Child"


def test_the_same_seed_gives_the_same_input_and_another_seed_another():
    first = generator.generate(SLICE, seed=1, role="visible", accept=positive_quantities)
    again = generator.generate(SLICE, seed=1, role="visible", accept=positive_quantities)
    other = generator.generate(SLICE, seed=2, role="visible", accept=positive_quantities)
    assert first.input.to_json() == again.input.to_json()
    assert first.input.to_json() != other.input.to_json()


def test_the_input_document_round_trips_through_json():
    made = generator.generate(SLICE, seed=1, role="holdout", accept=positive_quantities)
    from migrt.core.testing.inputs import TestInput

    assert TestInput.from_json(made.input.to_json()) == made.input
    assert made.input.role == "holdout" and made.input.seed == 1


def test_a_column_it_cannot_fill_stops_generation_with_the_reason():
    bad = TableSpec("Db.s.Doc", columns=(ColumnSpec("Body", XML, nullable=False),))
    with pytest.raises(generator.CannotGenerate, match="Db.s.Doc.*Body.*xml"):
        generator.generate(CatalogSlice((bad,)), seed=1, role="visible", accept=positive_quantities)


def test_a_foreign_key_to_a_table_outside_the_slice_stops_generation():
    orphan = TableSpec("Db.s.Orphan", columns=(ColumnSpec("P", INT, nullable=False),),
                       foreign_keys=(ForeignKey(("P",), "Db.s.Missing", ("Id",)),))
    with pytest.raises(generator.CannotGenerate, match="Db.s.Missing"):
        generator.generate(CatalogSlice((orphan,)), seed=1, role="visible", accept=positive_quantities)


def test_money_stays_inside_the_range_of_its_precision():
    small = TableSpec("Db.s.M", columns=(ColumnSpec("Big", MONEY, nullable=False),
                                         ColumnSpec("Small", VType.of("money", precision=10), nullable=False)))
    for seed in range(20):
        made = generator.generate(CatalogSlice((small,)), seed=seed, role="visible", accept=positive_quantities)
        for big, little in made.input.tables["Db.s.M"].rows:
            assert big is not None and little is not None
            assert abs(decimal.Decimal(big)) <= decimal.Decimal("922337203685477.5807")
            assert abs(decimal.Decimal(little)) <= decimal.Decimal("214748.3647")
