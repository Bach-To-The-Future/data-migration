"""`tools/corpus_blockers.py`: how far the corpus procedures and triggers are from generating whole, as numbers every ticket
report quotes before and after.

The logic is checked on small inputs; the corpus numbers are pinned here, so a ticket that changes them changes this file in
the same pull request, and the change is the ticket's "before and after". Whole procedures can never exceed the ceiling:
a procedure with dynamic SQL or a schema change stays manual work for good."""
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
PINNED = {"procedures": 62, "root_blockers": 379, "at_most_1": 12, "at_most_3": 27, "whole": 1, "ceiling": 50}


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


# ---------------------------------------------------------------- the corpus

@pytest.mark.slow
def test_the_corpus_numbers_are_the_ones_the_tickets_report_against(corpus_with_batches):
    s = tool.summarise(tool.measure(corpus_with_batches))

    assert {"procedures": s.procedures, "root_blockers": s.root_blockers, "at_most_1": s.at_most_1,
            "at_most_3": s.at_most_3, "whole": s.whole, "ceiling": s.ceiling} == PINNED


# ---------------------------------------------------------------- the project, not the artefact alone

# Measured with every artefact alone (the tool's first form, `project=False`): a read of a corpus view and a call to a corpus function
# counted as blockers. A project run generates them all and imports each, so the numbers a ticket reports are with the project.
ISOLATED = {"procedures": 62, "root_blockers": 381, "at_most_1": 12, "at_most_3": 26, "whole": 0, "ceiling": 50}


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
