"""Reconciliation of a procedure that writes tables: the after-state of every table its writes change is compared, the
delivered project carries the descriptions its writes need, and what cannot be described is said to be waited for."""
import dataclasses
import importlib.util
import json
import os
import re
import shutil

import pytest

import procedure_reconciliation_helpers as helpers
from conftest import RUN
from test_reconciliation_procedures import PASSING, statuses, verify_broken, verify_project

pytestmark = pytest.mark.slow

DESCRIPTIONS = "generated/table_descriptions.py"
ONLY_THE_ERROR = "only the error was compared"


@pytest.fixture(scope="module")
def engagement():
    from migrt import engine

    made = engine.Engagement(name=f"test_{RUN}_writes", control_server_dsn=os.environ["MIGRT_CONTROL_DSN"])
    try:
        yield made
    finally:
        engine.delete_engagement_data(made)


@pytest.fixture(scope="module")
def reconciled(engagement, tmp_path_factory):
    """Each procedure reconciled once: the result, and the subject the engine handed the testing module."""
    from migrt import engine
    from migrt.core.testing import layers

    verify, found, subjects = layers.verify, {}, []

    def recording(subject, **kwargs):
        subjects.append(subject)
        return verify(subject, **kwargs)

    def reconcile(procedure):
        if procedure not in found:
            # s.uspDeletes writes a table with an enabled trigger, which would block it: tell it the trigger is
            # "Reconciled" (a trigger gets no verdict of its own, so it is made from another on the same snapshot).
            told = {}
            if procedure == "uspDeletes":
                told["dependencies"] = (dataclasses.replace(
                    reconcile("uspUpdates")[0].verdict, artefact=helpers.name("trAudit"), outcome="Reconciled"),)
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(layers, "verify", recording)
                result = engine.reconcile(engagement, helpers.source(), helpers.name(procedure),
                                          tmp_path_factory.mktemp(procedure) / "out", helpers.sandbox(), **told)
            found[procedure] = result, subjects[-1]
        return found[procedure]

    with helpers.scratch():
        yield reconcile


def target(table):
    return f"`{helpers.DATABASE}`.`s`.`{table}`"


def descriptions(result):
    """TABLES of the delivered project, by target name."""
    spec = importlib.util.spec_from_file_location("delivered_table_descriptions", result.project / DESCRIPTIONS)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    by_target = {t.target: t for t in module.TABLES}
    assert len(by_target) == len(module.TABLES)
    return by_target


def broken(reconciled, engagement, tmp_path, procedure, old, new):
    """The evidence of the layer 4 failure of a copy with `old` replaced by `new` in the generated procedure."""
    result, subject = reconciled(procedure)
    return failed_at_layer_4(verify_broken(
        result, engagement, tmp_path, helpers.name(procedure),
        f"generated/{helpers.DATABASE}/s/procedures/{procedure}.py", old, new, subject))


def failed_at_layer_4(v):
    assert statuses(v)[:4] == [(1, "passed"), (2, "passed"), (3, "not built"), (4, "failed")], v.to_json()
    assert v.outcome == "Failed" and v.evidence is not None
    return v.evidence["differences"]


def names(*tables):
    return {helpers.name(t) for t in tables}


# ---------------------------------------------------------------------------- 1: writes are reconciled

def test_c1_a_procedure_that_inserts_updates_and_deletes_passes_every_layer_that_is_built(reconciled):
    result, _ = reconciled("uspStock")
    v = result.verdict
    assert statuses(v) == PASSING, v.to_json()
    assert v.outcome == "Not reconciled" and len(v.inputs) == 8
    assert {t.identity for t in result.target_tables} == names("Shelf", "Box")


def test_c1_a_verdict_of_writes_names_what_is_not_checked_about_them(reconciled):
    notes = {tuple(n.get("waits_for", ())): [] for n in reconciled("uspStock")[0].verdict.notes}
    for n in reconciled("uspStock")[0].verdict.notes:
        notes[tuple(n.get("waits_for", ()))].append(n["text"])
    assert any("break a constraint" in text for text in notes.get(("#53",), [])), notes
    assert any("identity counters" in text for text in notes.get(("#54",), [])), notes


def test_c1_the_verdict_run_again_is_identical(reconciled, engagement, tmp_path):
    from migrt import engine

    result, _ = reconciled("uspStock")
    assert statuses(result.verdict) == PASSING, result.verdict.to_json()
    again = engine.rerun(engagement, result.verdict_path, tmp_path / "again", helpers.sandbox())
    assert again.verdict.to_json() == result.verdict.to_json()


def test_c1_the_delivered_project_describes_the_tables_it_writes(reconciled):
    result, _ = reconciled("uspStock")
    found = descriptions(result)
    assert set(found) == {target("Shelf"), target("Box")}
    shelf, box = found[target("Shelf")], found[target("Box")]
    assert [(c.name, c.type, c.nullable, c.identity) for c in shelf.columns] == [
        ("ShelfNo", "int", False, (100, 5)), ("Label", "string", False, None), ("Room", "int", False, None)]
    assert [(c.name, c.type, c.nullable, c.identity) for c in box.columns] == [
        ("BoxId", "int", False, (1, 1)), ("ShelfNo", "int", True, None), ("Title", "string", True, None),
        ("Amount", "int", False, None)]
    assert [(t.column(c).collation or t.collation) for t, c in ((shelf, "Label"), (box, "Title"))] == [
        "SQL_Latin1_General_CP1_CI_AS", "Latin1_General_CS_AS"]
    assert [(u.name, u.columns, u.primary) for u in shelf.uniques] == [("PK_Shelf", ("ShelfNo",), True)]
    assert [(u.name, u.columns, u.primary) for u in box.uniques] == [("PK_Box", ("BoxId",), True)]
    assert shelf.foreign_keys == ()
    assert [(k.name, k.columns, k.references, k.ref_columns, k.on_delete, k.on_update) for k in box.foreign_keys] == [
        ("FK_Box_Shelf", ("ShelfNo",), target("Shelf"), ("ShelfNo",), "NO ACTION", "NO ACTION")]
    assert [(t.database, t.schema, t.name) for t in (shelf, box)] == [
        (helpers.DATABASE, "s", "Shelf"), (helpers.DATABASE, "s", "Box")]


def test_c1_the_projects_readme_says_to_open_the_session_state_with_the_descriptions(reconciled):
    text = (reconciled("uspStock")[0].project / "README.md").read_text(encoding="utf-8")
    assert "tables=TABLES" in text and "table_descriptions" in text


class Emptied:
    """A runner given no rows for the inputs of `seeds`, and every row of the others."""

    def __init__(self, wrapped, seeds, seen):
        self.wrapped, self.seeds, self.seen = wrapped, seeds, seen
        self.where, self.environment, self.close = wrapped.where, wrapped.environment, wrapped.close
        self.accept = getattr(wrapped, "accept", None)

    def observe(self, test_input):
        from migrt.core.testing.inputs import TableRows, TestInput

        if test_input.seed not in self.seeds:
            return self.wrapped.observe(test_input)
        found = self.wrapped.observe(TestInput(test_input.seed, test_input.role, {
            t: TableRows(rows.columns, ()) for t, rows in test_input.tables.items()}))
        self.seen.append(found)
        return found


def test_c1_an_empty_table_starts_at_its_seed_whatever_the_input_before_it_held(reconciled, engagement):
    """Loaded and empty inputs alternate, so a counter kept from one to the next shows in either direction."""
    result, subject = reconciled("uspStock")
    empty, seen = {result.seeds.visible[1], result.seeds.visible[3], result.seeds.holdout[1]}, []
    v = verify_project(result, engagement, result.project, helpers.name("uspStock"), subject,
                       wrap=lambda runner: Emptied(runner, empty, seen))
    assert statuses(v) == PASSING, v.to_json()
    assert len(seen) == 6                                           # three inputs on each side
    for observation in seen:
        assert sorted(observation.after_state[helpers.name("Shelf")].rows) == [
            ("100", "north", "-31"), ("105", "south", "-47")]


# ---------------------------------------------------------------------------- 2: broken copies fail

@pytest.mark.parametrize("old, new, table", [
    ("F.lit(777)", "F.lit(778)", "Box"),
    ("negate(47,", "negate(48,", "Shelf"),
    ('F.col("Amount") > F.lit(555)', 'F.col("Amount") <= F.lit(555)', "Box"),
    ('F.col("Amount") < (-F.lit(222))', 'F.col("Amount") > (-F.lit(222))', "Box"),
], ids=["value-updated", "value-inserted", "update-condition", "delete-condition"])
def test_c2_a_broken_write_fails_layer_4_naming_the_table_written(reconciled, engagement, tmp_path, old, new, table):
    differences = broken(reconciled, engagement, tmp_path, "uspStock", old, new)
    assert differences and {d["where"] for d in differences} == names(table), differences


# ---------------------------------------------------------------------------- 3: referencing tables

@pytest.mark.parametrize("procedure, tables", [
    ("uspPrune", ("Plant", "Branch", "Leaf", "Sign")),      # Leaf only through the cascade to Branch
    ("uspRegrade", ("Grade", "Pupil")),
])
def test_c3_referential_actions_are_reproduced_on_the_tables_that_reference_the_written_one(reconciled, procedure, tables):
    result, _ = reconciled(procedure)
    assert statuses(result.verdict) == PASSING, result.verdict.to_json()
    assert {t.identity for t in result.target_tables} == names(*tables)
    assert set(descriptions(result)) == {target(t) for t in tables}


NO_FOREIGN_KEYS = "[dataclasses.replace(t, foreign_keys=()) for t in TABLES]"
WIDER_IDENTITY = """[dataclasses.replace(t, columns=tuple(
    dataclasses.replace(c, identity=(100, 6)) if c.name == "ShelfNo" and c.identity else c for c in t.columns))
    for t in TABLES]"""


@pytest.mark.parametrize("procedure, tables, tampered", [
    pytest.param("uspPrune", ("Branch", "Leaf", "Sign"), NO_FOREIGN_KEYS, id="c3-on-delete"),
    pytest.param("uspRegrade", ("Pupil",), NO_FOREIGN_KEYS, id="c3-on-update"),
    pytest.param("uspStock", ("Shelf",), WIDER_IDENTITY, id="c1-identity-values"),
])
def test_c3_c1_what_only_the_descriptions_decide_is_compared(reconciled, engagement, tmp_path, procedure, tables, tampered):
    """Without the actions, or with another increment, only the after-state of these tables can differ."""
    result, subject = reconciled(procedure)
    project = tmp_path / "project"
    shutil.copytree(result.project, project)
    with open(project / DESCRIPTIONS, "a", encoding="utf-8") as file:
        file.write(f"\n\nimport dataclasses\n\nTABLES = {tampered}\n")
    differences = failed_at_layer_4(verify_project(result, engagement, project, helpers.name(procedure), subject))
    assert {d["where"] for d in differences} == names(*tables), differences


# ---------------------------------------------------------------------------- 1: a parent only a check reads

def test_c1_a_parent_that_only_a_foreign_key_check_reads_is_held_and_described(reconciled):
    result, _ = reconciled("uspLoose")
    assert statuses(result.verdict) == PASSING, result.verdict.to_json()
    assert {t.identity for t in result.target_tables} == names("Box", "Shelf")
    assert set(descriptions(result)) == {target("Box"), target("Shelf")}


def test_c2_a_write_to_a_parent_that_only_a_foreign_key_check_reads_fails_naming_it(reconciled, engagement, tmp_path):
    differences = broken(reconciled, engagement, tmp_path, "uspLoose", "return ss.result(",
                         f'spark.sql("UPDATE {target("Shelf")} SET Room = Room - 1")\n        return ss.result(')
    assert differences and {d["where"] for d in differences} == names("Shelf"), differences


# ---------------------------------------------------------------------------- 4: what cannot be described

@pytest.mark.parametrize("procedure, named, left_out, described", [
    ("uspChecked", "Checked", (), ()),
    ("uspDeletes", "Audit", (), ()),            # a trigger
    ("uspUpdates", "Item", (), ()),             # a column default
    ("uspComputed", "Calc", (), ()),
    ("uspVersioned", "Versioned", (), ()),
    ("uspFiltered", "Filtered", (), ()),
    # A cascade reaches the table with the check: its parents, all the way up, are left out with it.
    ("uspDropOwners", "Owned", ("Owner",), ()),
    ("uspUproot", "Tip", ("Root", "Middle"), ()),
    ("uspAddPart", "Calc", (), ("Part",)),      # a foreign key check reads the table with the computed column
])
def test_c4_a_write_that_needs_a_table_that_cannot_be_described_waits(reconciled, procedure, named, left_out, described):
    result, _ = reconciled(procedure)
    v = result.verdict
    assert v.outcome == "Not reconciled", v.to_json()
    waiting = [n["text"] for n in v.notes if n.get("waits_for") == ["#122"]]
    assert any(f"s.{named}" in text for text in waiting), v.notes
    assert "#" not in v.reason and not any("#" in n["text"] for n in v.notes)
    assert not any(layer.status == "failed" for layer in v.layers)
    assert statuses(v)[3:5] != [(4, "passed"), (5, "passed")]
    assert not {target(t) for t in (named, *left_out)} & set(descriptions(result))
    assert {target(t) for t in described} <= set(descriptions(result))


def test_c4_a_disabled_check_or_trigger_or_an_unneeded_table_does_not_stop_it(reconciled):
    """s.Quiet's check and trigger are disabled; an INSERT into s.Owner never reads s.Owned, which has an enabled check."""
    result, _ = reconciled("uspQuiet")
    assert statuses(result.verdict) == PASSING, result.verdict.to_json()
    assert set(descriptions(result)) == {target("Owner"), target("Quiet")}
    quiet = descriptions(result)[target("Quiet")]
    assert quiet.checks == () and [t for t in quiet.triggers if t.enabled] == []
    assert sorted((u.columns, u.primary) for u in quiet.uniques) == [(("Code",), False), (("Id",), True)]


# ---------------------------------------------------------------------------- 6: temporal and IGNORE_DUP_KEY tables

@pytest.fixture(scope="module")
def replayed(engagement, tmp_path_factory):
    """Each procedure reconciled once from data-definition files alone, one batch to a file."""
    from migrt import engine

    files, found = tmp_path_factory.mktemp("definitions"), {}
    for i, batch in enumerate(["CREATE SCHEMA s", *helpers.UNREPRODUCED]):
        (files / f"{i:02d}.sql").write_text(batch + "\n", encoding="utf-8")
    settings = engine.FolderSettings({helpers.DATABASE: "SQL_Latin1_General_CP1_CI_AS"}, "UTC", "2022",
                                     {helpers.DATABASE: 160}, "us_english")

    def reconcile(procedure):
        if procedure not in found:
            found[procedure] = engine.reconcile(
                engagement, None, helpers.name(procedure), tmp_path_factory.mktemp(procedure) / "out",
                helpers.sandbox(), folders=[engine.Folder(files, helpers.DATABASE)], settings=settings)
        return found[procedure]

    return reconcile


@pytest.fixture(params=["server", "files"])
def from_either(request):
    if request.param == "files":
        return request.getfixturevalue("replayed")
    reconcile = request.getfixturevalue("reconciled")
    return lambda procedure: reconcile(procedure)[0]


@pytest.mark.parametrize("procedure, named, left_out, described", [
    ("uspPrice", "Price", (), ()),                  # temporal from its CREATE TABLE
    ("uspRate", "Rate", (), ()),                    # temporal by a later ALTER TABLE
    ("uspQuote", "Price", (), ("Quote",)),          # a foreign key check reads the temporal table
    ("uspDupKey", "DupKey", (), ()),                # IGNORE_DUP_KEY on the primary key
    ("uspDupUnique", "DupUnique", (), ()),          # on a unique constraint
    ("uspStub", "Stub", ("Ticket",), ()),           # on a unique index, of a table a cascade reaches
])
def test_c6_a_write_that_needs_a_table_neither_sandbox_reproduces_waits(from_either, procedure, named, left_out, described):
    result = from_either(procedure)
    v = result.verdict
    assert v.outcome == "Not reconciled", v.to_json()
    waiting = [n["text"] for n in v.notes if n.get("waits_for") == ["#272"]]
    assert any(f"s.{named}" in text for text in waiting), v.notes
    assert "#" not in v.reason and not any("#" in n["text"] for n in v.notes)
    assert not any(layer.status == "failed" for layer in v.layers)
    assert statuses(v)[3:5] != [(4, "passed"), (5, "passed")]
    assert not {target(t) for t in (named, *left_out)} & set(descriptions(result))
    assert {target(t) for t in described} <= set(descriptions(result))


def test_c6_a_table_with_neither_in_the_same_database_is_unaffected(from_either):
    """s.Plain says IGNORE_DUP_KEY = OFF, on its key and on a unique index."""
    result = from_either("uspPlain")
    assert statuses(result.verdict) == PASSING, result.verdict.to_json()
    assert not any(n.get("waits_for") == ["#272"] for n in result.verdict.notes)
    assert set(descriptions(result)) == {target("Plain")}


# ---------------------------------------------------------------------------- 5: errors (ADR 0004)

@pytest.mark.parametrize("procedure, only_the_error", [
    ("uspTwice", True),             # 2627, on empty tables too; the original goes on to write and to select
    ("uspOrphan", True),            # 547, only where there are rows
    ("uspTwiceAborts", False),      # SET XACT_ABORT ON
    ("uspTwiceTried", False),       # a TRY, whose CATCH writes and raises the error again
])
def test_c5_an_error_of_the_original_is_compared_alone_only_where_the_original_would_have_gone_on(
        reconciled, procedure, only_the_error):
    v = reconciled(procedure)[0].verdict
    assert statuses(v) == PASSING, v.to_json()
    assert any(ONLY_THE_ERROR in n["text"] for n in v.notes) is only_the_error, v.notes
    unchecked = v.reason[v.reason.index("Not checked"):]
    assert ("after an error the original carried on from" in unchecked) is only_the_error, v.reason


def test_c5_where_only_the_error_is_compared_another_error_fails(reconciled, engagement, tmp_path):
    differences = broken(reconciled, engagement, tmp_path, "uspOrphan",
                         'F.lit(1).alias("(column 3)")', 'F.lit(None).cast("int").alias("(column 3)")')
    assert [d["what"] for d in differences] == ["error"] and "515" in differences[0]["text"], differences


@pytest.mark.parametrize("procedure", ["uspTwiceAborts", "uspTwiceTried"])
def test_c5_in_the_other_procedures_the_after_state_is_compared_after_an_error_too(
        reconciled, engagement, tmp_path, procedure):
    differences = broken(reconciled, engagement, tmp_path, procedure, "F.lit(333)", "F.lit(334)")
    assert differences and {d["where"] for d in differences} == names("Tag"), differences


@pytest.mark.parametrize("procedure, carried_on, ended", [
    ("uspTwice", {515, 547, 2601, 2627, 8115, 8134}, {207, 208, 241, 245, 8102, 8114}),
    ("uspRaises", {2627, 50000}, {208, 245}),
    ("uspThrows", {2627}, {208, 245, 50000}),       # 50000 comes from its THROW, which ends the batch
    ("uspRaisesThrows", {2627}, {50000}),           # either may give 50000, so what the run left is compared
    ("uspRaisesThrowsOwn", {50000}, {245}),         # the THROW gives 51000: 50000 is the RAISERROR's
])
def test_c5_the_engine_works_out_the_errors_the_original_carries_on_from(reconciled, procedure, carried_on, ended):
    _, subject = reconciled(procedure)
    assert carried_on <= subject.carries_on and not ended & subject.carries_on, subject.carries_on


@pytest.mark.parametrize("procedure", ["uspTwiceAborts", "uspTwiceTried"])
def test_c5_a_procedure_that_handles_errors_carries_on_from_none(reconciled, procedure):
    assert reconciled(procedure)[1].carries_on == frozenset()


COMPLETED = """
from migrt_spark import TsqlError
from pyspark.sql import functions as F


def {procedure}(ss) -> object:
    with ss.scope("s.{procedure}", procedure_call=True):
        ss.update("{table}", set={{"Weight": F.lit({value})}}, where=F.col("Weight") > F.lit(0))
        raise TsqlError({number}, 16, 1, "stop", ends="batch")
"""


@pytest.mark.parametrize("procedure, number", [("uspThrows", 50000), ("uspConverts", 245)])
def test_c5_a_wrong_write_before_an_error_that_ended_the_original_fails(
        reconciled, engagement, tmp_path, procedure, number):
    """The manual work of each is completed here by hand, once rightly and once with another value written."""
    result, subject = reconciled(procedure)
    subject = dataclasses.replace(subject, layer1_passed=True, layer1_failures=(), manual_items=())

    def verified(value):
        project = tmp_path / str(value)
        shutil.copytree(result.project, project)
        (project / f"generated/{helpers.DATABASE}/s/procedures/{procedure}.py").write_text(COMPLETED.format(
            procedure=procedure, table=target("Tag"), value=value, number=number), encoding="utf-8")
        return verify_project(result, engagement, project, helpers.name(procedure), subject)

    right = verified(44)
    assert statuses(right) == PASSING, right.to_json()
    assert not any(ONLY_THE_ERROR in n["text"] for n in right.notes)
    differences = failed_at_layer_4(verified(45))
    assert differences and {d["where"] for d in differences} == names("Tag"), differences


# ---------------------------------------------------------------------------- 4, 6: a preview run reports what is left out

@pytest.fixture(scope="module")
def previewed(reconciled, engagement, tmp_path_factory):
    """One preview run over procedures that need tables left out: its degradations, and the file of descriptions."""
    from migrt import engine

    out = tmp_path_factory.mktemp("preview") / "out"
    result = engine.preview_run(engagement, helpers.source(), [helpers.name(p) for p in (
        "uspChecked", "uspDeletes", "uspUpdates", "uspComputed", "uspAddPart", "uspVersioned", "uspFiltered",
        "uspUproot", "uspPrice", "uspStub", "uspPlain")], out, sandbox=helpers.sandbox())
    data = json.loads(result.report_data_path.read_text(encoding="utf-8"))
    return data["degradations"], out / DESCRIPTIONS


@pytest.mark.parametrize("table, why", [
    ("Checked", "check constraint"),
    ("Audit", "trigger"),
    ("Item", "default"),
    ("Calc", "computed"),                   # two of the procedures need it: still one entry
    ("Versioned", "row ?version"),
    ("Filtered", "filter"),
    ("Tip", "check constraint"),
    ("Middle", r"s\.Tip"),
    ("Root", r"s\.(Middle|Tip)"),
    ("Price", "temporal|system.version"),
    ("Stub", "IGNORE_DUP_KEY"),
    ("Ticket", r"s\.Stub"),
])
def test_c4_c6_a_preview_reports_each_table_left_out_of_the_descriptions_with_the_reason(previewed, table, why):
    degradations, path = previewed
    entries = [d for d in degradations if d["where"] == helpers.name(table)]
    assert [d["kind"] for d in entries] == ["reduced coverage"], degradations
    text = entries[0]["text"].replace(helpers.name(table), "")          # a table's own name is no reason
    assert re.search(why, text, re.IGNORECASE), text
    assert not re.search(r"#\s*\d", text)
    described = path.read_text(encoding="utf-8")
    comments = " ".join(line.strip().lstrip("#").strip() for line in described.replace("`", "").splitlines())
    named = [m.end() for m in re.finditer(rf"\bs\.{table}\b", comments)]
    assert any(re.search(why, comments[end:end + 400], re.IGNORECASE) for end in named), described
    assert not re.search(r"#\s*\d", described)


def test_c4_c6_a_preview_reports_no_table_it_describes(previewed):
    degradations, path = previewed
    assert target("Plain") in path.read_text(encoding="utf-8")
    assert not [d for d in degradations if d["where"] == helpers.name("Plain")]
