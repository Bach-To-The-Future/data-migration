"""The testing module on a DML trigger: the statements it generates for the trigger's table, what the verdict records of
each, and what an input's document holds. The runners are stand-ins at the system boundary. Needs no server."""
import hashlib
import json
import re

import pytest

from migrt.core.ir import VType
from migrt.core.testing import inputs, layers, verdict
from migrt.core.testing.inputs import CatalogSlice, Check, ColumnSpec, ForeignKey, TableSpec
from migrt.core.testing.observation import Column, Observation, ResultSet

from test_reconciliation_verify import (SOURCE_ENVIRONMENT, SOURCE_TYPE, TARGET_ENVIRONMENT, TARGET_TYPE, VERSIONS,
                                        same_type)

INT = VType.of("integer", bits=32, signed=True)


def column(name, **kind):
    return ColumnSpec(name, INT, nullable=False, **kind)


DEPOT = TableSpec("Db.s.Depot", (column("Id"),), keys=(("Id",),))
PARCEL = TableSpec("Db.s.Parcel",
                   (column("Id", identity=(10, 3)), column("DepotId"), column("Qty"), column("Twice", computed=True)),
                   keys=(("Id",),), foreign_keys=(ForeignKey(("DepotId",), "Db.s.Depot", ("Id",)),),
                   checks=(Check("CK_Qty", ("Qty",)),))
LINK = TableSpec("Db.s.Link", (column("A"), column("B")), keys=(("A", "B"),))       # every column is in the key
HEAP = TableSpec("Db.s.Heap", (column("A"),))                                       # no key
PASSING = ["passed", "passed", "not built", "passed", "passed", "not built"]
EVERY = ("insert", "update", "delete")
ROLES = ("visible", "holdout")


class Side:
    """A stand-in runner: the tables stay as loaded, plus one row where `wrong_on` is the statement's (event, rows)."""

    def __init__(self, table, type_, environment, wrong_on=None):
        self.table, self.type_, self.wrong_on = table, type_, wrong_on
        self.where, self.environment, self.observed = "stand-in", environment, []

    def accept(self, table, rows):
        return [{"CK_Qty"} if int(r.get("Qty") or 0) < 0 else set() for r in rows]

    def observe(self, test_input):
        self.observed.append(test_input)
        state = {}
        for name, loaded in test_input.tables.items():
            rows = loaded.rows
            dml = test_input.dml
            if name == self.table and dml is not None and (dml.event, len(dml.rows)) == self.wrong_on:
                rows = (*rows, ("0",) * len(loaded.columns))
            state[name] = ResultSet(tuple(Column(c, self.type_) for c in loaded.columns), rows)
        return Observation(after_state=state)

    def close(self):
        pass


def run(table, events, wrong_on=None, seeds="Db.s.tr"):
    source = Side(table.identity, SOURCE_TYPE, SOURCE_ENVIRONMENT)
    target = Side(table.identity, TARGET_TYPE, TARGET_ENVIRONMENT, wrong_on)
    tables = (DEPOT, table) if table.foreign_keys else (table,)
    subject = layers.Subject("Db.s.tr", "snapshot-1", True, (), (), None, CatalogSlice(tables),
                             trigger=inputs.TriggerSpec(table.identity, events))
    found = layers.verify(subject, open_source=lambda: source, open_target=lambda: target, same_type=same_type,
                          seeds=layers.seeds_for(seeds), catalogue_versions=VERSIONS)
    return found, source, target


def statements(side):
    return [t for t in side.observed if t.role in ROLES]


def covered(v, role):
    return {(i["event"], i["rows"]) for i in v.inputs if i["role"] == role}


def every(events):
    return {(event, rows) for event in events for rows in (0, 1, 5)}


@pytest.mark.parametrize("events", [EVERY, ("delete",), ("update",), ("insert", "delete")], ids="-".join)
def test_c3_every_event_of_the_trigger_runs_with_0_1_and_5_rows_in_each_role_and_no_other_event(events):
    v, source, target = run(PARCEL, events)
    assert [layer.status for layer in v.layers] == PASSING and v.outcome == verdict.NOT_RECONCILED, v.to_json()
    assert covered(v, "visible") == every(events) and covered(v, "holdout") == every(events), v.inputs
    ran = statements(source)
    assert [t.to_json() for t in statements(target)] == [t.to_json() for t in ran]
    assert len(ran) == len(v.inputs)
    for entry, test_input in zip(v.inputs, ran):
        assert set(entry) == {"seed", "role", "sha256", "event", "rows"}
        assert entry["seed"] == test_input.seed and entry["seed"] in v.seeds[entry["role"]]
        assert entry["sha256"] == hashlib.sha256(test_input.to_json().encode("utf-8")).hexdigest()
        dml = test_input.dml
        assert dml is not None
        assert (dml.table, dml.event, len(dml.rows)) == (PARCEL.identity, entry["event"], entry["rows"])
        loaded = test_input.tables[PARCEL.identity]
        ids = {r[loaded.columns.index("Id")] for r in loaded.rows}
        depots = {r[0] for r in test_input.tables[DEPOT.identity].rows}
        if dml.event == "delete":
            assert dml.columns == ()
        if not dml.rows:
            continue
        assert all(len(r) == len(dml.key) + len(dml.columns) for r in dml.rows)
        if dml.event == "insert":
            assert dml.key == () and sorted(dml.columns) == ["DepotId", "Qty"]      # not identity, not computed
            for row in dml.rows:
                values = dict(zip(dml.columns, row))
                assert values["DepotId"] in depots and int(values["Qty"]) >= 0      # foreign key and check met
        else:
            assert dml.key == ("Id",)
            assert dml.columns == (("Qty",) if dml.event == "update" else ())       # not key, identity, computed or FK
            keys = [r[0] for r in dml.rows]
            assert len(set(keys)) == len(keys) and set(keys) <= ids


@pytest.mark.parametrize("table, run_events, left_out", [
    (LINK, ("insert", "delete"), ("update",)),
    (HEAP, ("insert",), ("update", "delete")),
], ids=["nothing-to-update", "no-key"])
def test_c3_an_event_the_table_gives_no_statement_for_is_left_out_with_a_note(table, run_events, left_out):
    v, _, _ = run(table, EVERY)
    assert covered(v, "visible") == every(run_events) and covered(v, "holdout") == every(run_events), v.inputs
    for event in left_out:
        assert any(event in text and table.identity.lower() in text
                   for text in (json.dumps(n).lower() for n in v.notes)), v.notes


@pytest.mark.parametrize("event, rows", [("insert", 1), ("update", 5), ("delete", 0)])
def test_c4_a_difference_fails_naming_the_table_the_event_and_the_row_count(event, rows):
    v, _, _ = run(PARCEL, EVERY, wrong_on=(event, rows))
    assert v.outcome == verdict.FAILED and v.layers[3].status == "failed" and v.evidence is not None, v.to_json()
    assert {d["where"] for d in v.evidence["differences"]} == {PARCEL.identity}
    assert (v.inputs[-1]["event"], v.inputs[-1]["rows"]) == (event, rows), v.inputs
    text = v.reason.replace(str(v.inputs[-1]["seed"]), "").lower()
    count = r"(?<!\d)0(?!\d)|\bno rows?\b|\bzero\b" if rows == 0 else rf"(?<!\d){rows}(?!\d)"
    assert event in text and "row" in text and re.search(count, text), v.reason


def test_c5_the_same_seeds_give_byte_identical_inputs_and_the_same_verdict():
    first, source, _ = run(PARCEL, EVERY)
    again, repeated, _ = run(PARCEL, EVERY)
    other, _, _ = run(PARCEL, EVERY, seeds="Db.s.trOther")
    assert [t.to_json() for t in repeated.observed] == [t.to_json() for t in source.observed]
    assert again.to_json() == first.to_json()
    assert [i["sha256"] for i in other.inputs] != [i["sha256"] for i in first.inputs]


def test_c5_an_input_without_a_statement_has_the_document_it_had():
    """Views and procedures: no new key."""
    made = inputs.TestInput(3, "visible", {"Db.s.T": inputs.TableRows(("Id",), (("1",),))}, {"@a": None})
    assert made.to_json() == ('{"seed": 3, "role": "visible", "arguments": {"@a": null}, '
                              '"tables": [{"table": "Db.s.T", "columns": ["Id"], "rows": [["1"]]}]}')


def test_c5_a_statement_is_in_the_inputs_document_under_dml_and_reads_back():
    dml = inputs.Dml("Db.s.T", "update", ("Qty",), ("Id",), (("1", "7"), ("2", None)))
    made = inputs.TestInput(3, "visible", {}, dml=dml)
    assert json.loads(made.to_json())["dml"] == {"table": "Db.s.T", "event": "update", "columns": ["Qty"],
                                                 "key": ["Id"], "rows": [["1", "7"], ["2", None]]}
    assert inputs.TestInput.from_json(made.to_json()) == made


# ---------------------------------------------------------------- what a statement must not do

PARENT = TableSpec("Db.s.Parent", (column("Id"), column("V")), keys=(("Id",),))
CHILD = TableSpec("Db.s.Child", (column("Id"), column("ParentId")), keys=(("Id",),),
                  foreign_keys=(ForeignKey(("ParentId",), "Db.s.Parent", ("Id",)),))


def test_a_delete_takes_rows_no_other_row_refers_to_so_the_trigger_runs():
    """A delete of a row that is referred to fails before the trigger, on both sides, and the two would agree."""
    source, target = Side(PARENT.identity, SOURCE_TYPE, SOURCE_ENVIRONMENT), Side(PARENT.identity, TARGET_TYPE,
                                                                                  TARGET_ENVIRONMENT)
    subject = layers.Subject("Db.s.tr", "snapshot-1", True, (), (), None, CatalogSlice((PARENT, CHILD)),
                             trigger=inputs.TriggerSpec(PARENT.identity, ("delete",)))
    v = layers.verify(subject, open_source=lambda: source, open_target=lambda: target, same_type=same_type,
                      seeds=layers.seeds_for("Db.s.tr"), catalogue_versions=VERSIONS)
    assert covered(v, "visible") == every(("delete",)) and covered(v, "holdout") == every(("delete",)), v.inputs
    for test_input in statements(source):
        dml = test_input.dml
        assert dml is not None
        loaded = test_input.tables[CHILD.identity]
        referred = {r[loaded.columns.index("ParentId")] for r in loaded.rows}
        assert not {r[0] for r in dml.rows} & referred, dml
    assert any("foreign key" in n["text"] and PARENT.identity in n["text"] for n in v.notes), v.notes


def test_an_update_is_left_out_where_no_key_of_not_null_columns_tells_rows_apart():
    """The support library cannot update such a table's rows for a trigger: that is manual work, not a difference."""
    table = TableSpec("Db.s.Loose", (ColumnSpec("Code", INT, nullable=True), column("N")), keys=(("Code",),))
    v, _, _ = run(table, EVERY)
    assert covered(v, "visible") == every(("insert", "delete")), v.inputs
    assert any("update" in n["text"] and table.identity in n["text"] for n in v.notes), v.notes


def test_the_row_counts_of_a_triggers_statements_are_part_of_the_test_definition():
    v, _, _ = run(PARCEL, ("insert",))
    assert v.definition["affected_rows"] == [0, 1, 5]


def test_the_notes_of_a_trigger_read_as_sentences():
    v, _, _ = run(LINK, EVERY)
    assert any("an update" in n["text"] for n in v.notes), v.notes
    v, _, _ = run(HEAP, EVERY)
    assert any("a delete" in n["text"] for n in v.notes), v.notes
    assert not any("an delete" in n["text"] for n in v.notes), v.notes
