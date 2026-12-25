"""A failed restore of a public corpus database is repaired or fails clearly. SQL Server is faked at
`db.connect`, `db.query` and `db.execute`, so these tests cover control flow, not T-SQL behaviour."""
import datetime
import importlib.util
import json
import pathlib
import re
import sys

import pymssql
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FIRST, SECOND = "Northwind", "ContosoRetailDW"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
    return module


build_db = _load("corpus_build_db", ROOT / "corpus" / "tools" / "build_db.py")
build = _load("corpus_build", ROOT / "corpus" / "build.py")


class Connection:
    def __init__(self, opened_at):
        self.opened_at = opened_at
        self.dead = False

    def close(self):
        pass


class FakeDb:
    """The SQL Server boundary. `outcomes[name]` lists what each successive restore of `name` does, then "ok":
    "ok"; ("raise", error, state it leaves or None); ("leaves", state)."""

    BACKUP_DIR = "/backup"
    DATA_DIR = "/data"

    def __init__(self, states=None, outcomes=None, log_error=None, cleanup_error=None):
        self.states = dict(states or {})
        self.outcomes = {name: list(steps) for name, steps in (outcomes or {}).items()}
        self.log_error = log_error
        # (step, error, failed restores before it starts to fail); step: connect, state, drop.
        self.cleanup_error = cleanup_error
        self.failures = 0
        self.clock = 0
        self.events = []          # (kind, database), kind: restore, single_user, drop
        self.restored_over = []   # restores issued while something of that name was still there
        self.log_reads = []       # (opened_at of the connection, time of the last restore, states at the read)
        self.last_restore = 0

    def tick(self):
        self.clock += 1
        return self.clock

    def _broken(self, step):
        if self.cleanup_error and self.cleanup_error[0] == step and self.failures >= self.cleanup_error[2]:
            return self.cleanup_error[1]
        return None

    def connect(self, database="master"):
        if error := self._broken("connect"):
            raise error
        return Connection(self.tick())

    def count(self, kind, name):
        return self.events.count((kind, name))

    def _use(self, conn):
        if conn.dead:
            raise pymssql.InterfaceError("Connection is closed.")

    def _die(self, conn, error):
        conn.dead = True
        raise error

    def query(self, conn, sql, params=None):
        self._use(conn)
        if "sp_readerrorlog" in sql:
            if self.log_error:
                raise self.log_error
            self.log_reads.append((conn.opened_at, self.last_restore, dict(self.states)))
            n = len(self.log_reads)
            return [(datetime.datetime(2026, 12, 24, 3, 7, n), f"spid5{n}s", f"recovery trouble number {n}"),
                    (datetime.datetime(2026, 12, 24, 3, 8, n), "Server", f"memory pool note {n}")]
        if "FILELISTONLY" in sql.upper():
            return [("Data", "C:\\d.mdf", "D", "PRIMARY"), ("Log", "C:\\d.ldf", "L", None),
                    ("InMemory", "C:\\x", "S", "FG")]
        if "sys.databases" in sql:
            if error := self._broken("state"):
                self._die(conn, error)
            if params:
                name = params if isinstance(params, str) else params[0]
            else:
                found = re.search(r"name\s*=\s*N?'([^']+)'", sql)
                assert found, f"unexpected query: {sql}"
                name = found.group(1)
            if name not in self.states:
                return []
            state = self.states[name]
            if "'ONLINE'" in sql and state != "ONLINE":
                return []
            select = re.search(r"SELECT\s+(.*?)\s+FROM", sql, re.I | re.S)
            assert select, f"unexpected query: {sql}"
            values = {"state_desc": state, "name": name, "1": 1}
            return [tuple(values[column.strip().lower()] for column in select.group(1).split(","))]
        raise AssertionError(f"unexpected query: {sql}")

    def execute(self, conn, sql):
        self._use(conn)
        restore = re.search(r"RESTORE\s+DATABASE\s+\[([^\]]+)\]", sql, re.I)
        if restore:
            return self._restore(conn, restore.group(1))
        single = re.search(r"ALTER\s+DATABASE\s+\[([^\]]+)\]\s+SET\s+SINGLE_USER", sql, re.I)
        drop = re.search(r"DROP\s+DATABASE\s+(IF\s+EXISTS\s+)?\[([^\]]+)\]", sql, re.I)
        assert single or drop, f"unexpected statement: {sql}"
        if single:
            name = single.group(1)
            self.events.append(("single_user", name))
            if self.states.get(name) != "ONLINE":
                self._die(conn, pymssql.OperationalError(3414, b"An error occurred during recovery."))
        if drop:
            if error := self._broken("drop"):
                self._die(conn, error)
            name = drop.group(2)
            if name not in self.states:
                if not drop.group(1):
                    raise pymssql.OperationalError(3701, b"Cannot drop the database, because it does not exist.")
                return
            del self.states[name]
            self.events.append(("drop", name))

    def _restore(self, conn, name):
        if name in self.states:
            self.restored_over.append(name)
        self.events.append(("restore", name))
        self.last_restore = self.tick()
        steps = self.outcomes.get(name)
        step = steps.pop(0) if steps else "ok"
        if step == "ok":
            self.states[name] = "ONLINE"
        elif step[0] == "leaves":
            self.failures += 1
            self.states[name] = step[1]
        else:
            _, error, state = step
            self.failures += 1
            if state:
                self.states[name] = state
            self._die(conn, error)


def recovery_failure(marker="An error occurred during recovery"):
    return ("raise", pymssql.OperationalError(3414, marker.encode()), "SUSPECT")


@pytest.fixture
def restore(tmp_path, monkeypatch):
    """Run restore_public over two databases against a FakeDb; DIAGNOSTICS is tmp_path / "diagnostics"."""
    public = tmp_path / "public"
    public.mkdir()
    backups = [{"database": name, "file": f"{name}.bak"} for name in (FIRST, SECOND)]
    (public / "backups.json").write_text(json.dumps({"backups": backups}), encoding="utf-8")
    monkeypatch.setattr(build_db, "PUBLIC", public)
    monkeypatch.setattr(build_db, "DIAGNOSTICS", tmp_path / "diagnostics")

    def run(fake, force=False):
        monkeypatch.setattr(build_db, "db", fake)
        build_db.restore_public(force)

    return run


def report_lines(tmp_path):
    text = (tmp_path / "diagnostics" / "restore-report.md").read_text(encoding="utf-8")
    return [line for line in text.splitlines() if line.startswith("- ")]


@pytest.mark.parametrize("force", [False, True])
def test_1_online_database_is_restored_again_only_with_force(restore, force):
    fake = FakeDb(states={FIRST: "ONLINE", SECOND: "ONLINE"})
    restore(fake, force)
    expected = [("single_user", FIRST), ("drop", FIRST), ("restore", FIRST),
                ("single_user", SECOND), ("drop", SECOND), ("restore", SECOND)] if force else []
    assert fake.events == expected
    assert fake.states == {FIRST: "ONLINE", SECOND: "ONLINE"}


@pytest.mark.parametrize("state, force", [
    ("SUSPECT", False), ("RECOVERY_PENDING", False), ("RESTORING", False), ("EMERGENCY", False),
    ("SUSPECT", True), ("RECOVERY_PENDING", True),
])
def test_2_database_not_online_is_dropped_plainly_and_restored(restore, capsys, state, force):
    fake = FakeDb(states={SECOND: state})
    restore(fake, force)
    assert [event for event in fake.events if event[1] == SECOND] == [("drop", SECOND), ("restore", SECOND)]
    assert fake.states == {FIRST: "ONLINE", SECOND: "ONLINE"}
    assert f"{SECOND}: already restored" not in capsys.readouterr().out


@pytest.mark.parametrize("outcomes", [
    {FIRST: [recovery_failure()]},
    {SECOND: [recovery_failure(), recovery_failure()]},
    {FIRST: [("raise", pymssql.DatabaseError(3201, b"Cannot open backup device"), None)]},
    {FIRST: [("raise", pymssql.InterfaceError("Connection is closed."), "RESTORING")]},
    {SECOND: [("leaves", "RECOVERY_PENDING")]},
    {FIRST: [("leaves", "SUSPECT"), recovery_failure()], SECOND: [recovery_failure(), ("leaves", "SUSPECT")]},
], ids=["3414", "3414-twice", "raises-leaving-nothing", "interface-error", "not-online", "both-databases-twice"])
def test_3_failed_restore_is_dropped_and_restored_again(restore, outcomes):
    fake = FakeDb(outcomes=outcomes)
    restore(fake)
    assert fake.states == {FIRST: "ONLINE", SECOND: "ONLINE"}
    for name in (FIRST, SECOND):
        assert fake.count("restore", name) == len(outcomes.get(name, [])) + 1
    assert fake.restored_over == []


@pytest.mark.parametrize("third, expected", [
    (("raise", pymssql.OperationalError(9001, b"the log is not available marker-third"), "SUSPECT"), "marker-third"),
    (("leaves", "RECOVERY_PENDING"), "RECOVERY_PENDING"),
], ids=["raises", "not-online"])
def test_4_three_failed_attempts_raise_and_leave_nothing_behind(restore, third, expected):
    fake = FakeDb(outcomes={FIRST: [recovery_failure("marker-one"), recovery_failure("marker-two"), third]})
    with pytest.raises(RuntimeError) as raised:
        restore(fake)
    message = str(raised.value)
    assert FIRST in message
    assert "attempt" in message and re.search(r"(?<!\d)3(?!\d)", message)
    assert expected in message
    assert fake.count("restore", FIRST) == 3
    assert FIRST not in fake.states


def test_5_each_failed_attempt_saves_the_error_log_before_the_drop(restore, tmp_path):
    fake = FakeDb(outcomes={SECOND: [recovery_failure(), ("leaves", "SUSPECT")]})
    restore(fake)
    saved = {path.name for path in (tmp_path / "diagnostics").glob("*.errorlog.txt")}
    assert saved == {f"{SECOND}-attempt-1.errorlog.txt", f"{SECOND}-attempt-2.errorlog.txt"}
    for n in (1, 2):
        text = (tmp_path / "diagnostics" / f"{SECOND}-attempt-{n}.errorlog.txt").read_text(encoding="utf-8")
        for part in ("2026-12-24", f"03:07:0{n}", f"spid5{n}s", f"recovery trouble number {n}",
                     f"03:08:0{n}", "Server", f"memory pool note {n}"):
            assert part in text
    assert len(fake.log_reads) == 2
    for opened_at, restored_at, states in fake.log_reads:
        assert opened_at > restored_at, "the error log was not read on a fresh connection"
        assert states.get(SECOND) == "SUSPECT", "the error log was read after the drop"


def test_5_unreadable_error_log_does_not_stop_the_retry_and_is_reported(restore, tmp_path):
    fake = FakeDb(outcomes={FIRST: [recovery_failure()]},
                  log_error=pymssql.OperationalError(22004, b"Failed to open the log marker-log"))
    restore(fake)
    assert fake.states[FIRST] == "ONLINE"
    assert fake.count("restore", FIRST) == 2
    said = [line for line in report_lines(tmp_path)
            if re.search(r"error[ -]?log", line, re.I)
            and re.search(r"marker-log|could ?n[o']t|cannot|unable|fail|not (be )?(read|saved)", line, re.I)]
    assert said, report_lines(tmp_path)


def test_6_report_has_one_line_per_failed_attempt_and_the_later_success(restore, tmp_path, capsys):
    fake = FakeDb(outcomes={SECOND: [recovery_failure("marker-one"), recovery_failure("marker-two")]})
    restore(fake)
    lines = report_lines(tmp_path)
    assert len(lines) == 3, lines
    for line, parts in zip(lines, [("1 of 3", "marker-one"), ("2 of 3", "marker-two"), ("attempt 3",)]):
        for part in (SECOND, *parts):
            assert part in line
    out = capsys.readouterr().out
    for line in lines:
        assert line[2:] in out


@pytest.mark.parametrize("state", ["SUSPECT", "RECOVERY_PENDING"])
def test_6_report_names_a_database_found_not_online(restore, tmp_path, capsys, state):
    restore(FakeDb(states={FIRST: state, SECOND: "ONLINE"}))
    lines = report_lines(tmp_path)
    assert len(lines) == 1, lines
    assert FIRST in lines[0] and state in lines[0]
    assert lines[0][2:] in capsys.readouterr().out


@pytest.mark.parametrize("states", [{}, {FIRST: "ONLINE", SECOND: "ONLINE"}], ids=["fresh", "already-restored"])
def test_6_uneventful_run_leaves_no_report_and_no_earlier_files(restore, tmp_path, states):
    diagnostics = tmp_path / "diagnostics"
    diagnostics.mkdir()
    earlier = [diagnostics / "restore-report.md", diagnostics / f"{FIRST}-attempt-2.errorlog.txt"]
    for path in earlier:
        path.write_text("- from an earlier run\n", encoding="utf-8")
    restore(FakeDb(states=states))
    assert [path.name for path in earlier if path.exists()] == []


@pytest.mark.parametrize("step, failures, attempt_error", [
    ("drop", [recovery_failure("marker-restore")], "marker-restore"),
    ("drop", [("leaves", "RECOVERY_PENDING")], "RECOVERY_PENDING"),
    ("drop", [recovery_failure("marker-earlier"), recovery_failure("marker-restore")], "marker-restore"),
    ("connect", [recovery_failure("marker-restore")], "marker-restore"),
    ("state", [recovery_failure("marker-restore")], "marker-restore"),
], ids=["drop", "drop-not-online", "drop-on-attempt-2", "connect", "read-state"])
def test_8_failed_cleanup_after_an_attempt_stops_the_retries(restore, tmp_path, step, failures, attempt_error):
    attempt = len(failures)
    error = pymssql.OperationalError(3702, b"database is in use marker-cleanup")
    fake = FakeDb(outcomes={FIRST: failures}, cleanup_error=(step, error, attempt))
    with pytest.raises(RuntimeError) as raised:
        restore(fake)
    message = str(raised.value)
    assert FIRST in message
    assert "marker-cleanup" in message
    assert attempt_error in message
    assert re.search(rf"attempt {attempt}\b|\b{attempt} of 3", message), message
    assert fake.count("restore", FIRST) == attempt
    lines = report_lines(tmp_path)
    assert [line for line in lines if FIRST in line and re.search("drop", line, re.I)], lines


def test_8_database_found_not_online_that_cannot_be_dropped_is_not_restored(restore, tmp_path):
    error = pymssql.OperationalError(3702, b"database is in use marker-cleanup")
    fake = FakeDb(states={FIRST: "SUSPECT"}, cleanup_error=("drop", error, 0))
    with pytest.raises(RuntimeError) as raised:
        restore(fake)
    assert FIRST in str(raised.value) and "marker-cleanup" in str(raised.value)
    assert fake.count("restore", FIRST) == 0
    lines = report_lines(tmp_path)
    assert [line for line in lines if FIRST in line and re.search("drop", line, re.I)], lines


LINES = ["Northwind: attempt 1 of 3 failed: error 3414", "Northwind: restored on attempt 2"]


@pytest.mark.parametrize("actions", [True, False], ids=["github", "local"])
def test_7_report_restores_warns_and_adds_to_the_step_summary(tmp_path, monkeypatch, capsys, actions):
    summary = tmp_path / "summary.md"
    summary.write_text("earlier step\n", encoding="utf-8")
    if actions:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    else:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    (tmp_path / "restore-report.md").write_text("".join(f"- {line}\n" for line in LINES), encoding="utf-8")

    build.report_restores(tmp_path)

    out = capsys.readouterr().out
    text = summary.read_text(encoding="utf-8")
    if actions:
        for line in LINES:
            assert f"::warning::{line}" in out.splitlines()
        assert text.startswith("earlier step\n")
        added = text[len("earlier step\n"):]
        heading = re.search(r"^#+ .+$", added, re.M)
        assert heading, added
        for line in LINES:
            assert line in added[heading.end():]
    else:
        for line in LINES:
            assert line in out
        assert "::warning::" not in out
        assert text == "earlier step\n"


@pytest.mark.parametrize("exists", [True, False], ids=["empty-folder", "no-folder"])
def test_7_report_restores_without_a_report_does_nothing(tmp_path, monkeypatch, capsys, exists):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    diagnostics = tmp_path / "diagnostics"
    if exists:
        diagnostics.mkdir()
    build.report_restores(diagnostics)
    assert capsys.readouterr().out == ""
    assert not summary.exists()


@pytest.mark.parametrize("code", [0, 7], ids=["build_db-succeeds", "build_db-fails"])
def test_7_main_reports_restores_after_the_build_db_step(tmp_path, monkeypatch, code):
    steps = []

    def run(cmd, **kwargs):
        if "corpus/tools/build_db.py" in cmd:
            steps.append("build_db")
            if code:
                sys.exit(code)

    monkeypatch.setattr(build, "run", run)
    monkeypatch.setattr(build, "ensure_env", lambda: None)
    monkeypatch.setattr(build, "fetch_backups", lambda: None)
    monkeypatch.setattr(build, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(build, "DIAGNOSTICS", tmp_path / "diagnostics")
    monkeypatch.setattr(build, "report_restores", lambda diagnostics: steps.append(diagnostics))
    monkeypatch.setattr(sys, "argv", ["build.py"])

    if code:
        with pytest.raises(SystemExit) as exited:
            build.main()
        assert exited.value.code == code
    else:
        build.main()
    assert steps == ["build_db", tmp_path / "diagnostics"]
