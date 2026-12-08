"""Recovery on start, write leases and the manual recovery command (spec section 7; ADR 0021 and its amendments).

A run is live while the newest heartbeat among its entries (leases, transaction start versions, scratch registrations) is
fresher than the expiry. Recovery undoes what a run that is no longer live left unfinished: it restores the recorded start
versions, drops the scratch tables and releases the leases. It never touches anything of a live run, unless a forced
recovery names that run and confirms it, and a forced recovery is recorded in the state table."""
from __future__ import annotations

import dataclasses
import json
import time
import warnings
from collections import defaultdict

from pyspark.sql import Row, SparkSession

from . import deltaops
from .config import Config
from .errors import LeaseHeld, LeaseWaitTimeout, RecoveryRefused, RestoreRefused, VersionVacuumed
from .state import LIVENESS_KINDS, StateTable, lit, ts
from .transactions import NEEDS_MANUAL, check_table, restore_all


@dataclasses.dataclass(frozen=True)
class ClearedTransaction:
    holder_job: str
    holder_run: str
    reason: str
    confirmed_by: str
    by_job: str
    by_run: str
    at: float


@dataclasses.dataclass
class Report:
    recovered: list[str] = dataclasses.field(default_factory=list)           # runs whose leftovers were undone
    restored: list[str] = dataclasses.field(default_factory=list)            # tables restored to their start versions
    dropped: list[str] = dataclasses.field(default_factory=list)             # scratch tables dropped
    skipped_live: list[str] = dataclasses.field(default_factory=list)        # tables under a live lease, left alone
    forced: list[tuple[str, str]] = dataclasses.field(default_factory=list)  # (job, run) whose live lease was forced
    needs_manual: list[str] = dataclasses.field(default_factory=list)        # tables a restore refused to touch
    refused: list[str] = dataclasses.field(default_factory=list)             # why, for each refusal
    cleared: list[ClearedTransaction] = dataclasses.field(default_factory=list)  # every manual clearance on record
    blocked: list[str] = dataclasses.field(default_factory=list)             # runs left alone, sharing a refused run's table


@dataclasses.dataclass(frozen=True)
class ForcedRecovery:
    holder_job: str
    holder_run: str
    by_job: str
    by_run: str
    at: float


def entries_by_run(state: StateTable) -> dict[str, list[Row]]:
    kinds = ", ".join(lit(k) for k in LIVENESS_KINDS)
    grouped: dict[str, list[Row]] = defaultdict(list)
    for row in state.rows(f"kind IN ({kinds})"):
        grouped[row["run"]].append(row)
    return grouped


def newest_heartbeat(rows: list[Row]) -> float:
    return max((r["hb"] for r in rows if r["hb"] is not None), default=0.0)


def is_live(rows: list[Row], now: float, expiry: float) -> bool:
    return newest_heartbeat(rows) > now - expiry


def keep_unrestored(state: StateTable, run: str) -> None:
    """For a run that is over, release the leases on tables with no start version still to restore. If any start version
    is left, mark all that remains expired, so that the next to want one of those tables retries the restore at once. What
    remains is those start versions, the leases on their tables and the run's scratch entries, whose tables are not dropped
    here: `close()` has removed both first, while a refusal during recovery keeps them."""
    tables = {r["key"].split("|", 1)[1] for r in state.rows(f"kind = 'tx' AND run = {lit(run)}")}
    others = f" AND key NOT IN ({', '.join(lit(t) for t in sorted(tables))})" if tables else ""
    state.delete(f"kind = 'lease' AND run = {lit(run)}{others}")
    if tables:
        state.update(f"run = {lit(run)} AND kind IN ({', '.join(lit(k) for k in LIVENESS_KINDS)})", heartbeat=ts(0))


def drop_leftovers(spark: SparkSession, state: StateTable, run: str, rows: list[Row], report: Report) -> None:
    """Drop a run's scratch tables and remove its entries."""
    for r in rows:
        if r["kind"] == "scratch":
            schema, prefix = r["key"].split("|", 1)
            for t in spark.catalog.listTables(schema):
                if t.name.startswith(prefix):
                    spark.sql(f"DROP TABLE IF EXISTS {schema}.{t.name}")
                    report.dropped.append(f"{schema}.{t.name}")
    state.delete(f"run = {lit(run)} AND kind IN ({', '.join(lit(k) for k in LIVENESS_KINDS)})")


def recover_run(spark: SparkSession, state: StateTable, run: str, rows: list[Row], report: Report,
                refused: dict[str, tuple[set[str], Exception]], held: dict[str, str] | None = None) -> None:
    """Undo one run's leftovers. If a restore is refused, that transaction's entries and the leases on its tables stay,
    flagged, and the error is raised: nobody writes to those tables until a retry succeeds or a person has cleared them.
    A transaction on a table another run has in `refused` is not restored either; this run's own refusals are added to it.
    `held` receives the refusal of each transaction not restored."""
    job = rows[0]["job"]
    transactions: dict[str, dict[str, int]] = defaultdict(dict)
    ids: dict[str, dict[str, str | None]] = defaultdict(dict)
    for r in rows:
        if r["kind"] == "tx":
            tx_id, table = r["key"].split("|", 1)
            transactions[tx_id][table] = int(r["value"])
            ids[tx_id][table] = r["detail"]
    barred = {t: (other, exc) for other, (flagged, exc) in refused.items() if other != run for t in flagged}
    blocker: str | None = None
    refusals: list[Exception] = []
    waiting: list[Exception] = []
    for tx_id, versions in transactions.items():
        mine = f"kind = 'tx' AND run = {lit(run)} AND key LIKE {lit(tx_id + '|%')}"
        stopped = [t for t in sorted(versions) if t in barred]
        try:
            if stopped:
                own: dict[str, Exception] = {}              # a refusal of its own still flags it
                for table, to in versions.items():
                    try:
                        check_table(spark, table, to, deltaops.marker(job, run), ids[tx_id][table])
                    except (RestoreRefused, VersionVacuumed) as exc:
                        own[table] = exc
                other, why = barred[stopped[0]]
                if not own.keys() & set(stopped):           # not simply refused on that table itself
                    blocker = blocker or other
                if own:
                    raise next(iter(own.values()))
                waiting.append(why)
                if held is not None:
                    held[tx_id] = str(why)
                continue
            report.restored += restore_all(spark, versions, deltaops.marker(job, run), ids[tx_id])
        except (RestoreRefused, VersionVacuumed) as exc:
            state.update(mine, status=lit(NEEDS_MANUAL))
            report.needs_manual += sorted(versions)
            report.refused.append(str(exc))
            refusals.append(exc)
            refused.setdefault(run, (set(), exc))[0].update(versions)
            if held is not None:
                held[tx_id] = str(exc)
        else:
            state.delete(mine)
    if blocker is not None:
        report.blocked.append(f"{run}: blocked by {blocker}")
    if refusals or waiting:
        keep_unrestored(state, run)
        raise (refusals + waiting)[0]
    drop_leftovers(spark, state, run, rows, report)
    report.recovered.append(run)


def refusals_found(spark: SparkSession, grouped: dict[str, list[Row]],
                   runs: dict[str, list[Row]]) -> dict[str, tuple[set[str], Exception]]:
    """The restores known to be refused before anything is restored: run -> (its flagged tables, the refusal). The `runs` to
    be recovered are checked; any other in `grouped`, such as a live one, counts by the flags it has on record."""
    refused: dict[str, tuple[set[str], Exception]] = {}
    for run, rows in sorted(grouped.items()):
        for r in rows:
            if r["kind"] != "tx" or (run not in runs and r["status"] != NEEDS_MANUAL):
                continue
            tx_id, table = r["key"].split("|", 1)
            try:
                check_table(spark, table, int(r["value"]), deltaops.marker(r["job"], run), r["detail"])
                if run in runs:
                    continue
                refusal: Exception = RestoreRefused(table, int(r["value"]), [])
                refusal.args = (f"Cannot restore {table}: run {run!r} has a transaction on it flagged for manual "
                                f"reconciliation.",)
            except (RestoreRefused, VersionVacuumed) as exc:
                refusal = exc
            refused.setdefault(run, (set(), refusal))[0].update(
                x["key"].split("|", 1)[1] for x in rows if x["kind"] == "tx" and x["key"].startswith(tx_id + "|"))
    return refused


def sharing(runs: dict[str, list[Row]], tables: set[str]) -> list[str]:
    """The runs that share one of `tables`, directly or through one another."""
    reached, found = set(tables), []
    while more := {r: t for r, rows in runs.items() if r not in found and (t := tables_of(rows)) & reached}:
        found += more
        reached = reached.union(*more.values())
    return found


def tables_of(rows: list[Row]) -> set[str]:
    return {r["key"].split("|", 1)[-1] for r in rows if r["kind"] in ("tx", "lease")}


def held_back(runs: dict[str, list[Row]],
              refused: dict[str, tuple[set[str], Exception]]) -> dict[str, tuple[str, Exception]]:
    """Of the `runs`, those not to be touched because they share a table with a refused one: run -> (the refused run, its
    refusal)."""
    others = {run: rows for run, rows in runs.items() if run not in refused}
    blocked: dict[str, tuple[str, Exception]] = {}
    for source, (flagged, exc) in sorted(refused.items()):
        for run in sharing(others, flagged):
            blocked.setdefault(run, (source, exc))
    return blocked


def is_flagged(rows: list[Row]) -> bool:
    return any(r["kind"] == "tx" and r["status"] == NEEDS_MANUAL for r in rows)


def in_order(runs: dict[str, list[Row]], refused: dict[str, tuple[set[str], Exception]]) -> list[str]:
    """Runs with a flag on record are retried first, then those found refused: either may hold others back, and a refusal
    can show only during the restore."""
    return sorted(runs, key=lambda run: (not is_flagged(runs[run]), run not in refused, run))


def take_over(spark: SparkSession, state: StateTable, config: Config, me: str, holder: str) -> None:
    """Before an expired lease is taken: undo what its holder left, after retrying the flagged or refused runs that share its
    tables. If one of them holds the holder back, the holder is left alone and that refusal is raised."""
    now = config.clock()
    grouped = entries_by_run(state)
    dead = {run: rows for run, rows in grouped.items()
            if run != me and (run == holder or not is_live(rows, now, config.lease_expiry_seconds))}
    if holder not in dead:
        return
    refused = refusals_found(spark, grouped, dead)
    linked = sharing(dead, tables_of(dead[holder]))
    first = [r for r in in_order(dead, refused) if r != holder and r in linked and (r in refused or is_flagged(dead[r]))]
    pending = dict(dead)
    for run in first:
        if run not in held_back(pending, refused):
            try:
                recover_run(spark, state, run, dead[run], Report(), refused)
                del pending[run]
            except (RestoreRefused, VersionVacuumed):
                pass                            # noted in `refused`
    blocked = held_back(pending, refused)
    if holder in blocked:
        raise blocked[holder][1]
    recover_run(spark, state, holder, dead[holder], Report(), refused)


def recover_dead(spark: SparkSession, state: StateTable, config: Config, me: str, report: Report | None = None,
                 now: float | None = None) -> Report:
    """Recover every run, of any job, whose entries have all expired by `now`."""
    report = report or Report()
    now = config.clock() if now is None else now
    grouped = entries_by_run(state)
    dead = {run: rows for run, rows in grouped.items()
            if run != me and not is_live(rows, now, config.lease_expiry_seconds)}
    refused = refusals_found(spark, grouped, dead)
    pending = dict(dead)
    for run in in_order(dead, refused):
        blocked = held_back(pending, refused)
        if run in blocked:
            report.blocked.append(f"{run}: blocked by {blocked[run][0]}")
            continue
        try:
            recover_run(spark, state, run, dead[run], report, refused)
            del pending[run]
        except (RestoreRefused, VersionVacuumed):
            # Its entries stay, flagged for a person, and the report says why. This run goes on: only a writer that
            # wants one of those tables is stopped, when it takes the lease over and meets the same refusal.
            pass
    return report


def live_runs_of_job(state: StateTable, config: Config, job: str, me: str, now: float) -> list[tuple[str, list[Row]]]:
    return [(run, rows) for run, rows in sorted(entries_by_run(state).items())
            if run != me and rows[0]["job"] == job and is_live(rows, now, config.lease_expiry_seconds)]


def held_by(rows: list[Row], config: Config, now: float) -> LeaseHeld:
    leases = sorted(r["key"] for r in rows if r["kind"] == "lease")
    return LeaseHeld(leases[0] if leases else None, rows[0]["job"], rows[0]["run"],
                     newest_heartbeat(rows) + config.lease_expiry_seconds, now)


def start_up(spark: SparkSession, state: StateTable, config: Config, job: str, me: str) -> Report:
    """Before any other work: recover what expired. A restarted run of the same job whose earlier run is still live waits
    for it to expire, up to a bounded timeout; with no wait allowed it fails at once, stating when the lease expires."""
    started = config.clock()
    while True:
        now = config.clock()          # one instant for both: a run is either recovered now or waited for, never missed
        report = recover_dead(spark, state, config, me, now=now)
        live = live_runs_of_job(state, config, job, me, now)
        if not live:
            report.cleared = cleared_transactions(spark, state.name)
            return report
        error = held_by(live[0][1], config, now)
        if config.restart_wait <= 0:
            raise error
        if now - started >= config.restart_wait:
            raise LeaseWaitTimeout(error.table, error.holder_job, error.holder_run, error.expires_at, now, now - started)
        time.sleep(config.poll_seconds)


def recover(spark: SparkSession, state_table: str, *, job: str, run: str, config: Config = Config(),
            force_holder_run: str | None = None, confirm_mid_write_of: str | None = None,
            clear_flagged_run: str | None = None, tables_reconciled_by: str | None = None) -> Report:
    """The recovery command. By default it touches only runs that are no longer live.

    Forcing recovery of a live run needs the holder's run named (`force_holder_run`) and named again as a confirmation
    (`confirm_mid_write_of`), because THE HOLDER MAY BE IN THE MIDDLE OF A WRITE. A write it has already begun, or begins
    before its next heartbeat, can still commit after its table is restored, leaving part of the undone transaction in the
    table. The command cannot tell and does not stop it: make sure the holder's job has stopped before you confirm. A forced recovery is recorded in the state table
    and shown in the next report.

    A run whose restore is refused is listed in the report. A run that shares a table with it is left alone and listed as
    blocked, as is a run with a transaction left unrestored for that reason; the others are still recovered.

    To end such a flag, name the run in `clear_flagged_run`: its restore is retried, and if it is still refused the error
    lists the tables. Reconcile them by hand, then say who did in `tables_reconciled_by`. With that name no table of the run
    is restored, even one that could be now: its entries and leases are removed, its scratch tables dropped, and the
    clearance is recorded and shown in every later report. The cleared run holds nothing back, so the same command recovers
    the runs that only it held back."""
    state = StateTable(spark, state_table, config.clock)
    now = config.clock()
    grouped = entries_by_run(state)
    live = {r: rows for r, rows in grouped.items() if r != run and is_live(rows, now, config.lease_expiry_seconds)}
    if force_holder_run is not None:
        if force_holder_run not in live:
            raise RecoveryRefused(f"No live lease is held by run {force_holder_run!r}: name the run of the holder to force. "
                                  f"Live runs: {sorted(live) or 'none'}.")
        warning = (f"Run {force_holder_run!r} may be in the middle of a write: a write it has already begun, or begins before "
                   f"its next heartbeat, can still commit after its table is restored.")
        if confirm_mid_write_of != force_holder_run:
            raise RecoveryRefused(f"{warning} Make sure its job has stopped, then confirm with "
                                  f"confirm_mid_write_of={force_holder_run!r}.")
        warnings.warn(warning, stacklevel=2)
    report = Report()
    confirmed = (tables_reconciled_by or "").strip()
    if clear_flagged_run is not None and confirmed:      # before anything is checked: the cleared run holds nothing back
        _clear_confirmed(spark, state, config, clear_flagged_run, grouped.pop(clear_flagged_run, []),
                         str(tables_reconciled_by), job, run, report)
    pending = {r: rows for r, rows in grouped.items() if r != run and (r not in live or r == force_holder_run)}
    refused = refusals_found(spark, grouped, pending)
    if clear_flagged_run is not None and not confirmed:  # first, so that a refusal here leaves everything as it was
        blocked_by = held_back(pending, refused).get(clear_flagged_run)
        pending.pop(clear_flagged_run, None)
        _retry_flagged(spark, state, config, clear_flagged_run, grouped.pop(clear_flagged_run, []), blocked_by, refused,
                       report)
    for other in in_order(grouped, refused):
        rows = grouped[other]
        if other == run:
            continue
        if other in live and other != force_holder_run:
            report.skipped_live += sorted(r["key"] for r in rows if r["kind"] == "lease")
            continue
        blocked = held_back(pending, refused)
        if other in blocked:
            report.blocked.append(f"{other}: blocked by {blocked[other][0]}")
            continue
        holder_job = rows[0]["job"]
        try:
            recover_run(spark, state, other, rows, report, refused)
            del pending[other]
        except (RestoreRefused, VersionVacuumed):
            pass                                # listed in the report; its entries stay, flagged
        if other == force_holder_run:
            report.forced.append((holder_job, other))
            state.put("forced", f"{now}|{other}", job=holder_job, run=other, status="forced",
                      detail=json.dumps({"by_job": job, "by_run": run, "at": now}))
    report.cleared = cleared_transactions(spark, state_table)
    return report


def _check_clearable(config: Config, holder: str, rows: list[Row]) -> None:
    if not is_flagged(rows):
        raise RecoveryRefused(f"Run {holder!r} has no transaction flagged for manual reconciliation: nothing to clear.")
    if is_live(rows, config.clock(), config.lease_expiry_seconds):
        raise RecoveryRefused(f"Run {holder!r} is still live: its flagged transaction can be cleared once it has ended.")


def _clear_confirmed(spark: SparkSession, state: StateTable, config: Config, holder: str, rows: list[Row],
                     confirmed_by: str, job: str, run: str, report: Report) -> None:
    """A person has reconciled the tables: record each transaction and remove the run's entries, restoring nothing."""
    _check_clearable(config, holder, rows)
    now = config.clock()
    holder_job = rows[0]["job"]
    reasons: dict[str, str] = {}
    for r in sorted((r for r in rows if r["kind"] == "tx"), key=lambda r: r["key"]):
        tx_id, table = r["key"].split("|", 1)
        try:
            check_table(spark, table, int(r["value"]), deltaops.marker(holder_job, holder), r["detail"])
            reasons.setdefault(tx_id, "The transaction was not restored.")
        except (RestoreRefused, VersionVacuumed) as refusal:
            reasons[tx_id] = str(refusal)
    for tx_id, reason in reasons.items():
        state.put("cleared", f"{now}|{tx_id}", job=holder_job, run=holder, status="cleared",
                  detail=json.dumps({"reason": reason, "confirmed_by": confirmed_by, "by_job": job, "by_run": run, "at": now}))
    drop_leftovers(spark, state, holder, rows, report)


def _retry_flagged(spark: SparkSession, state: StateTable, config: Config, holder: str, rows: list[Row],
                   blocked_by: tuple[str, Exception] | None, refused: dict[str, tuple[set[str], Exception]],
                   report: Report) -> None:
    """A clearance nobody has confirmed: retry the restore, and if it is still refused say what a person has to reconcile."""
    _check_clearable(config, holder, rows)
    holder_job = rows[0]["job"]
    attempt, held = Report(), {}
    try:
        if blocked_by is not None:              # held back by another run's refusal: not to be restored either
            held = {r["key"].split("|", 1)[0]: str(blocked_by[1]) for r in rows if r["kind"] == "tx"}
            raise blocked_by[1]
        recover_run(spark, state, holder, rows, attempt, refused, held)
    except (RestoreRefused, VersionVacuumed):
        lines = []
        for r in sorted(state.rows(f"kind = 'tx' AND run = {lit(holder)}"), key=lambda r: r["key"]):
            tx_id, table = r["key"].split("|", 1)
            start = int(r["value"])
            try:
                check_table(spark, table, start, deltaops.marker(holder_job, holder), r["detail"])
                why = f"held back by this refusal: {held[tx_id]}"
            except (RestoreRefused, VersionVacuumed) as own:
                why = str(own)
            current = deltaops.version(spark, table) if deltaops.table_id(spark, table) else "none (no such table)"
            lines.append(f"{table}: start version {start}, current version {current}: {why}")
        done = f" Restored before the refusal: {', '.join(attempt.restored)}." if attempt.restored else ""
        raise RecoveryRefused(f"Run {holder!r} still cannot be restored.{done} Reconcile these tables by hand, then say who "
                              f"did with tables_reconciled_by:\n" + "\n".join(lines))
    report.restored += attempt.restored
    report.dropped += attempt.dropped
    report.recovered += attempt.recovered


def forced_recoveries(spark: SparkSession, state_table: str) -> list[ForcedRecovery]:
    """Every forced recovery on record, for the next report."""
    state = StateTable(spark, state_table, time.time)
    out = []
    for r in state.rows("kind = 'forced'"):
        detail = json.loads(r["detail"])
        out.append(ForcedRecovery(r["job"], r["run"], detail["by_job"], detail["by_run"], detail["at"]))
    return sorted(out, key=lambda f: f.at)


def cleared_transactions(spark: SparkSession, state_table: str) -> list[ClearedTransaction]:
    """Every manual clearance of a flagged transaction on record."""
    state = StateTable(spark, state_table, time.time)
    out = [ClearedTransaction(r["job"], r["run"], **json.loads(r["detail"])) for r in state.rows("kind = 'cleared'")]
    return sorted(out, key=lambda c: c.at)
