"""`tools/generation_snapshot.py`: two captures of what generation produces are the same byte for byte, or every difference
is reported. A capture in which an artefact failed to generate, unless the failure is a recorded expected one, is a failed
capture, and a failed or unfinished capture is refused, never compared: two captures of errors read the same whatever
generation does.

The comparison needs no server, so it runs on the host. The capture half runs in the sandbox toolbox against the corpus."""
import dataclasses
import importlib.util
import json
import pathlib
import re

import pytest

from membership_helpers import membership

TOOL = pathlib.Path(__file__).resolve().parents[2] / "tools" / "generation_snapshot.py"
spec = importlib.util.spec_from_file_location("generation_snapshot", TOOL)
assert spec is not None and spec.loader is not None
snapshot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(snapshot)


def capture(directory: pathlib.Path, files: dict[str, bytes], index: dict[str, str] | None = None,
            scope: str | None = "development") -> pathlib.Path:
    """A finished capture holding `files`: unless `index` says otherwise, every JSON file is an artefact that generated."""
    directory.mkdir()
    if index is None:
        index = {name[:-len(".json")]: "generated" for name in files if name.endswith(".json")}
    for name, content in files.items():
        (directory / name).write_bytes(content)
    (directory / snapshot.INDEX).write_text(json.dumps(index), encoding="utf-8")
    if scope is not None:
        (directory / snapshot.SCOPE_FILE).write_text(scope + "\n", encoding="utf-8", newline="\n")
    return directory


def of_states(directory: pathlib.Path, states: dict[str, str | None]) -> pathlib.Path:
    """A capture of artefacts by what happened to each: None where it generated, otherwise its error."""
    files = {snapshot.record_name(i): json.dumps({"error": e} if e else {"file": {}}).encode() for i, e in states.items()}
    return capture(directory, files, {i: "error" if e else "generated" for i, e in states.items()})


def refused(a: pathlib.Path, b: pathlib.Path, expected: dict | None = None) -> str:
    with pytest.raises(snapshot.CaptureRefused) as caught:
        snapshot.compare(a, b, expected or {})
    return str(caught.value)


# ---------------------------------------------------------------- comparing two good captures

def test_two_captures_with_the_same_files_are_the_same(tmp_path):
    a = capture(tmp_path / "a", {"x.json": b'{"a": 1}\n'})
    b = capture(tmp_path / "b", {"x.json": b'{"a": 1}\n'})

    assert snapshot.compare(a, b, {}) == []
    assert snapshot.main(["compare", str(a), str(b)]) == 0


def test_a_changed_file_is_reported_with_its_name_and_the_line_that_changed(tmp_path):
    a = capture(tmp_path / "a", {"x.json": b'{\n "text": "def f(ss):"\n}\n'})
    b = capture(tmp_path / "b", {"x.json": b'{\n "text": "def g(ss):"\n}\n'})

    [difference] = snapshot.compare(a, b, {})

    assert "x.json" in difference
    assert 'def f(ss)' in difference and 'def g(ss)' in difference
    assert snapshot.main(["compare", str(a), str(b)]) == 1


def test_a_file_in_only_one_capture_is_reported_whichever_it_is(tmp_path):
    index = {"both": "generated"}
    a = capture(tmp_path / "a", {"both.json": b"1\n", "only_a.json": b"1\n"}, index)
    b = capture(tmp_path / "b", {"both.json": b"1\n", "only_b.json": b"1\n"}, index)

    differences = snapshot.compare(a, b, {})

    assert len(differences) == 2
    assert any("only_a.json" in d and "only in" in d for d in differences)
    assert any("only_b.json" in d and "only in" in d for d in differences)


def test_a_difference_in_line_endings_alone_is_still_a_difference(tmp_path):
    a = capture(tmp_path / "a", {"x.json": b"one\ntwo\n"})
    b = capture(tmp_path / "b", {"x.json": b"one\r\ntwo\r\n"})

    [difference] = snapshot.compare(a, b, {})

    assert "x.json" in difference and "bytes" in difference


def test_every_difference_is_reported_not_only_the_first(tmp_path):
    a = capture(tmp_path / "a", {"1.json": b"a\n", "2.json": b"a\n", "3.json": b"a\n"})
    b = capture(tmp_path / "b", {"1.json": b"b\n", "2.json": b"a\n", "3.json": b"c\n"})

    differences = snapshot.compare(a, b, {})

    assert [name for name in ("1.json", "2.json", "3.json") if any(name in d for d in differences)] == ["1.json", "3.json"]


def test_comparing_a_directory_that_does_not_exist_is_an_error_not_an_empty_match(tmp_path):
    a = capture(tmp_path / "a", {"x.json": b"1\n"})

    with pytest.raises(SystemExit):
        snapshot.main(["compare", str(a), str(tmp_path / "missing")])


# ---------------------------------------------------------------- what makes a capture a failed one

ERROR = "TypeError: something is missing"
LISTED = {"Db.dbo.broken": {"error": "something is missing", "why": "a test's expected failure"}}


@pytest.mark.parametrize("states, expected, said", [
    ({}, {}, "no artefact was captured"),
    ({"Db.dbo.a": ERROR, "Db.dbo.b": ERROR}, {}, "every one of the 2"),
    ({"Db.dbo.broken": ERROR}, LISTED, "every one of the 1"),                     # expected, and still nothing generated
    ({"Db.dbo.a": None, "Db.dbo.b": ERROR}, {}, "Db.dbo.b failed to generate"),
    ({"Db.dbo.a": None, "Db.dbo.b": ERROR}, LISTED, "Db.dbo.b failed to generate"),
    ({"Db.dbo.a": None, "Db.dbo.broken": "KeyError: another thing"}, LISTED, "a different error"),
    ({"Db.dbo.a": None, "Db.dbo.broken": None}, LISTED, "remove it from the list"),
])
def test_a_capture_with_a_failure_that_is_not_the_expected_one_is_failed(tmp_path, states, expected, said):
    found = snapshot.problems_of(of_states(tmp_path / "a", states), expected)

    assert any(said in problem for problem in found), found


@pytest.mark.parametrize("states", [
    {"Db.dbo.a": None},
    {"Db.dbo.a": None, "Db.dbo.broken": ERROR},                 # the recorded failure, with the recorded error
])
def test_a_capture_whose_only_failures_are_the_expected_ones_is_good(tmp_path, states):
    assert snapshot.problems_of(of_states(tmp_path / "a", states), LISTED) == []


def test_an_expected_failure_of_an_artefact_the_capture_does_not_hold_says_nothing(tmp_path):
    assert snapshot.problems_of(of_states(tmp_path / "a", {"Db.dbo.a": None}), LISTED) == []


@pytest.mark.parametrize("side", [0, 1])
def test_a_failed_capture_is_refused_on_either_side(tmp_path, side):
    good = of_states(tmp_path / "good", {"Db.dbo.a": None, "Db.dbo.b": None})
    failed = of_states(tmp_path / "failed", {"Db.dbo.a": None, "Db.dbo.b": ERROR})
    pair = [good, good]
    pair[side] = failed

    message = refused(pair[0], pair[1])

    assert "Db.dbo.b failed to generate" in message and str(failed) in message


def test_two_identical_captures_with_one_unexpected_failure_are_refused(tmp_path):
    states: dict[str, str | None] = {"Db.dbo.a": None, "Db.dbo.b": ERROR}

    refused(of_states(tmp_path / "a", states), of_states(tmp_path / "b", states))


@pytest.mark.parametrize("expected", [{}, LISTED])
def test_two_captures_of_only_errors_never_compare_as_identical(tmp_path, expected, capsys):
    states: dict[str, str | None] = {"Db.dbo.broken": ERROR}
    a, b = of_states(tmp_path / "a", states), of_states(tmp_path / "b", states)

    assert "every one of the 1" in refused(a, b, expected)
    assert snapshot.main(["compare", str(a), str(b)]) == 2
    assert "identical" not in capsys.readouterr().out


def test_an_empty_capture_is_not_the_same_as_another_empty_one(tmp_path):
    a, b = capture(tmp_path / "a", {}), capture(tmp_path / "b", {})

    assert "no artefact was captured" in refused(a, b)


def test_a_capture_that_did_not_finish_is_refused(tmp_path):
    good = of_states(tmp_path / "good", {"Db.dbo.a": None})
    unfinished = of_states(tmp_path / "unfinished", {"Db.dbo.a": None})
    (unfinished / snapshot.INDEX).unlink()

    assert "did not finish" in refused(good, unfinished)


def test_a_capture_missing_the_record_of_an_artefact_it_lists_is_refused(tmp_path):
    good = of_states(tmp_path / "good", {"Db.dbo.a": None})
    short = of_states(tmp_path / "short", {"Db.dbo.a": None})
    (short / snapshot.record_name("Db.dbo.a")).unlink()

    assert "no record" in refused(good, short)


@pytest.mark.parametrize("content", [
    '{"expected_failures": {"Db.dbo.a": {"error": "x"}}}', '{"expected_failures": {"Db.dbo.a": {"why": "y"}}}',
    '{"expected_failures": {"Db.dbo.a": {"error": "", "why": "y"}}}'])
def test_each_expected_failure_records_its_error_and_why_it_is_expected(tmp_path, content):
    path = tmp_path / "expected.json"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(ValueError, match="error.*why"):
        snapshot.expected_failures(path)


def test_the_committed_list_of_expected_failures_is_empty():
    """Every development-corpus artefact generates today. Adding one here is a decision, with its reason."""
    assert snapshot.expected_failures() == {}


def test_a_capture_starts_in_an_empty_directory(tmp_path):
    """One that stopped half way over an earlier run's files would otherwise read as a finished capture."""
    earlier = of_states(tmp_path / "a", {"Db.dbo.a": None})

    with pytest.raises(snapshot.CaptureFailed, match="not empty"):
        snapshot.capture(earlier)
    assert (earlier / snapshot.INDEX).exists()                      # nothing of it was touched


# ---------------------------------------------------------------- the development corpus is what is captured (issue #38)

def some_members():
    return membership.Membership([{"corpus": "public", "database": "Db", "type": "view", "name": f"dbo.{n}", "set": s}
                                  for n, s in (("held", membership.HOLD_OUT), ("tuned", membership.TUNING))])


@pytest.mark.parametrize("scope, expected", [("development", ["Db.dbo.tuned"]), ("hold-out", ["Db.dbo.held"]),
                                             ("all", ["Db.dbo.held", "Db.dbo.tuned"])])
def test_a_capture_takes_the_artefacts_of_its_scope(scope, expected):
    assert snapshot.chosen(["Db.dbo.held", "Db.dbo.tuned"], some_members(), scope) == expected


def test_only_the_release_review_option_captures_the_hold_out():
    assert snapshot.arguments(["capture", "out"]).release_review is None
    assert snapshot.arguments(["capture", "out", "--release-review", "all"]).release_review == "all"
    with pytest.raises(SystemExit):
        snapshot.arguments(["capture", "out", "--release-review", "development"])


def test_captures_of_different_artefacts_are_refused_before_any_artefact_is_named(tmp_path):
    """An earlier capture of the whole corpus against one of the development corpus would list every held-out artefact, as
    files only one of them holds or as failures."""
    earlier = capture(tmp_path / "a", {"Db.dbo.held.json": b'{"error": "x"}'}, {"Db.dbo.held": "error"}, scope=None)
    now = capture(tmp_path / "b", {"Db.dbo.tuned.json": b"{}"})

    for message in (refused(earlier, now), refused(earlier, earlier)):
        assert "Db.dbo" not in message and "capture" in message


# ---------------------------------------------------------------- the capture half, against the corpus

@pytest.mark.slow
def test_every_artefact_of_the_development_corpus_is_generated_in_a_capture(tmp_path):
    """The capture half calls into the engine, which can change under it."""
    snapshot.capture(tmp_path / "capture")

    index = json.loads((tmp_path / "capture" / snapshot.INDEX).read_text(encoding="utf-8"))
    failed = sum(state != "generated" for state in index.values())
    assert len(index) > 50 and failed == 0


@pytest.mark.slow
def test_the_capture_command_fails_when_one_artefact_does(tmp_path, monkeypatch, capsys):
    from migrt import engine

    real = engine._generate_artefact
    broken = "RetailSample.sales.vOrderTotals"

    def failing(snapshot_, identity, *args):
        if identity == broken:
            raise RuntimeError("a failure made for the test")
        return real(snapshot_, identity, *args)

    monkeypatch.setattr(engine, "_generate_artefact", failing)

    code = snapshot.main(["capture", str(tmp_path / "capture")])

    said = capsys.readouterr().out
    assert code == 1 and "failed capture" in said and f"{broken} failed to generate" in said
    assert "a failure made for the test" in said
    refused(tmp_path / "capture", tmp_path / "capture")


# ---------------------------------------------------------------- every kind of artefact is captured, the batches too

@pytest.mark.slow
def test_1_a_capture_holds_every_generated_artefact_and_a_change_to_a_batch_s_code_is_a_difference(tmp_path,
                                                                                                   monkeypatch):
    from migrt import engine

    # What the corpus holds, from its manifest and its folder of batch scripts, less the release hold-out.
    entries = json.loads(membership.MANIFEST.read_text(encoding="utf-8"))["artefacts"]
    held = {e["name"] for e in entries if e["set"] == membership.HOLD_OUT}
    schema_objects = {f"{e['database']}.{e['name']}".casefold() for e in entries
                      if e["tier"] == "converted" and e["type"] != "batch" and e["set"] != membership.HOLD_OUT}
    folder = TOOL.parents[1] / "corpus" / "sample" / "artefacts" / "batches"
    batches = sorted(p.stem for p in folder.glob("*.sql") if p.stem not in held)
    assert len(batches) >= 4

    snapshot.capture(tmp_path / "before")

    index = json.loads((tmp_path / "before" / snapshot.INDEX).read_text(encoding="utf-8"))
    captured = {i.removeprefix("batch:").rpartition("/")[2].removesuffix(".sql"): i
                for i in index if i.startswith("batch:")}
    assert sorted(captured) == batches, sorted(captured)
    assert {i.casefold() for i in index if not i.startswith("batch:")} == schema_objects
    assert "RetailSample.sales.vOrderTotals" in index                  # a key of an artefact captured before, as it was
    for identity in captured.values():
        record = json.loads((tmp_path / "before" / snapshot.record_name(identity)).read_text(encoding="utf-8"))
        assert index[identity] == "generated" and record["file"]["text"].strip(), identity

    changed = captured["load_price_staging"]
    real = engine._generate_artefact

    def generating_other_code(snapshot_, identity, *args):
        built = real(snapshot_, identity, *args)
        if identity != changed:
            return built
        file = dataclasses.replace(built.file, text=built.file.text + "# a change made for the test\n")
        return dataclasses.replace(built, file=file)

    monkeypatch.setattr(engine, "_generate_artefact", generating_other_code)
    snapshot.capture(tmp_path / "after")

    [difference] = snapshot.compare(tmp_path / "before", tmp_path / "after")
    assert difference.startswith(snapshot.record_name(changed)), difference
    assert snapshot.main(["compare", str(tmp_path / "before"), str(tmp_path / "after")]) == 1


# ---------------------------------------------------------------- a capture that misses an artefact is a failed one

def extracting_without(monkeypatch, lost: list[str], renamed: dict[str, str] | None = None) -> None:
    """The extraction, with the artefacts in `lost` gone from it and those in `renamed` under another identity, as when a
    file of the corpus is deleted or renamed."""
    from migrt.sources.sqlserver import extractor

    real = extractor.build
    gone = {i.casefold() for i in lost}
    other = {old.casefold(): new for old, new in (renamed or {}).items()}

    def build(*args, **kwargs):
        found = real(*args, **kwargs)
        objects = tuple(dataclasses.replace(o, identity=other.get(o.identity.casefold(), o.identity))
                        for o in found.objects if o.identity.casefold() not in gone)
        assert len(objects) == len(found.objects) - sum(o.identity.casefold() in gone for o in found.objects)
        return dataclasses.replace(found, objects=objects)

    monkeypatch.setattr(extractor, "build", build)


def a_trigger(held_out: bool) -> tuple[str, str]:
    """One trigger of the manifest (nothing imports a trigger): its name, and its catalog identity."""
    entries = json.loads(membership.MANIFEST.read_text(encoding="utf-8"))["artefacts"]
    entry = min((e for e in entries if e["type"] == "trigger" and (e["set"] == membership.HOLD_OUT) == held_out),
                key=lambda e: (e["database"], e["name"]))
    return entry["name"], f"{entry['database']}.{entry['name']}"


def names_it(text: str, name: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text, re.IGNORECASE) is not None


@pytest.mark.slow
@pytest.mark.parametrize("renamed", [False, True], ids=["a batch deleted", "a batch renamed"])
def test_5_a_capture_that_misses_an_artefact_is_failed_and_refused(tmp_path, monkeypatch, capsys, renamed):
    from migrt import engine

    batch = "batch:RetailSample/sales_by_region_report.sql"
    trigger_name, trigger = a_trigger(held_out=False)
    held_name, held = a_trigger(held_out=True)                       # out of the scope, so never named
    # One of each other type, none of which another artefact uses: no failure to generate can name it.
    others = ["ref.vActiveCustomers", "ref.fnSafeRatio", "ref.uspUpsertCustomer"]      # view, function, procedure
    lost = [trigger, held, *(f"RetailSample.{name}" for name in others)]
    if renamed:
        extracting_without(monkeypatch, lost, {batch: "batch:RetailSample/region_totals_v2.sql"})
    else:
        extracting_without(monkeypatch, [batch, *lost])
    broken = "RetailSample.sales.vOrderTotals"                        # fails to generate, as recorded: it is not missing
    listed = {broken: {"error": "a failure made for the test", "why": "a test's expected failure"}}
    monkeypatch.setattr(snapshot, "expected_failures", lambda *_: listed)
    real = engine._generate_artefact
    others_failed = []                     # failures of generation beyond the made one, whose messages could name anything

    def failing(snapshot_, identity, *args):
        if identity == broken:
            raise RuntimeError("a failure made for the test")
        try:
            return real(snapshot_, identity, *args)
        except Exception:
            others_failed.append(identity)
            raise

    monkeypatch.setattr(engine, "_generate_artefact", failing)
    out = tmp_path / "capture"

    code = snapshot.main(["capture", str(out)])

    said = capsys.readouterr().out
    assert code == 1 and "failed capture" in said, said
    for missing in ("sales_by_region_report", trigger_name, *others):
        assert names_it(said, missing), said
    assert not others_failed                          # so it is no generation error that names them
    assert not names_it(said, "vOrderTotals"), said
    assert not names_it(said, held_name) and not membership.Membership.load().mentions_held_out(said)

    # compared as the command is, by a process that did not make the capture: it knows only what the directory holds
    fresh = importlib.util.spec_from_file_location("generation_snapshot_later", TOOL)
    assert fresh is not None and fresh.loader is not None
    later = importlib.util.module_from_spec(fresh)
    fresh.loader.exec_module(later)
    monkeypatch.setattr(later, "expected_failures", lambda *_: listed)
    try:
        refused_with = later.main(["compare", str(out), str(out)])
    except SystemExit as stopped:                      # a capture that left no directory is refused by the parser
        refused_with = stopped.code
    assert refused_with == 2
    assert "identical" not in capsys.readouterr().out


@pytest.mark.slow
def test_5_only_a_missing_artefact_of_the_requested_scope_is_named(tmp_path, monkeypatch):
    from migrt import engine

    trigger_name, trigger = a_trigger(held_out=False)
    held_name, held = a_trigger(held_out=True)
    extracting_without(monkeypatch, ["batch:RetailSample/customer_dedup.sql", trigger, held])

    def generating_nothing(*args):                                     # no held-out artefact is ever generated
        raise RuntimeError("not generated in this test")

    monkeypatch.setattr(engine, "_generate_artefact", generating_nothing)

    with pytest.raises(snapshot.CaptureFailed) as failed:
        snapshot.capture(tmp_path / "capture", "hold-out")

    said = str(failed.value)
    assert names_it(said, held_name), "the missing artefact of the scope is not named"
    assert not names_it(said, trigger_name) and not names_it(said, "customer_dedup"), "one outside the scope is named"
