"""The blind generator fills a required (NOT NULL) reference of a table to itself, and names exactly the tables of a
cycle it cannot fill. Needs no server."""
import pytest

from migrt.core.ir import VType
from migrt.core.testing import generator
from migrt.core.testing.inputs import CatalogSlice, Check, ColumnSpec, ForeignKey, TableSpec

INT = VType.of("integer", bits=32, signed=True)


def text(length):
    return VType.of("string", length=length, unit="utf16_units", fixed=False,
                    collation="SQL_Latin1_General_CP1_CI_AS", origin="column")


def column(name, type_=INT, nullable=False, **more):
    return ColumnSpec(name, type_, nullable=nullable, **more)


def accept_all(table, rows):
    return [set() for _ in rows]


def refuse_lowercase_tags(table, rows):
    """A stand-in for a check that redrawing Qty cannot satisfy: the rows it names are left out."""
    return [{"CK_Qty"} if "Tag" in row and row["Tag"].islower() else set() for row in rows]


IDENTITY = TableSpec(
    "Db.s.Staff",
    columns=(column("Id", identity=(7, 3)), column("BossId"), column("MentorId"), column("Tag", text(1)),
             column("Qty")),
    keys=(("Id",),),
    foreign_keys=(ForeignKey(("BossId",), "Db.s.Staff", ("Id",)), ForeignKey(("MentorId",), "Db.s.Staff", ("Id",))),
    checks=(Check("CK_Qty", ("Qty",)),),
)
DRAWN_KEY = TableSpec(
    "Db.s.Folder",
    columns=(column("No"), column("InNo"), column("Tag", text(1)), column("Qty")),
    keys=(("No",),),
    foreign_keys=(ForeignKey(("InNo",), "Db.s.Folder", ("No",)),),
    checks=(Check("CK_Qty", ("Qty",)),),
)
TEXT_KEY = TableSpec(
    "Db.s.Region",
    columns=(column("Code", text(12)), column("PartOf", text(12))),
    keys=(("Code",),),
    foreign_keys=(ForeignKey(("PartOf",), "Db.s.Region", ("Code",)),),
)
COMPOSITE = TableSpec(
    "Db.s.Seat",
    columns=(column("Hall"), column("No"), column("NextTo")),
    keys=(("Hall", "No"),),
    foreign_keys=(ForeignKey(("Hall", "NextTo"), "Db.s.Seat", ("Hall", "No")),),
)


def rows_of(made, table) -> list[dict]:
    t = made.input.tables[table]
    return [dict(zip(t.columns, row)) for row in t.rows]


def assert_refers_back(rows, key, reference):
    """Row 1 refers to itself, and every row to itself or to a row loaded before it."""
    assert tuple(rows[0][c] for c in reference) == tuple(rows[0][c] for c in key)
    loaded = set()
    for i, row in enumerate(rows):
        loaded.add(tuple(row[c] for c in key))
        assert tuple(row[c] for c in reference) in loaded, f"row {i + 1} refers to no row at or before it: {row}"


@pytest.mark.parametrize("table, key, references", [
    (IDENTITY, ("Id",), [("BossId",), ("MentorId",)]),
    (DRAWN_KEY, ("No",), [("InNo",)]),
    (TEXT_KEY, ("Code",), [("PartOf",)]),
    (COMPOSITE, ("Hall", "No"), [("Hall", "NextTo")]),
], ids=["identity-two-references", "drawn-integer-key", "string-key", "composite-key-sharing-a-column"])
def test_c1_a_required_reference_to_the_same_table_is_filled_with_rows_at_or_before_it(table, key, references):
    for seed in range(12):
        made = generator.generate(CatalogSlice((table,)), seed=seed, role="visible", accept=accept_all)
        rows = rows_of(made, table.identity)
        assert len(rows) == 50
        assert all(v is not None for row in rows for v in row.values())
        assert len({tuple(row[c] for c in key) for row in rows}) == 50
        for reference in references:
            assert_refers_back(rows, key, reference)
            assert len({tuple(row[c] for c in reference) for row in rows}) > 1, "every row has the same parent"
        assert not [n for n in made.notes if "always NULL" in n["text"]]
        if table is IDENTITY:
            assert [int(r["Id"]) for r in rows] == [7 + 3 * i for i in range(50)]


@pytest.mark.parametrize("table, key, references", [
    (IDENTITY, ("Id",), [("BossId",), ("MentorId",)]),
    (DRAWN_KEY, ("No",), [("InNo",)]),
], ids=["identity", "drawn-integer-key"])
def test_c1_rows_left_out_by_a_check_leave_no_reference_behind(table, key, references):
    short = 0
    for seed in range(20):
        made = generator.generate(CatalogSlice((table,)), seed=seed, role="visible", accept=refuse_lowercase_tags)
        rows = rows_of(made, table.identity)
        assert rows and not any(refuse_lowercase_tags(table.identity, rows))
        short += len(rows) < 50
        assert len({tuple(row[c] for c in key) for row in rows}) == len(rows)
        for reference in references:
            assert_refers_back(rows, key, reference)
        if table is IDENTITY:
            assert [int(r["Id"]) for r in rows] == [7 + 3 * i for i in range(len(rows))]
    assert short, "no row was left out, so the case was not exercised"


def test_c1_a_referencing_table_and_a_single_row_are_filled():
    child = TableSpec("Db.s.Badge", columns=(column("Owner"),),
                      foreign_keys=(ForeignKey(("Owner",), "Db.s.Region2", ("Id",)),))
    parent = TableSpec("Db.s.Region2", columns=(column("Id", identity=(1, 1)), column("Up")), keys=(("Id",),),
                       foreign_keys=(ForeignKey(("Up",), "Db.s.Region2", ("Id",)),))
    made = generator.generate(CatalogSlice((child, parent)), seed=4, role="holdout", accept=accept_all)
    assert list(made.input.tables) == ["Db.s.Region2", "Db.s.Badge"]
    ids = {r["Id"] for r in rows_of(made, "Db.s.Region2")}
    assert {r["Owner"] for r in rows_of(made, "Db.s.Badge")} <= ids
    one = generator.generate(CatalogSlice((parent,)), seed=4, role="visible", accept=accept_all, rows=1)
    assert rows_of(one, "Db.s.Region2") == [{"Id": "1", "Up": "1"}]


def test_c1_the_same_seed_gives_the_same_rows_under_the_new_generator_version():
    def made(seed):
        return generator.generate(CatalogSlice((IDENTITY, TEXT_KEY)), seed=seed, role="visible",
                                  accept=refuse_lowercase_tags).input.to_json()

    assert made(31) == made(31) and made(31) != made(32)
    assert generator.VERSION == "minimal-2"


def test_c1_a_nullable_reference_to_the_same_table_stays_null_and_is_noted():
    table = TableSpec("Db.s.Node", columns=(column("Id"), column("Up", nullable=True)), keys=(("Id",),),
                      foreign_keys=(ForeignKey(("Up",), "Db.s.Node", ("Id",)),))
    made = generator.generate(CatalogSlice((table,)), seed=9, role="visible", accept=accept_all)
    assert [r["Up"] for r in rows_of(made, "Db.s.Node")] == [None] * 50
    assert [n for n in made.notes if n["table"] == "Db.s.Node" and "Up" in n["text"]]


def referencing(edges: dict[str, list[str]]) -> CatalogSlice:
    """Tables named by `edges`, each with a required foreign key to every table it lists."""
    tables = []
    for table, parents in edges.items():
        names = [f"To{p}" for p in parents]
        tables.append(TableSpec(f"Db.s.{table}", columns=(column("Id"), *(column(n) for n in names)), keys=(("Id",),),
                                foreign_keys=tuple(ForeignKey((n,), f"Db.s.{p}", ("Id",))
                                                   for n, p in zip(names, parents))))
    return CatalogSlice(tuple(tables))


@pytest.mark.parametrize("edges, cycle", [
    ({"Alpha": ["Bravo"], "Bravo": ["Alpha"], "Charlie": ["Alpha"], "Delta": ["Charlie"]}, {"Alpha", "Bravo"}),
    ({"Echo": ["Foxtrot", "Hotel"], "Foxtrot": ["Golf"], "Golf": ["Echo"], "Hotel": [], "India": ["Golf"]},
     {"Echo", "Foxtrot", "Golf"}),
    ({"Lima": ["Kilo", "Lima"], "Juliett": ["Kilo", "Juliett"], "Kilo": ["Juliett"], "Mike": ["Lima"]},
     {"Juliett", "Kilo"}),
    ({"Oscar": ["Papa"], "Papa": ["Quebec"], "Quebec": ["Romeo"], "Romeo": ["Oscar"], "November": ["Oscar", "Romeo"]},
     {"Oscar", "Papa", "Quebec", "Romeo"}),
], ids=["two-with-dependants", "three-with-a-parent-and-a-dependant", "with-self-references", "four"])
def test_c2_a_cycle_is_refused_naming_exactly_its_tables(edges, cycle):
    with pytest.raises(generator.CannotGenerate) as refused:
        generator.generate(referencing(edges), seed=1, role="visible", accept=accept_all)
    assert {t for t in edges if f"Db.s.{t}" in str(refused.value)} == cycle


def test_c2_a_table_between_two_cycles_is_not_named():
    edges = {"Sierra": ["Tango"], "Tango": ["Sierra"], "Uniform": ["Sierra"], "Victor": ["Whiskey", "Uniform"],
             "Whiskey": ["Victor"]}
    with pytest.raises(generator.CannotGenerate) as refused:
        generator.generate(referencing(edges), seed=1, role="visible", accept=accept_all)
    named = {t for t in edges if f"Db.s.{t}" in str(refused.value)}
    assert "Uniform" not in named
    assert {"Sierra", "Tango"} <= named or {"Victor", "Whiskey"} <= named
