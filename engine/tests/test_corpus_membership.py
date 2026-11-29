"""The release hold-out and the two halves of the development corpus (issue #38, ADR 0027): the selection rule, the frozen
record of the one selection, and the filter measurement tools and corpus-wide tests use.

The rule is tested on made-up artefacts. The committed corpus is checked against the frozen record: running the rule again
gives the same sets."""
import collections
import hashlib
import json
import pathlib

import pytest

from membership_helpers import MEMBERS, membership

pytest_plugins = ["pytester"]

ROOT = pathlib.Path(__file__).resolve().parents[2]


def entries(corpus: str, type_: str, count: int, database: str = "Db") -> list[dict]:
    return [{"corpus": corpus, "database": database, "type": type_, "name": f"dbo.{corpus}_{type_}_{i}"} for i in range(count)]


def made_up() -> list[dict]:
    return (entries("public", "stored_procedure", 52) + entries("public", "view", 23) + entries("public", "function", 13)
            + entries("public", "trigger", 10) + entries("sample", "stored_procedure", 17) + entries("sample", "view", 4)
            + entries("sample", "batch", 4) + entries("sample", "agent_job", 1))


def counted(chosen: dict[str, str], found: list[dict], set_: str) -> collections.Counter:
    return collections.Counter(e["type"] for e in found if chosen[membership.name_of(e)] == set_)


# ---------------------------------------------------------------- the rule

def test_the_hold_out_is_a_third_of_the_public_artefacts_of_each_type():
    found = made_up()
    chosen = membership.select(found)

    assert counted(chosen, found, membership.HOLD_OUT) == {"stored_procedure": 17, "view": 8, "function": 4, "trigger": 3}
    assert all(e["corpus"] == "public" for e in found if chosen[membership.name_of(e)] == membership.HOLD_OUT)


@pytest.mark.parametrize("count, held", [(0, 0), (1, 0), (2, 1), (3, 1), (4, 1), (5, 2), (6, 2)])
def test_a_type_gives_up_its_third_rounded_to_the_nearest_whole_number(count, held):
    chosen = membership.select(entries("public", "view", count))

    assert sum(s == membership.HOLD_OUT for s in chosen.values()) == held


def test_the_rest_is_halved_by_type_and_an_odd_one_goes_to_the_benchmark_half():
    found = made_up()
    chosen = membership.select(found)
    tuning, benchmark = counted(chosen, found, membership.TUNING), counted(chosen, found, membership.BENCHMARK)

    # the rest by type: procedures 35 + 17, views 15 + 4, functions 9, triggers 7, batches 4, the agent job 1
    assert tuning == {"stored_procedure": 26, "view": 9, "function": 4, "trigger": 3, "batch": 2}
    assert benchmark == {"stored_procedure": 26, "view": 10, "function": 5, "trigger": 4, "batch": 2, "agent_job": 1}
    assert len(chosen) == len(found)


def test_the_members_are_those_with_the_lowest_hashes_of_their_names():
    found = entries("public", "view", 9)

    def hashed(label, e):
        return hashlib.sha256(f"{label}\n{e['database']}.{e['name']}".casefold().encode()).hexdigest()

    chosen = membership.select(found)
    held = sorted(found, key=lambda e: hashed("release-hold-out", e))[:3]
    rest = sorted((e for e in found if e not in held), key=lambda e: hashed("tuning-benchmark", e))

    assert {n for n, s in chosen.items() if s == membership.HOLD_OUT} == {membership.name_of(e) for e in held}
    assert {n for n, s in chosen.items() if s == membership.TUNING} == {membership.name_of(e) for e in rest[:3]}


def test_the_selection_does_not_depend_on_the_order_the_artefacts_come_in_or_the_case_of_their_names():
    found = made_up()
    chosen = membership.select(found)
    upper = [{**e, "name": e["name"].upper()} for e in reversed(found)]

    assert membership.select(list(reversed(found))) == chosen
    assert {n.casefold(): s for n, s in membership.select(upper).items()} == {n.casefold(): s for n, s in chosen.items()}


def test_two_artefacts_with_one_name_are_refused():
    twice = entries("public", "view", 1) + [{"corpus": "public", "database": "db", "type": "function", "name": "DBO.public_view_0"}]

    with pytest.raises(membership.MembershipError, match="same name"):
        membership.select(twice)


# ---------------------------------------------------------------- made once, then read

def test_the_selection_is_written_once_and_never_overwritten(tmp_path):
    path = tmp_path / "membership.json"
    membership.select_once(made_up(), path)
    first = path.read_bytes()

    with pytest.raises(membership.MembershipError, match="made once"):
        membership.select_once(made_up(), path)
    assert path.read_bytes() == first
    assert membership.read_record(path) == membership.select(made_up())


def test_each_artefact_takes_its_set_from_the_record_and_one_the_record_lacks_is_refused():
    found = made_up()
    record = membership.select(found)
    membership.assign(found, record)

    assert all(e["set"] == record[membership.name_of(e)] for e in found)
    with pytest.raises(membership.MembershipError, match="not in the record"):
        membership.assign(found + entries("public", "view", 1, database="Other"), record)
    with pytest.raises(membership.MembershipError, match="no longer in the corpus"):
        membership.assign(made_up()[1:], record)


# ---------------------------------------------------------------- the filter

def filter_of(sets: dict[str, tuple[str, str]]):
    return membership.Membership([{"corpus": "public", "database": n.split(".")[0], "type": t, "name": n.split(".", 1)[1],
                                   "set": s} for n, (t, s) in sets.items()])


def some():
    return filter_of({"Db.dbo.held": ("view", membership.HOLD_OUT), "Db.dbo.tuned": ("view", membership.TUNING),
                      "Db.dbo.measured": ("view", membership.BENCHMARK),
                      "RetailSample.dedup": ("batch", membership.HOLD_OUT)})


def test_an_artefact_is_looked_up_by_its_catalog_identity_whatever_its_case():
    found = some()

    assert found.set_of("db.DBO.Held") == membership.HOLD_OUT
    assert found.set_of("batch:batches/dedup.sql") == membership.HOLD_OUT


def test_an_artefact_the_manifest_does_not_know_is_refused_never_taken_for_development():
    with pytest.raises(membership.MembershipError, match="not in the manifest"):
        some().set_of("Db.dbo.unknown")


@pytest.mark.parametrize("scope, held, tuned", [("development", False, True), ("hold-out", True, False), ("all", True, True)])
def test_each_scope_takes_its_artefacts(scope, held, tuned):
    found = some()

    assert (found.within("Db.dbo.held", scope), found.within("Db.dbo.tuned", scope)) == (held, tuned)


def test_a_report_of_failures_names_no_held_out_artefact_and_says_how_many_it_withheld():
    shown = some().shown({"Db.dbo.held": ["a secret detail"], "Db.dbo.tuned": ["a plain detail"]})

    assert shown["Db.dbo.tuned"] == ["a plain detail"]
    text = json.dumps(shown)
    assert "held" not in text.replace("hold-out", "").replace("withheld", "") and "secret" not in text
    assert "1" in shown[membership.WITHHELD]
    assert some().shown({}) == {}


def test_an_error_while_working_on_a_held_out_artefact_is_reraised_without_its_name_or_detail():
    with pytest.raises(AssertionError) as caught:
        with some().withheld("Db.dbo.held"):
            raise KeyError("Db.dbo.held broke on a secret detail")

    assert "Db.dbo.held" not in str(caught.value) and "secret" not in str(caught.value)
    assert "KeyError" in str(caught.value) and caught.value.__suppress_context__
    with pytest.raises(KeyError):
        with some().withheld("Db.dbo.tuned"):
            raise KeyError("Db.dbo.tuned broke")


# ---------------------------------------------------------------- the committed corpus

def manifest() -> list[dict]:
    return json.loads((ROOT / "corpus" / "manifest.json").read_text(encoding="utf-8"))["artefacts"]


def test_running_the_selection_again_on_the_corpus_gives_the_recorded_sets():
    """If this fails because the corpus gained artefacts, the selection is not run again over what it already chose: the hold-out is
    only enlarged, and the record changed by an explicit decision (spec, "The release hold-out"; ADR 0027)."""
    record = membership.read_record()
    again = membership.select(manifest())

    assert sum(again.get(n) != s for n, s in record.items()) == 0 and len(again) == len(record)


def test_the_manifest_records_each_artefact_s_set():
    record = membership.read_record()
    found = manifest()

    assert sum(e.get("set") != record.get(membership.name_of(e)) for e in found) == 0
    assert len(record) == len(found)


def test_the_corpus_hold_out_is_about_a_third_of_the_public_artefacts():
    held = collections.Counter(e["type"] for e in manifest() if e["set"] == membership.HOLD_OUT)

    assert held == {"stored_procedure": 17, "view": 8, "function": 4, "trigger": 3}
    assert not any(e["corpus"] == "sample" and e["set"] == membership.HOLD_OUT for e in manifest())


# ---------------------------------------------------------------- nothing used in development reports on a held-out artefact

def named():
    return filter_of({"Db.sales.uspHeldProcedure": ("stored_procedure", membership.HOLD_OUT),
                      "Db.sales.Customers": ("view", membership.HOLD_OUT),
                      "Db.sales.uspTunedProcedure": ("stored_procedure", membership.TUNING)})


@pytest.mark.parametrize("text", ["Db.sales.uspHeldProcedure failed", "in SALES.USPHELDPROCEDURE line 3",
                                  "[sales].[uspHeldProcedure]", "EXEC uspHeldProcedure", "db.sales.customers"])
def test_text_that_names_a_held_out_artefact_is_recognised(text):
    assert named().mentions_held_out(text)


@pytest.mark.parametrize("text", ["sales.uspTunedProcedure failed", "uspHeldProcedureTwo", "the Customers table",
                                  "Db.other.Customers", "sales.CustomersArchive"])
def test_text_that_names_none_is_left_alone(text):
    """A bare name that could be a table's is searched for only with its schema."""
    assert not named().mentions_held_out(text)


class Report:
    def __init__(self, longrepr, sections=()):
        self.longrepr, self.sections = longrepr, list(sections)


@pytest.mark.parametrize("report", [Report("assert 0 == 1: Db.sales.uspHeldProcedure has a secret detail"),
                                    Report("assert False", [("Captured stdout call", "sales.uspHeldProcedure: secret detail")])])
def test_a_failure_report_that_names_one_is_withheld_whole(report):
    named().withhold(report)

    assert "withheld" in report.longrepr and report.sections == []
    assert "secret" not in report.longrepr and "uspHeldProcedure" not in report.longrepr


def test_a_failure_report_that_names_none_is_kept():
    report = Report("assert 0 == 1: sales.uspTunedProcedure", [("Captured stdout call", "detail")])

    named().withhold(report)

    assert report.longrepr == "assert 0 == 1: sales.uspTunedProcedure" and report.sections


def test_the_suite_withholds_a_failing_test_s_output_that_names_one(pytester):
    held = next(e for e in MEMBERS.entries if e["set"] == membership.HOLD_OUT)
    pytester.makeconftest("import sys\n"
                          f"sys.path.insert(0, {str(ROOT / 'engine' / 'tests')!r})\n"
                          "from membership_helpers import pytest_runtest_makereport\n")
    pytester.makepyfile("def test_fails():\n"
                        f"    print('printed about {membership.name_of(held)}')\n"
                        f"    assert False, 'secret detail of {membership.name_of(held)}'\n")

    outcome = pytester.runpytest_subprocess("-p", "no:cacheprovider")

    text = outcome.stdout.str() + outcome.stderr.str()
    outcome.assert_outcomes(failed=1)
    assert "withheld" in text
    assert "secret detail" not in text and not MEMBERS.mentions_held_out(text)


def lines_naming_a_held_out_artefact(paths) -> list[str]:
    """`file:line` for every line that names one. The name is left out: whoever opens the line sees it."""
    return [f"{path.relative_to(ROOT).as_posix()}:{number}" for path in sorted(paths)
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
            if MEMBERS.mentions_held_out(line)]


def test_no_engine_test_names_a_held_out_artefact():
    assert lines_naming_a_held_out_artefact((ROOT / "engine" / "tests").rglob("*.py")) == []


def test_no_document_about_the_corpus_reports_on_a_held_out_artefact_by_name():
    assert lines_naming_a_held_out_artefact((ROOT / "docs" / "corpus").rglob("*.md")) == []
