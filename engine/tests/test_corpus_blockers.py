"""`tools/corpus_blockers.py`: how far the corpus procedures and triggers are from generating whole, as numbers every ticket
report quotes before and after.

The logic is checked on small inputs; the corpus numbers are pinned here, so a ticket that changes them changes this file in
the same pull request, and the change is the ticket's "before and after". Whole procedures can never exceed the ceiling:
a procedure with dynamic SQL or a schema change stays manual work for good."""
import dataclasses
import importlib.util
import json
import pathlib
import sys

import pytest

import generation_ir as ir
from generation_ir import node
from membership_helpers import MEMBERS, membership

TOOL = pathlib.Path(__file__).resolve().parents[2] / "tools" / "corpus_blockers.py"
spec = importlib.util.spec_from_file_location("corpus_blockers", TOOL)
assert spec is not None and spec.loader is not None
tool = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = tool          # a dataclass looks its module up while it is made
spec.loader.exec_module(tool)

# What the development corpus gives today (the release hold-out is not measured, issue #38). A ticket that moves any of these
# updates them. docs/corpus/blockers-baseline.md is the starting point, measured before the selection.
PINNED = {"procedures": 62, "root_blockers": 319, "at_most_1": 13, "at_most_3": 28, "whole": 3, "ceiling": 50}


@pytest.fixture(scope="module")
def corpus_with_batches():
    return tool.extract_corpus()


# ---------------------------------------------------------------- the arithmetic

def measurement(blockers: dict, tickets: dict):
    return tool.Measurement({p: frozenset(k) for p, k in blockers.items()}, tickets)


def test_the_summary_counts_blockers_procedures_with_few_left_whole_ones_and_the_ceiling():
    m = measurement({"a": {"x"}, "b": {"x", "y"}, "c": set(), "d": {"dynamic_sql_execution"}, "e": {"x", "y", "z", "w"}},
                    {"x": ("#1",), "y": ("#2",), "z": ("#2",), "w": ("none",)})

    s = tool.summarise(m)

    assert (s.procedures, s.root_blockers, s.at_most_1, s.at_most_3, s.whole) == (5, 8, 3, 4, 1)
    assert s.ceiling == 4                                  # d holds dynamic SQL, which is manual work for good


def test_a_ticket_is_the_only_remaining_one_for_a_procedure_whose_blockers_all_wait_for_it():
    m = measurement({"a": {"x"}, "b": {"x", "y"}, "c": {"y", "z"}},
                    {"x": ("#1",), "y": ("#2",), "z": ("#2",)})

    rows = {row.ticket: row for row in tool.summarise(m).by_ticket}

    assert (rows["#1"].procedures, rows["#1"].only) == (2, 1)       # a waits only for #1; b waits for #1 and #2
    assert (rows["#2"].procedures, rows["#2"].only) == (2, 1)       # c waits only for #2, with two kinds


def test_a_kind_that_waits_for_two_tickets_counts_for_each_and_is_never_the_only_one_for_either():
    m = measurement({"a": {"x"}}, {"x": ("#1", "#2")})

    rows = {row.ticket: row for row in tool.summarise(m).by_ticket}

    assert (rows["#1"].only, rows["#2"].only) == (0, 0)


def test_the_report_gives_the_headline_numbers_the_caveat_and_the_tables():
    m = measurement({"a": {"x"}}, {"x": ("#1",)})

    text = tool.report(m, full=True)

    assert "root blockers remaining: 1" in text and "at most 1 left: 1" in text and "whole: 0 of 1" in text
    assert "ceiling 1" in text and "lower bound" in text
    assert "| #1 |" in text and "| x |" in text and "| a |" in text


def test_a_comparison_gives_each_headline_number_before_and_after():
    before = measurement({"a": {"x", "y"}}, {"x": ("#1",), "y": ("#1",)})
    after = measurement({"a": {"x"}}, {"x": ("#1",)})

    text = tool.compare(before, after)

    assert "root blockers remaining: 2 -> 1" in text and "at most 1 left: 0 -> 1" in text and "whole: 0 -> 0" in text


# ---------------------------------------------------------------- what counts as a blocker

def test_a_node_refused_only_because_a_barrier_made_its_scope_uncertain_is_not_a_blocker_of_its_own():
    """The barrier is the root: a statement the generator handles is manual work only until the barrier is removed."""
    stale = node("assign", "statement", variable="@x", scope_may_be_stale="L1:1-L1:5")
    barrier_user = node("jump", "statement", label="done")
    result = ir.generate(ir.routine("procedure", stale, barrier_user))

    found = tool.blockers_of(result.artefact, result.file)

    assert found == {"jump"}


def test_a_kind_without_generation_that_sits_under_a_failed_statement_is_a_blocker_too():
    """A statement reports only its first failure; the unhandled kinds below it are blockers that wait their turn."""
    outer = node("if", "statement", node("exists", "condition"), node("declare_cursor", "then", name="@c"))
    result = ir.generate(ir.routine("procedure", outer))

    found = tool.blockers_of(result.artefact, result.file)

    assert {"exists", "declare_cursor"} <= found            # the condition fails first and hides the cursor beneath


def test_a_procedure_that_only_configures_the_server_has_one_blocker_and_nothing_beneath_it():
    """It is manual work by decision, so what it holds waits for nothing and is counted nowhere else."""
    dynamic = node("dynamic_sql_execution", "statement")
    routine = ir.routine("procedure", dynamic, node("declare_cursor", "statement", name="@c"))
    routine.body.attrs["configures_server"] = True
    result = ir.generate(routine)

    assert tool.blockers_of(result.artefact, result.file) == {"server_configuration"}


def test_a_procedure_that_only_configures_the_server_is_outside_the_ceiling():
    s = tool.summarise(measurement({"a": {"server_configuration"}, "b": set()}, {}))

    assert (s.ceiling, s.whole) == (1, 1)
    assert [r.ticket for r in s.by_ticket] == ["none"]


# ---------------------------------------------------------------- the corpus

@pytest.mark.slow
def test_the_corpus_numbers_are_the_ones_the_tickets_report_against(corpus_with_batches):
    s = tool.summarise(tool.measure(corpus_with_batches))

    assert {"procedures": s.procedures, "root_blockers": s.root_blockers, "at_most_1": s.at_most_1,
            "at_most_3": s.at_most_3, "whole": s.whole, "ceiling": s.ceiling} == PINNED


@pytest.mark.slow
def test_lowering_assist_is_left_only_what_no_rule_ticket_owns(corpus_with_batches):
    measured = tool.measure(corpus_with_batches)
    stopped = {row.ticket: row.procedures for row in tool.summarise(measured).by_ticket}

    assert "#63" not in stopped                         # every construct of the development corpus has a rule's ticket
    assert stopped["#284"] == 8
    assert sorted(name.split(".")[-1] for name, kinds in measured.blockers.items() if "server_configuration" in kinds) == [
        "Configuration_ApplyAuditing", "Configuration_ApplyColumnstoreIndexing", "Configuration_ApplyFullTextIndexing",
        "Configuration_RemoveAuditing"]


# ---------------------------------------------------------------- the project, not the artefact alone

# Measured with every artefact alone (the tool's first form, `project=False`): a read of a corpus view and a call to a corpus function
# counted as blockers. A project run generates them all and imports each, so the numbers a ticket reports are with the project.
ISOLATED = {"procedures": 62, "root_blockers": 328, "at_most_1": 13, "at_most_3": 27, "whole": 1, "ceiling": 50}


def numbers(s) -> dict:
    return {"procedures": s.procedures, "root_blockers": s.root_blockers, "at_most_1": s.at_most_1, "at_most_3": s.at_most_3,
            "whole": s.whole, "ceiling": s.ceiling}


@pytest.mark.slow
def test_measured_alone_the_corpus_is_what_it_was_before_the_project_was_counted(corpus_with_batches):
    assert numbers(tool.summarise(tool.measure(corpus_with_batches, project=False))) == ISOLATED


@pytest.mark.slow
def test_each_artefact_is_generated_with_the_project_it_belongs_to(corpus_with_batches, monkeypatch):
    """A project run imports a corpus view it reads and a corpus function it calls, so the artefact is generated knowing they are there.
    Measured on a procedure of the sample that calls a function and reads tables: `uspGetOrdersByCustomer` calls `fnOrderAgeDays`."""
    from migrt.targets.pyspark import generator

    seen: dict[str, set[str]] = {}
    real = generator.generate

    def watching(artefact, *args, **kwargs):
        dependencies = args[4] if len(args) > 4 else kwargs["dependencies"]
        seen[artefact.identity] = set(dependencies.generated)
        return real(artefact, *args, **kwargs)

    monkeypatch.setattr(generator, "generate", watching)
    function = "RetailSample.sales.fnOrderAgeDays"
    procedure_name = "RetailSample.sales.uspGetOrdersByCustomer"

    tool.measure(corpus_with_batches, project=False)
    assert function not in seen[procedure_name]
    tool.measure(corpus_with_batches)

    assert function in seen[procedure_name] and procedure_name not in seen[procedure_name]     # a callee, not itself


# ---------------------------------------------------------------- the development corpus is what is measured (issue #38)

def made_up_members():
    kinds = [("Db.dbo.held", "view", membership.HOLD_OUT), ("Db.dbo.tuned", "view", membership.TUNING),
             ("Db.dbo.measured", "view", membership.BENCHMARK), ("Db.dbo.other", "view", membership.BENCHMARK),
             ("Db.dbo.proc", "stored_procedure", membership.BENCHMARK), ("RetailSample.dedup", "batch", membership.BENCHMARK)]
    return membership.Membership([{"corpus": "public", "database": n.split(".")[0], "type": t, "tier": "converted",
                                   "name": n.split(".", 1)[1], "set": s} for n, t, s in kinds])


@pytest.mark.slow
def test_by_default_no_held_out_artefact_is_generated_or_measured(corpus_with_batches, monkeypatch):
    from migrt.targets.pyspark import generator

    generated: list[str] = []
    real = generator.generate

    def watching(artefact, *args, **kwargs):
        generated.append(artefact.identity)
        return real(artefact, *args, **kwargs)

    monkeypatch.setattr(generator, "generate", watching)

    found = tool.measure(corpus_with_batches)

    assert found.scope == membership.DEVELOPMENT
    assert sum(MEMBERS.held_out(i) for i in generated) == 0 and sum(MEMBERS.held_out(i) for i in found.blockers) == 0
    expected = sum(e["set"] != membership.HOLD_OUT and e["type"] in ("stored_procedure", "trigger") for e in MEMBERS.entries)
    assert len(found.blockers) == expected


@pytest.mark.slow
def test_the_early_proxy_covers_every_converted_artefact_of_the_benchmark_half(corpus_with_batches):
    found = tool.measure(corpus_with_batches)

    totals = {t: total for t, (whole, total) in found.benchmark.items()}
    assert totals == {t: sum(e["set"] == membership.BENCHMARK and e["type"] == t for e in MEMBERS.entries)
                      for t in tool.CONVERTED_TYPES}
    assert all(0 <= whole <= total for whole, total in found.benchmark.values())


def test_the_proxy_counts_whole_artefacts_of_the_benchmark_half_by_type():
    whole = {"Db.dbo.held": True, "Db.dbo.tuned": True, "Db.dbo.measured": True, "Db.dbo.other": False,
             "Db.dbo.proc": False, "batch:batches/dedup.sql": True}

    found = tool.benchmark_whole(whole, made_up_members())

    assert found == {"view": (1, 2), "function": (0, 0), "stored_procedure": (0, 1), "trigger": (0, 0), "batch": (1, 1)}


def test_a_benchmark_artefact_that_was_not_generated_is_an_error_not_one_that_is_not_whole():
    with pytest.raises(tool.MeasurementError, match="not generated"):
        tool.benchmark_whole({"Db.dbo.measured": True}, made_up_members())


def test_the_proxy_is_printed_as_counts_only_and_the_procedure_figures_keep_their_own_lines():
    m = tool.Measurement({"Db.dbo.proc": frozenset()}, {}, benchmark={"view": (1, 2), "stored_procedure": (0, 1)})

    text = tool.report(m)

    section = text[text.index("Benchmark half"):]
    assert "| view | 1 | 2 |" in section and "| all converted types | 1 | 3 |" in section and "Db." not in section
    assert "procedures and triggers measured: 1" in text and "whole: 1 of 1" in text
    assert "development corpus" in text and "RELEASE REVIEW" not in text


@pytest.mark.parametrize("scope", ["hold-out", "all"])
def test_a_measurement_that_includes_the_hold_out_says_it_is_for_release_review(scope):
    text = tool.report(tool.Measurement({}, {}, scope=scope))

    assert text.startswith("RELEASE REVIEW") and "do not put it in a ticket" in text


def test_only_the_release_review_option_reaches_the_hold_out():
    assert tool.arguments([]).release_review is None
    assert tool.arguments(["--release-review", "hold-out"]).release_review == "hold-out"
    with pytest.raises(SystemExit):
        tool.arguments(["--release-review", "development"])
    with pytest.raises(SystemExit):
        tool.arguments(["--release-review"])


def test_an_earlier_measurement_over_the_whole_corpus_is_cut_to_the_same_artefacts_before_it_is_compared():
    """Otherwise the two figures would differ by exactly what the hold-out holds."""
    earlier = tool.from_json(json.dumps({"blockers": {"Db.dbo.held": ["a", "b"], "Db.dbo.tuned": ["a"]}, "tickets": {}}))
    now = tool.Measurement({"Db.dbo.tuned": frozenset()}, {})

    cut = tool.on_the_basis_of(earlier, now.scope, made_up_members())

    assert earlier.scope == "all" and list(cut.blockers) == ["Db.dbo.tuned"]
    assert "root blockers remaining: 1 -> 0" in tool.compare(cut, now)


def test_measurements_over_different_artefacts_are_not_compared():
    with pytest.raises(tool.MeasurementError, match="different"):
        tool.on_the_basis_of(tool.Measurement({}, {}, scope="development"), "all", made_up_members())
    with pytest.raises(tool.MeasurementError, match="different"):
        tool.compare(tool.Measurement({}, {}, scope="all"), tool.Measurement({}, {}))


def test_a_saved_measurement_says_what_it_measured():
    m = tool.Measurement({"Db.dbo.tuned": frozenset()}, {}, scope="development", benchmark={"view": (1, 2)})

    assert tool.from_json(tool.to_json(m)) == m


# ---------------------------------------------------------------- whole is not runnable: what a whole procedure runs

TABLE = "CREATE TABLE dbo.{} (id int NOT NULL PRIMARY KEY, a int NULL)"
PROCEDURE = "CREATE PROCEDURE dbo.{} AS BEGIN SET NOCOUNT ON; {} END"
JUMPS = "lbl: IF 1 = 0 GOTO lbl;"                            # a trigger body that is not whole: declare_label, jump
TRIGGER = "CREATE TRIGGER dbo.{} ON dbo.{} {} AS BEGIN SET NOCOUNT ON; {} END"
LOOPING = ("CREATE FUNCTION dbo.{}(@a int) RETURNS int AS "
           "BEGIN lbl: SET @a = @a - 1; IF @a > 0 GOTO lbl; RETURN @a END")
LOOPING_LEFT = "assign, declare_label, if, jump, return"
HELD_ROW = "blocked by a held-out dependency"
ARTEFACT_TYPES = {"view": "view", "scalar_function": "function", "clr_scalar_function": "function",
                  "procedure": "stored_procedure", "clr_procedure": "stored_procedure", "trigger": "trigger",
                  "clr_trigger": "trigger"}


def insert(table):
    return f"INSERT INTO dbo.{table} (id, a) VALUES (1, 2);"


def tiny(folder, *statements, sets={}, unknown=(), unreadable=()):
    """A real catalog of a few statements in database Db, with no server, and its manifest. Every artefact is of the tuning
    half unless `sets` says otherwise; `unknown` ones are left out of the manifest; `unreadable` ones have no text, as an
    encrypted module has none. A view selects `id` and an int column `b`: the shape a server would have described."""
    from migrt.core.catalog import Fact, Provenance, Snapshot
    from migrt.sources.sqlserver import extractor, folders

    (folder / "schema.sql").write_text("\nGO\n".join(statements) + "\nGO\n", encoding="utf-8")
    snapshot = extractor.extract(
        None, [], time_zone="UTC", folder_inputs=(folders.FolderInput(folder, "Db"),),
        settings=extractor.Settings({"Db": "Latin1_General_CI_AS"}, "2022", {"Db": 160}, "us_english"))
    assumed = Provenance("assumed", "the test")
    columns = [{"name": name, "system_type": "int", "max_length": 4, "precision": 10, "scale": 0, "nullable": True}
               for name in ("id", "b")]
    objects = []
    for o in snapshot.objects:
        facts = o.facts
        if o.kind == "view":
            facts += (Fact("skeleton", "result_shape", columns, assumed),)
        if o.identity.removeprefix("Db.dbo.") in unreadable:
            gone = {"source_text", "extractable", "references"}
            facts = tuple(f for f in facts if f.name not in gone) + (
                Fact("skeleton", "source_text", None, assumed), Fact("skeleton", "extractable", False, assumed),
                Fact("skeleton", "not_extractable_reason", "encrypted", assumed))
        objects.append(dataclasses.replace(o, facts=facts))
    entries = [{"corpus": "public", "database": "Db", "name": o.identity.removeprefix("Db."),
                "type": ARTEFACT_TYPES[o.kind], "tier": "converted",
                "set": sets.get(o.identity.removeprefix("Db.dbo."), membership.TUNING)}
               for o in objects if o.kind in ARTEFACT_TYPES and o.identity.removeprefix("Db.dbo.") not in unknown]
    return Snapshot.of(snapshot.source, objects), membership.Membership(entries)


def not_runnable_rows(text):
    """The rows of the report's "Whole but not runnable" table; none where there is no such section."""
    lines = text.splitlines()
    if "Whole but not runnable" not in lines:
        return []
    start = lines.index("Whole but not runnable")
    assert lines[start + 1:start + 4] == ["", "| procedure | it runs | kind | left in it |", "|---|---|---|---|"]
    rows = []
    for line in lines[start + 4:]:
        if not line.startswith("|"):
            break
        rows.append(line)
    return rows


def row(procedure, runs, kind, left):
    return f"| Db.dbo.{procedure} | Db.dbo.{runs} | {kind} | {left} |"


def held_row(procedure):
    return f"| Db.dbo.{procedure} | {HELD_ROW} |  |  |"


def whole(measured):
    return {name.removeprefix("Db.dbo.") for name, kinds in measured.blockers.items() if not kinds}


def test_a_function_called_directly_or_further_down_that_is_not_whole_stops_a_runnable(tmp_path):
    snapshot, members = tiny(
        tmp_path, TABLE.format("t"), LOOPING.format("looping"),
        "CREATE FUNCTION dbo.plain(@a int) RETURNS int AS BEGIN RETURN @a + 1 END",
        "CREATE FUNCTION dbo.over_looping(@a int) RETURNS int AS BEGIN RETURN dbo.looping(@a) END",
        PROCEDURE.format("direct", "SELECT dbo.looping(a) AS x FROM dbo.t"),
        PROCEDURE.format("far", "SELECT dbo.over_looping(a) AS x FROM dbo.t"),
        PROCEDURE.format("caller", "EXEC dbo.direct"),
        PROCEDURE.format("fine", "SELECT dbo.plain(a) AS x FROM dbo.t"))

    found = tool.measure(snapshot, members=members)

    assert whole(found) == {"direct", "far", "caller", "fine"}
    assert tool.summarise(found).runnable == 1
    assert not_runnable_rows(tool.report(found)) == [
        row(p, "looping", "scalar_function", LOOPING_LEFT) for p in ("caller", "direct", "far")]


def test_a_view_read_directly_or_further_down_that_is_not_whole_stops_a_runnable(tmp_path):
    snapshot, members = tiny(
        tmp_path, TABLE.format("t"), "CREATE VIEW dbo.sounds AS SELECT id, SOUNDEX('x') AS b FROM dbo.t",
        "CREATE VIEW dbo.over_sounds AS SELECT id, b FROM dbo.sounds",
        "CREATE VIEW dbo.plain AS SELECT id, a AS b FROM dbo.t",
        PROCEDURE.format("direct", "SELECT id, b FROM dbo.sounds"),
        PROCEDURE.format("far", "SELECT id, b FROM dbo.over_sounds"),
        PROCEDURE.format("fine", "SELECT id, b FROM dbo.plain"))

    found = tool.measure(snapshot, members=members)

    assert whole(found) == {"direct", "far", "fine"}
    assert tool.summarise(found).runnable == 1
    assert not_runnable_rows(tool.report(found)) == [
        row(p, "sounds", "view", "opaque_fragment") for p in ("direct", "far")]


def test_an_enabled_trigger_on_a_written_table_counts_whatever_its_event_and_a_disabled_one_does_not(tmp_path):
    snapshot, members = tiny(
        tmp_path, *[TABLE.format(t) for t in ("on_delete", "on_insert", "on_update", "switched_off", "relayed")],
        "CREATE SYNONYM dbo.other_name FOR dbo.on_delete",
        TRIGGER.format("tr_delete", "on_delete", "AFTER DELETE", JUMPS),
        TRIGGER.format("tr_insert", "on_insert", "AFTER INSERT", JUMPS),
        TRIGGER.format("tr_update", "on_update", "INSTEAD OF UPDATE", JUMPS),
        TRIGGER.format("tr_off", "switched_off", "AFTER INSERT", JUMPS),
        "DISABLE TRIGGER dbo.tr_off ON dbo.switched_off",
        TRIGGER.format("relay", "relayed", "AFTER INSERT", insert("on_insert")),
        PROCEDURE.format("inserts", insert("on_delete")),
        PROCEDURE.format("updates", "UPDATE dbo.on_insert SET a = 1;"),
        PROCEDURE.format("deletes", "DELETE FROM dbo.on_update;"),
        PROCEDURE.format("by_synonym", insert("other_name")),
        PROCEDURE.format("far", insert("relayed")),
        PROCEDURE.format("reads", "SELECT id FROM dbo.on_delete;"),
        PROCEDURE.format("writes_off", insert("switched_off")))

    found = tool.measure(snapshot, members=members)

    assert whole(found) == {"inserts", "updates", "deletes", "by_synonym", "far", "reads", "writes_off", "relay"}
    assert tool.summarise(found).runnable == 2                        # reads and writes_off
    left = "declare_label, jump"
    assert not_runnable_rows(tool.report(found)) == [
        row("by_synonym", "tr_delete", "trigger", left), row("deletes", "tr_update", "trigger", left),
        row("far", "tr_insert", "trigger", left), row("inserts", "tr_delete", "trigger", left),
        row("relay", "tr_insert", "trigger", left), row("updates", "tr_insert", "trigger", left)]


def test_a_trigger_fired_only_through_a_foreign_key_action_counts(tmp_path):
    def child(name, parent, action):
        return (f"CREATE TABLE dbo.{name} (id int NOT NULL PRIMARY KEY, a int NULL CONSTRAINT fk_{name} "
                f"REFERENCES dbo.{parent}(id) {action})")

    cases = {"cascade_delete": ("ON DELETE CASCADE", insert), "cascade_update": ("ON UPDATE CASCADE", None),
             "null_delete": ("ON DELETE SET NULL", None), "default_update": ("ON UPDATE SET DEFAULT", None),
             "no_action": ("ON DELETE NO ACTION ON UPDATE NO ACTION", None), "off": ("ON DELETE CASCADE", None)}
    writes = {"cascade_delete": insert("p_cascade_delete"), "cascade_update": "DELETE FROM dbo.p_cascade_update;",
              "null_delete": "UPDATE dbo.p_null_delete SET a = 1;", "default_update": insert("p_default_update"),
              "no_action": "DELETE FROM dbo.p_no_action;", "off": "DELETE FROM dbo.p_off;"}
    statements = []
    for name, (action, _) in cases.items():
        statements += [TABLE.format(f"p_{name}"), child(f"c_{name}", f"p_{name}", action),
                       TRIGGER.format(f"tr_{name}", f"c_{name}", "AFTER DELETE", JUMPS),
                       PROCEDURE.format(f"writes_{name}", writes[name])]
    statements += [
        "ALTER TABLE dbo.c_off NOCHECK CONSTRAINT fk_c_off",
        TABLE.format("top_t"), child("middle", "top_t", "ON DELETE CASCADE"),
        child("bottom", "middle", "ON UPDATE CASCADE"), TRIGGER.format("tr_bottom", "bottom", "AFTER UPDATE", JUMPS),
        PROCEDURE.format("writes_top", insert("top_t")),
        TABLE.format("above"), child("below", "above", "ON DELETE CASCADE"),
        TRIGGER.format("tr_above", "above", "AFTER DELETE", JUMPS),
        PROCEDURE.format("writes_below", "DELETE FROM dbo.below;")]          # an action never writes the parent
    snapshot, members = tiny(tmp_path, *statements)

    found = tool.measure(snapshot, members=members)

    assert whole(found) == {*[f"writes_{name}" for name in cases], "writes_top", "writes_below"}
    assert tool.summarise(found).runnable == 3                        # no_action, off and writes_below
    left = "declare_label, jump"
    assert not_runnable_rows(tool.report(found)) == [
        row("writes_cascade_delete", "tr_cascade_delete", "trigger", left),
        row("writes_cascade_update", "tr_cascade_update", "trigger", left),
        row("writes_default_update", "tr_default_update", "trigger", left),
        row("writes_null_delete", "tr_null_delete", "trigger", left),
        row("writes_top", "tr_bottom", "trigger", left)]


def held_out_catalog(folder):
    """Procedures that reach held-out artefacts: a function, a view and a trigger, directly and further down. The held-out
    function calls a development function that is not whole, which only following it would find."""
    return tiny(
        folder, TABLE.format("t"), TABLE.format("guarded"), LOOPING.format("behind"),
        "CREATE FUNCTION dbo.secretFunction(@a int) RETURNS int AS "
        "BEGIN lbl: IF @a > 0 GOTO lbl; RETURN dbo.behind(@a) END",
        "CREATE VIEW dbo.vSecretView AS SELECT id, a AS b FROM dbo.t",
        TRIGGER.format("trSecretTrigger", "guarded", "AFTER INSERT", JUMPS),
        "CREATE VIEW dbo.sounds AS SELECT id, SOUNDEX('x') AS b FROM dbo.t",
        "CREATE VIEW dbo.over_secret AS SELECT id, dbo.secretFunction(a) AS b FROM dbo.t",
        PROCEDURE.format("both", "SELECT id, b FROM dbo.sounds; SELECT dbo.secretFunction(a) AS x FROM dbo.t"),
        PROCEDURE.format("twice", "SELECT dbo.secretFunction(a) AS x FROM dbo.t; SELECT id, b FROM dbo.vSecretView"),
        PROCEDURE.format("far", "SELECT id, b FROM dbo.over_secret"),
        PROCEDURE.format("fires", insert("guarded")),
        sets={name: membership.HOLD_OUT for name in ("secretFunction", "vSecretView", "trSecretTrigger")})


def test_a_held_out_dependency_is_said_once_and_nothing_about_it(tmp_path, monkeypatch):
    from migrt.targets.pyspark import generator

    snapshot, members = held_out_catalog(tmp_path)
    held = {"Db.dbo.secretFunction", "Db.dbo.vSecretView", "Db.dbo.trSecretTrigger"}
    generated: list[str] = []
    real_generate = generator.generate

    def generating(artefact, *args, **kwargs):
        generated.append(artefact.identity)
        return real_generate(artefact, *args, **kwargs)

    monkeypatch.setattr(generator, "generate", generating)

    found = tool.measure(snapshot, members=members)

    assert not held & set(generated)
    assert whole(found) == {"both", "twice", "far", "fires"}
    assert tool.summarise(found).runnable == 0
    text = tool.report(found, full=True)
    assert not_runnable_rows(text) == [
        row("both", "sounds", "view", "opaque_fragment"), held_row("both"), held_row("far"), held_row("fires"),
        held_row("twice")]
    for output in (text, tool.to_json(found)):
        for leaked in ("secretFunction", "vSecretView", "trSecretTrigger", "scalar_function", "jump", "declare_label",
                       "Db.dbo.behind"):
            assert leaked not in output



def test_a_release_review_withholds_nothing(tmp_path):
    snapshot, members = held_out_catalog(tmp_path)

    text = tool.report(tool.measure(snapshot, scope="all", members=members))

    assert HELD_ROW not in text
    rows = not_runnable_rows(text)
    assert row("fires", "trSecretTrigger", "trigger", "declare_label, jump") in rows
    assert any(r.startswith("| Db.dbo.far | Db.dbo.secretFunction | scalar_function |") for r in rows)
    assert row("far", "behind", "scalar_function", LOOPING_LEFT) in rows             # followed through the held-out one


def test_a_function_or_view_of_either_development_half_is_generated(tmp_path):
    snapshot, members = tiny(
        tmp_path, TABLE.format("t"), LOOPING.format("tuned"), LOOPING.format("benched"),
        "CREATE VIEW dbo.tuned_view AS SELECT id, SOUNDEX('x') AS b FROM dbo.t",
        PROCEDURE.format("p", "SELECT dbo.tuned(a) AS x, dbo.benched(a) AS y FROM dbo.t; SELECT id, b FROM dbo.tuned_view"),
        sets={"benched": membership.BENCHMARK})

    found = tool.measure(snapshot, members=members)

    assert whole(found) == {"p"} and tool.summarise(found).runnable == 0
    assert not_runnable_rows(tool.report(found)) == [
        row("p", "benched", "scalar_function", LOOPING_LEFT), row("p", "tuned", "scalar_function", LOOPING_LEFT),
        row("p", "tuned_view", "view", "opaque_fragment")]


@pytest.mark.parametrize("scope", ["development", "all"])
def test_an_artefact_the_manifest_does_not_know_raises(tmp_path, scope):
    snapshot, members = tiny(
        tmp_path, TABLE.format("t"), "CREATE VIEW dbo.stranger AS SELECT id, a AS b FROM dbo.t",
        PROCEDURE.format("p", "SELECT id, b FROM dbo.stranger"), unknown=("stranger",))

    with pytest.raises(membership.MembershipError):
        tool.measure(snapshot, scope=scope, members=members)


def test_an_unreadable_text_and_clr_code_are_not_whole(tmp_path):
    def reads_through(function):
        return f"CREATE VIEW dbo.v_{function} AS SELECT id, dbo.{function}(a) AS b FROM dbo.t"

    snapshot, members = tiny(
        tmp_path, TABLE.format("t"), TABLE.format("u"), TABLE.format("w"),
        "CREATE FUNCTION dbo.clrf(@a int) RETURNS int AS EXTERNAL NAME asm.cls.m",
        "CREATE FUNCTION dbo.hidden(@a int) RETURNS int AS BEGIN RETURN @a END",
        reads_through("clrf"), reads_through("hidden"),
        "CREATE TRIGGER dbo.trclr ON dbo.u AFTER INSERT AS EXTERNAL NAME asm.cls.t",
        TRIGGER.format("trhidden", "w", "AFTER INSERT", "RETURN;"),
        PROCEDURE.format("p_clr_function", "SELECT id, b FROM dbo.v_clrf"),
        PROCEDURE.format("p_clr_trigger", insert("u")),
        PROCEDURE.format("p_hidden_function", "SELECT id, b FROM dbo.v_hidden"),
        PROCEDURE.format("p_hidden_trigger", insert("w")),
        unreadable=("hidden", "trhidden"))

    found = tool.measure(snapshot, members=members)

    assert whole(found) == {"p_clr_function", "p_clr_trigger", "p_hidden_function", "p_hidden_trigger"}
    assert tool.summarise(found).runnable == 0
    assert not_runnable_rows(tool.report(found)) == [
        row("p_clr_function", "clrf", "clr_scalar_function", "clr_code"),
        row("p_clr_function", "v_clrf", "view", "opaque_fragment"),
        row("p_clr_trigger", "trclr", "clr_trigger", "clr_code"),
        row("p_hidden_function", "hidden", "scalar_function", "unreadable_text"),
        row("p_hidden_function", "v_hidden", "view", "call_scalar_function"),
        row("p_hidden_trigger", "trhidden", "trigger", "unreadable_text")]


@pytest.mark.parametrize("last, runnable, listed", [
    ("SET NOCOUNT ON;", 5, []),                                    # p, tr_a, tr_b, tr_self and tr_end
    (JUMPS, 1, ["p", "tr_a", "tr_b"]),                             # only tr_self reaches nothing that is not whole
])
def test_artefacts_that_depend_on_each_other_are_runnable_when_all_they_run_is_whole(
        tmp_path, last, runnable, listed):
    snapshot, members = tiny(
        tmp_path, TABLE.format("a_t"), TABLE.format("b_t"), TABLE.format("self_t"), TABLE.format("end_t"),
        TRIGGER.format("tr_a", "a_t", "AFTER INSERT", insert("b_t")),
        TRIGGER.format("tr_b", "b_t", "AFTER INSERT", insert("a_t") + " " + insert("end_t")),
        TRIGGER.format("tr_self", "self_t", "AFTER INSERT", insert("self_t")),
        f"CREATE TRIGGER dbo.tr_end ON dbo.end_t AFTER INSERT AS BEGIN {last} END",
        PROCEDURE.format("p", insert("a_t")))

    found = tool.measure(snapshot, members=members)

    assert {"p", "tr_a", "tr_b", "tr_self"} <= whole(found)
    assert tool.summarise(found).runnable == runnable
    assert not_runnable_rows(tool.report(found)) == [
        row(name, "tr_end", "trigger", "declare_label, jump") for name in listed]


def one_runnable_of_three(folder, **kwargs):
    return tiny(
        folder, TABLE.format("t"), LOOPING.format("looping"),
        PROCEDURE.format("a", "SELECT dbo.looping(a) AS x FROM dbo.t"),
        PROCEDURE.format("b", "SELECT dbo.looping(a) AS x FROM dbo.t"),
        PROCEDURE.format("c", "SELECT id FROM dbo.t"), PROCEDURE.format("d", JUMPS), **kwargs)


def test_the_report_the_json_and_the_comparison_give_the_number(tmp_path):
    snapshot, members = one_runnable_of_three(tmp_path)

    found = tool.measure(snapshot, members=members)

    assert tool.summarise(found).runnable == 1
    lines = tool.report(found).splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("whole: 3 of 4"))
    assert lines[at + 1] == "runnable: 1 of the 3 whole (everything it runs is whole too)"
    assert json.loads(tool.to_json(found))["runnable"] == 1
    assert tool.summarise(tool.from_json(tool.to_json(found))).runnable == 1

    older = json.loads(tool.to_json(found))
    del older["runnable"]
    unrecorded = tool.from_json(json.dumps(older))

    assert tool.summarise(unrecorded).runnable is None
    assert "runnable: not recorded" in tool.report(unrecorded).splitlines()
    assert json.loads(tool.to_json(unrecorded))["runnable"] is None
    assert "runnable: 1 -> 1" in tool.compare(found, found).splitlines()
    assert "runnable: not recorded -> 1" in tool.compare(unrecorded, found).splitlines()
    assert "runnable: 1 -> not recorded" in tool.compare(found, unrecorded).splitlines()


def test_a_measurement_of_the_whole_corpus_cut_to_another_scope_has_no_runnable_number(tmp_path):
    snapshot, members = one_runnable_of_three(tmp_path)
    everything = tool.measure(snapshot, scope="all", members=members)

    cut = tool.on_the_basis_of(everything, "development", members)

    assert tool.summarise(everything).runnable == 1
    assert tool.summarise(cut).runnable is None and len(cut.blockers) == 4


@pytest.mark.slow
def test_the_corpus_has_three_whole_and_one_runnable(corpus_with_batches):
    s = tool.summarise(tool.measure(corpus_with_batches))

    assert (s.whole, s.runnable) == (3, 1)


@pytest.mark.slow
def test_the_corpus_report_and_json_name_no_held_out_artefact(corpus_with_batches):
    found = tool.measure(corpus_with_batches)

    assert tool.summarise(found).runnable is not None
    assert not MEMBERS.mentions_held_out(tool.report(found, full=True))
    assert not MEMBERS.mentions_held_out(tool.to_json(found))


# ---------------------------------------------------------------- the rule for what runs, in the engine

def test_runs_directly_gives_the_callees_and_the_triggers_on_what_is_written(tmp_path):
    from migrt.core import run_plan
    from migrt.core.catalog import CatalogReader
    from migrt.sources.sqlserver import names

    snapshot, _ = tiny(
        tmp_path, TABLE.format("t"), TABLE.format("elsewhere"),
        "CREATE TABLE dbo.child (id int NOT NULL PRIMARY KEY, a int NULL REFERENCES dbo.t(id) ON DELETE CASCADE)",
        "CREATE VIEW dbo.v AS SELECT id, a AS b FROM dbo.t",
        "CREATE FUNCTION dbo.f(@a int) RETURNS int AS BEGIN RETURN @a END",
        "CREATE FUNCTION dbo.clrf(@a int) RETURNS int AS EXTERNAL NAME asm.cls.m",
        "CREATE PROCEDURE dbo.clrp AS EXTERNAL NAME asm.cls.p",
        PROCEDURE.format("helper", "SELECT id FROM dbo.t"),
        TRIGGER.format("tr", "t", "AFTER UPDATE", "RETURN;"),
        "CREATE TRIGGER dbo.trclr ON dbo.t AFTER INSERT AS EXTERNAL NAME asm.cls.t",
        TRIGGER.format("tr_off", "t", "AFTER INSERT", "RETURN;"), "DISABLE TRIGGER dbo.tr_off ON dbo.t",
        TRIGGER.format("tr_child", "child", "AFTER DELETE", "RETURN;"),
        TRIGGER.format("tr_elsewhere", "elsewhere", "AFTER INSERT", "RETURN;"),
        PROCEDURE.format("p", insert("t") + " SELECT id FROM dbo.elsewhere"))
    reader = CatalogReader(snapshot, names.resolve)
    dependencies = [f"Db.dbo.{n}" for n in ("t", "elsewhere", "v", "f", "clrf", "clrp", "helper")] + ["Away.dbo.thing"]

    found = run_plan.runs_directly(reader, "Db.dbo.p", dependencies)

    assert found == frozenset(f"Db.dbo.{n}" for n in ("v", "f", "clrf", "clrp", "helper", "tr", "trclr", "tr_child"))
    assert "Db.dbo.trclr" in reader.triggers_on("Db.dbo.t")


def test_a_write_to_a_view_writes_everything_it_selects_from_at_any_depth(tmp_path):
    from migrt.core import run_plan
    from migrt.core.catalog import CatalogReader
    from migrt.sources.sqlserver import names

    tables = ("base", "joined", "filtered", "apart")
    snapshot, _ = tiny(
        tmp_path, *[TABLE.format(t) for t in tables],
        "CREATE TABLE dbo.child (id int NOT NULL PRIMARY KEY, a int NULL REFERENCES dbo.base(id) ON DELETE CASCADE)",
        "CREATE VIEW dbo.inner_view AS SELECT b.id, j.a AS b FROM dbo.base b JOIN dbo.joined j ON j.id = b.id "
        "WHERE EXISTS (SELECT 1 FROM dbo.filtered f WHERE f.id = b.id)",
        "CREATE VIEW dbo.outer_view AS SELECT id, b FROM dbo.inner_view",
        *[TRIGGER.format(f"tr_{t}", t, "AFTER UPDATE", "RETURN;") for t in (*tables, "child")],
        TRIGGER.format("tr_off", "base", "AFTER UPDATE", "RETURN;"), "DISABLE TRIGGER dbo.tr_off ON dbo.base",
        TRIGGER.format("tr_inner", "inner_view", "INSTEAD OF DELETE", "RETURN;"),
        TRIGGER.format("tr_outer", "outer_view", "INSTEAD OF INSERT", "RETURN;"),    # the view is still written through
        PROCEDURE.format("p", "INSERT INTO dbo.outer_view (id, b) VALUES (1, 2);"))
    reader = CatalogReader(snapshot, names.resolve)

    found = run_plan.runs_directly(reader, "Db.dbo.p", ["Db.dbo.outer_view"])

    assert found == frozenset(f"Db.dbo.{n}" for n in (
        "outer_view", "tr_outer", "tr_inner", "tr_base", "tr_joined", "tr_filtered", "tr_child"))


@pytest.mark.parametrize("graph, start, expected", [
    ({"a": []}, "a", set()),
    ({"a": ["b"], "b": ["c"], "c": ["d"], "d": []}, "a", {"b", "c", "d"}),
    ({"a": ["b", "c"], "b": ["d"], "c": ["d"], "d": []}, "a", {"b", "c", "d"}),
    ({"a": ["a"]}, "a", {"a"}),
    ({"a": ["b"], "b": ["c"], "c": ["a"]}, "a", {"a", "b", "c"}),
    ({"a": ["b"], "b": ["c"], "c": ["b"]}, "a", {"b", "c"}),
])
def test_everything_run_follows_cycles_and_holds_itself_only_through_one(graph, start, expected):
    from migrt.core import run_plan

    assert run_plan.everything_run(start, lambda identity: graph[identity]) == frozenset(expected)


def runs(folder, *statements):
    """`run_plan.runs_directly` on a tiny catalog, with the dependencies given as lowering would give them."""
    from migrt.core import run_plan
    from migrt.core.catalog import CatalogReader
    from migrt.sources.sqlserver import names

    snapshot, _ = tiny(folder, *statements)
    reader = CatalogReader(snapshot, names.resolve)
    return lambda identity, *dependencies: run_plan.runs_directly(
        reader, f"Db.dbo.{identity}", [f"Db.dbo.{d}" for d in dependencies])


def test_an_alias_a_later_statement_reuses_does_not_move_the_write(tmp_path):
    found = runs(
        tmp_path, TABLE.format("written"), TABLE.format("read_only"), TABLE.format("aimed"),
        TRIGGER.format("tr_written", "written", "AFTER UPDATE", "RETURN;"),
        TRIGGER.format("tr_read_only", "read_only", "AFTER UPDATE", "RETURN;"),
        TRIGGER.format("tr_aimed", "aimed", "AFTER DELETE", "RETURN;"),
        PROCEDURE.format("p", "UPDATE w SET a = 1 FROM dbo.written AS w "
                              "WHERE EXISTS (SELECT 1 FROM dbo.read_only AS w WHERE w.a = 1); "
                              "SELECT w.id FROM dbo.read_only AS w; "
                              "DELETE w FROM dbo.read_only AS r INNER JOIN dbo.aimed AS w ON w.id = r.id;"))

    assert found("p") == {"Db.dbo.tr_written", "Db.dbo.tr_aimed"}


def test_a_triggers_own_table_is_not_read_unless_its_text_reads_it(tmp_path):
    found = runs(
        tmp_path, TABLE.format("t"), "CREATE VIEW dbo.unread AS SELECT id, a AS b FROM dbo.t",
        "CREATE VIEW dbo.read_back AS SELECT id, a AS b FROM dbo.t",
        TRIGGER.format("tr_unread", "unread", "INSTEAD OF INSERT", "RETURN;"),
        TRIGGER.format("tr_read_back", "read_back", "INSTEAD OF INSERT", "SELECT id FROM dbo.read_back;"))

    assert found("tr_unread", "unread") == set()
    assert found("tr_read_back", "read_back") == {"Db.dbo.read_back"}


# ---------------------------------------------------------------- what finishing tickets would make runnable

WAITING_HEADER = "| ticket | procedures it stops | only remaining ticket for | would make runnable |"
LOWER_BOUNDS = ("the blocker lists are lower bounds (clearing one blocker can reveal another behind it), so each count of "
                "procedures gained is the most that finishing can give")
NO_PAIR = "best pair: none, no two tickets would make a procedure runnable"
PAIR_UNRECORDED = "best pair: not recorded"


def waiting_rows(text):
    """The rows of the report's table by waiting ticket."""
    lines = text.splitlines()
    at = lines.index(WAITING_HEADER)
    assert lines[at + 1] == "|---|---|---|---|"
    rows = []
    for line in lines[at + 2:]:
        if not line.startswith("|"):
            break
        rows.append(line)
    return rows


def pair_line(text):
    lines = text.splitlines()
    found = [i for i, line in enumerate(lines) if line.startswith("best pair:")]
    assert len(found) == 1 and found[0] > lines.index(WAITING_HEADER)
    return lines[found[0]]


def waiting(blockers: dict, tickets: dict, runs: dict = {}, held: tuple = ()):
    """A hand-built measurement: `runs` gives the kinds left in what a procedure runs, `held` who runs a held-out artefact."""
    behind = {p: tool.Behind(frozenset(runs.get(p, ())), p in held) for p in {*runs, *held}}
    return tool.Measurement({p: frozenset(k) for p, k in blockers.items()}, tickets, behind=behind)


def test_a_ticket_alone_gains_the_procedures_that_need_nothing_else():
    m = waiting({"one": {"x"}, "same_behind": {"x"}, "two": {"x", "y"}, "split": {"x"}, "whole_runs": set(),
                 "both": {"w"}, "done": set()},
                {"x": ("#1",), "y": ("#2",), "w": ("#3", "#4"), "z": ("#5",)},
                runs={"same_behind": {"x"}, "split": {"y"}, "whole_runs": {"z"}})

    assert {r.ticket: r.gains for r in tool.summarise(m).by_ticket} == {"#1": 2, "#2": 0, "#3": 0, "#4": 0, "#5": 1}
    assert waiting_rows(tool.report(m)) == [
        "| #1 | 4 | 3 | 2 |", "| #5 | 0 | 0 | 1 |", "| #2 | 1 | 0 | 0 |", "| #3 | 1 | 0 | 0 |", "| #4 | 1 | 0 | 0 |"]

    pair = tool.report(waiting({"two": {"x", "y"}}, {"x": ("#1",), "y": ("#2",)}))

    assert waiting_rows(pair) == ["| #1 | 1 | 0 | 0 |", "| #2 | 1 | 0 | 0 |"]
    assert pair_line(pair) == "best pair: #1 and #2 would make 1 procedures runnable, 1 of them needing both (1 pairs make 1)"


@pytest.mark.parametrize("own, behind, held", [
    (set(), set(), True),                               # whole, and it only runs a held-out artefact
    ({"a"}, set(), True),
    ({"a", "n"}, set(), False),                         # a kind no ticket has taken, in it and then in what it runs
    ({"a"}, {"n"}, False),
    (set(), {"a", "unlisted"}, False),
    ({"a", "dynamic_sql_execution"}, set(), False),     # manual work for good, even where a ticket is named for the kind
    ({"a"}, {"schema_change"}, False),
])
def test_a_procedure_that_is_never_gained_counts_for_no_ticket_and_no_pair(own, behind, held):
    m = waiting({"stopped": own, "free": {"a"}, "other": {"b"}},
                {"a": ("#1",), "b": ("#2",), "n": ("none",), "dynamic_sql_execution": ("#7",), "schema_change": ("#7",)},
                runs={"stopped": behind}, held=("stopped",) if held else ())

    gains = {r.ticket: r.gains for r in tool.summarise(m).by_ticket}

    assert gains == {**dict.fromkeys(gains, 0), "#1": 1, "#2": 1}
    assert pair_line(tool.report(m)) == (
        "best pair: #1 and #2 would make 2 procedures runnable, 0 of them needing both (1 pairs make 2)")


@pytest.mark.parametrize("none_alone, expected", [
    (False, ["#300", "#8", "#50", "#70", "#60", "#9", "#47", "none"]),
    (True, ["#300", "#8", "#50", "none", "#70", "#60", "#9", "#47"]),      # `none` is last only among equals
])
def test_rows_sort_by_gained_then_only_then_stopped_then_ticket_number(none_alone, expected):
    blockers = {"r1": set(), "r2": set(),                   # #300 gains two and stops nothing
                "p3": {"b"},                                # #8 gains one
                "p4": {"c"}, "p5": {"c"},                   # never gained: #50 is the only ticket for two
                "p9": {"g"},                                # never gained: #70 is the only ticket for one
                "p6": {"c", "d"}, "p7": {"d", "e", "f", "n"}}
    if none_alone:
        blockers["p10"] = {"n"}
    m = waiting(blockers,
                {"a": ("#300",), "b": ("#8",), "c": ("#50",), "d": ("#60",), "e": ("#9",), "f": ("#47",), "g": ("#70",),
                 "n": ("none",)},
                runs={"r1": {"a"}, "r2": {"a"}}, held=("p4", "p5", "p9"))

    assert [r.ticket for r in tool.summarise(m).by_ticket] == expected
    assert [line.split("|")[1].strip() for line in waiting_rows(tool.report(m))] == expected


@pytest.mark.parametrize("blockers, tickets, runs, expected", [
    pytest.param(                               # what each gains alone counts for the pair, and beats three needing both
        {"a": {"c"}, "b": {"c"}, "c": {"d"}, "d": {"d"}, "e": {"e", "f"}, "f": {"e", "f"}, "g": {"e", "f"}},
        {"c": ("#3",), "d": ("#4",), "e": ("#5",), "f": ("#6",)}, {},
        "#3 and #4 would make 4 procedures runnable, 0 of them needing both (1 pairs make 4)", id="most-gained"),
    pytest.param(
        {"a": {"a"}, "b": {"b"}, "c": {"h", "i"}, "d": {"h", "i"}},
        {"a": ("#1",), "b": ("#2",), "h": ("#8",), "i": ("#9",)}, {},
        "#8 and #9 would make 2 procedures runnable, 2 of them needing both (2 pairs make 2)", id="tie-needing-both"),
    pytest.param(
        {"a": {"a"}, "b": {"b"}, "c": {"c"}}, {"a": ("#100",), "b": ("#47",), "c": ("#9",)}, {},
        "#9 and #47 would make 2 procedures runnable, 0 of them needing both (3 pairs make 2)", id="tie-lower-numbers"),
    pytest.param(
        {"a": {"a"}}, {"a": ("#87", "#47")}, {},
        "#47 and #87 would make 1 procedures runnable, 1 of them needing both (1 pairs make 1)", id="kind-waits-for-two"),
    pytest.param(
        {"a": {"a"}, "b": set()}, {"a": ("#12",), "b": ("#11",)}, {"a": {"b"}, "b": {"b"}},
        "#11 and #12 would make 2 procedures runnable, 1 of them needing both (1 pairs make 2)", id="only-in-what-is-run"),
    pytest.param({"a": {"a", "b", "c"}}, {"a": ("#1",), "b": ("#2",), "c": ("#3",)}, {}, None, id="three-needed"),
    pytest.param({"a": {"a"}, "b": {"a"}}, {"a": ("#1",)}, {}, None, id="one-ticket-open"),
    pytest.param({"a": {"a"}, "b": {"n"}}, {"a": ("#1",), "n": ("none",)}, {}, None, id="none-is-not-a-ticket"),
    pytest.param({"a": {"a"}}, {"a": ("#1",), "gone": ("#2",)}, {}, None, id="a-ticket-nothing-waits-for-is-not-open"),
    pytest.param({"a": set()}, {}, {}, None, id="nothing-left"),
])
def test_the_best_pair_of_open_tickets_is_named_below_the_table(blockers, tickets, runs, expected):
    text = tool.report(waiting(blockers, tickets, runs=runs))

    assert pair_line(text) == (NO_PAIR if expected is None else f"best pair: {expected}")


def test_the_report_says_the_blocker_lists_are_lower_bounds():
    assert LOWER_BOUNDS in tool.report(waiting({"a": {"x"}}, {"x": ("#1",)})).splitlines()


def test_a_reloaded_measurement_prints_the_same_table_and_pair():
    m = waiting({"a": set(), "b": {"x"}, "c": {"x"}}, {"x": ("#1",), "y": ("#2",)}, runs={"a": {"y"}}, held=("c",))
    rows = ["| #1 | 2 | 2 | 1 |", "| #2 | 0 | 0 | 1 |"]
    pair = "best pair: #1 and #2 would make 2 procedures runnable, 0 of them needing both (1 pairs make 2)"

    saved = json.loads(tool.to_json(m))
    again = tool.from_json(json.dumps(saved))

    assert saved["behind"] == {"a": {"kinds": ["y"], "held_out": False}, "c": {"kinds": [], "held_out": True}}
    assert again == m
    for text in (tool.report(m), tool.report(again), tool.report(tool.on_the_basis_of(again, m.scope, made_up_members()))):
        assert waiting_rows(text) == rows and pair_line(text) == pair


def test_a_file_without_what_is_run_says_not_recorded():
    saved = json.loads(tool.to_json(waiting({"a": {"x"}, "b": {"y"}}, {"x": ("#1",), "y": ("#2",)})))
    del saved["behind"]

    older = tool.from_json(json.dumps(saved))

    for unrecorded in (older, tool.from_json(tool.to_json(older))):
        assert unrecorded.behind is None
        assert [r.gains for r in tool.summarise(unrecorded).by_ticket] == [None, None]
        text = tool.report(unrecorded)
        assert waiting_rows(text) == ["| #1 | 1 | 1 | not recorded |", "| #2 | 1 | 1 | not recorded |"]
        assert pair_line(text) == PAIR_UNRECORDED


def test_a_measurement_cut_from_the_whole_corpus_says_not_recorded(tmp_path):
    snapshot, members = one_runnable_of_three(tmp_path)

    cut = tool.on_the_basis_of(tool.measure(snapshot, scope="all", members=members), "development", members)

    rows = waiting_rows(tool.report(cut))
    assert rows and all(line.endswith("| not recorded |") for line in rows)
    assert pair_line(tool.report(cut)) == PAIR_UNRECORDED


def test_measure_fills_what_each_procedure_runs_without_naming_it(tmp_path):
    snapshot, members = tiny(
        tmp_path, TABLE.format("t"), LOOPING.format("looping"),
        PROCEDURE.format("calls", "SELECT dbo.looping(a) AS x FROM dbo.t"),                  # whole
        PROCEDURE.format("mixed", "SELECT dbo.looping(a) AS x FROM dbo.t; " + JUMPS),       # not whole
        PROCEDURE.format("alone", "SELECT id FROM dbo.t"))

    found = tool.measure(snapshot, members=members)

    left = frozenset(LOOPING_LEFT.split(", "))
    assert found.behind["Db.dbo.calls"] == found.behind["Db.dbo.mixed"] == tool.Behind(left)
    assert found.behind.get("Db.dbo.alone", tool.Behind()) == tool.Behind()
    assert left <= set(found.tickets) and all(found.tickets[kind] for kind in left)
    saved = tool.to_json(found)
    assert all(set(entry) == {"kinds", "held_out"} for entry in json.loads(saved)["behind"].values())
    assert "looping" not in saved


def test_measure_gives_a_ticket_that_stops_only_what_is_run_a_row(tmp_path):
    (tmp_path / "own").mkdir()
    (tmp_path / "behind").mkdir()
    snapshot, members = tiny(tmp_path / "own", TABLE.format("t"),
                             PROCEDURE.format("p", "SELECT id, SOUNDEX('x') AS b FROM dbo.t"))
    own = tool.measure(snapshot, members=members)
    snapshot, members = tiny(tmp_path / "behind", TABLE.format("t"),
                             "CREATE VIEW dbo.sounds AS SELECT id, SOUNDEX('x') AS b FROM dbo.t",
                             PROCEDURE.format("p", "SELECT id, b FROM dbo.sounds"))

    found = tool.measure(snapshot, members=members)

    assert whole(found) == {"p"}
    waits = found.tickets["opaque_fragment"]
    assert waits == own.tickets["opaque_fragment"] and len(waits) == 1 and waits != ("none",)
    assert waiting_rows(tool.report(found)) == [f"| {waits[0]} | 0 | 0 | 1 |"]


def test_measure_marks_who_runs_a_held_out_artefact_and_gains_none_of_them(tmp_path):
    snapshot, members = held_out_catalog(tmp_path)

    found = tool.measure(snapshot, members=members)

    assert found.behind["Db.dbo.both"] == tool.Behind(frozenset({"opaque_fragment"}), True)
    assert found.behind["Db.dbo.fires"] == tool.Behind(held_out=True)
    assert found.behind["Db.dbo.far"].held_out and not {"declare_label", "jump"} & found.behind["Db.dbo.far"].kinds
    rows = tool.summarise(found).by_ticket
    assert rows and [r.gains for r in rows] == [0] * len(rows)
    assert pair_line(tool.report(found)) == NO_PAIR


def test_a_blocker_refused_with_no_ticket_is_never_gained_though_its_kind_has_one_elsewhere(tmp_path, monkeypatch):
    """Tickets are collected by kind, so one refusal's ticket must not stand in for a refusal that has none."""
    from migrt.targets.pyspark import generator

    real = generator.generate

    def stripped(artefact, *args, **kwargs):
        result = real(artefact, *args, **kwargs)
        if artefact.identity.startswith("Db.dbo.bare"):
            result.manual_items[:] = [dataclasses.replace(item, waits_for=()) for item in result.manual_items]
        return result

    monkeypatch.setattr(generator, "generate", stripped)
    converts = "DECLARE @d datetime2(3) = '2020-01-01'; INSERT INTO dbo.dt (id, at) VALUES (1, @d);"
    snapshot, members = tiny(
        tmp_path, "CREATE TABLE dbo.dt (id int NOT NULL, at datetime NULL)",
        PROCEDURE.format("ticketed", converts), PROCEDURE.format("bare", converts),
        PROCEDURE.format("over_bare", "EXEC dbo.bare"))

    found = tool.measure(snapshot, members=members)

    assert found.tickets["implicit_convert"] == ("#87",)
    assert {r.ticket: r.gains for r in tool.summarise(found).by_ticket} == {"#87": 1}             # `ticketed` alone
    again = tool.from_json(tool.to_json(found))
    assert {r.ticket: r.gains for r in tool.summarise(again).by_ticket} == {"#87": 1}


def test_a_write_through_a_held_out_view_is_not_followed_into_what_it_selects_from(tmp_path):
    snapshot, members = tiny(
        tmp_path, TABLE.format("t"), "CREATE VIEW dbo.vSecretWritten AS SELECT id, a FROM dbo.t",
        TRIGGER.format("tr", "t", "AFTER INSERT", JUMPS),
        PROCEDURE.format("p", "INSERT INTO dbo.vSecretWritten (id, a) VALUES (1, 2);"),
        sets={"vSecretWritten": membership.HOLD_OUT})

    found = tool.measure(snapshot, members=members)

    assert found.behind["Db.dbo.p"] == tool.Behind(held_out=True)
