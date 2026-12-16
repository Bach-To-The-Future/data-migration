"""Transactions as compensating restore (spec section 6; ADR 0002 and its amendments).

`BEGIN TRAN` notes nothing; the first write to a table in the transaction notes that table's Delta version, in the
state table too (so a crash can be recovered), and `ROLLBACK` restores those versions. Before restoring anything the helper
checks every table: it refuses if a commit since the start version was not made by this job run, and fails loudly if VACUUM
removed what the version needs. Nothing is restored unless every table can be.

A refused restore, whole or to a savepoint or of one failed statement, ends the transaction: it is no longer open, a later
`COMMIT` is a commit without a begin, and the entries it noted stay in the state table, marked for manual reconciliation.
The run cannot write the tables it had written again (`WriteAfterRefusedRestore`): a commit over the refusal would delete
the entries that recovery needs. Recovery restores them once the refusal is gone, or a person clears them.

This is not isolation. It rests on the single-writer assumption, which write leases enforce among generated jobs."""
from __future__ import annotations

import itertools
import re
import unicodedata
from typing import TYPE_CHECKING

from . import deltaops
from .errors import RestoreRefused, ScopeAborted, UnsupportedCollation, VersionVacuumed
from .state import lit

if TYPE_CHECKING:
    from .session import SessionState

NEEDS_MANUAL = "needs manual reconciliation"


def check_table(spark, table: str, to: int, mine: str, noted_id: str | None) -> bool:
    """Whether a table moved since version `to` and so needs a restore; raises the refusal if it cannot have one."""
    found = deltaops.table_id(spark, table)
    if found is None or noted_id not in (None, found):
        raise RestoreRefused(table, to, [])
    now = deltaops.version(spark, table)
    if now < to:
        raise RestoreRefused(table, to, [])
    if now == to:
        return False
    deltaops.check_restorable(spark, table, to, mine)
    return True


def restore_all(spark, versions: dict[str, int], mine: str, ids: dict[str, str | None]) -> list[str]:
    """Restore every table whose version moved, or none: returns the tables restored."""
    moved = {t: v for t, v in versions.items() if check_table(spark, t, v, mine, ids.get(t))}
    done: list[str] = []
    for table, to in moved.items():
        try:
            deltaops.restore(spark, table, to)
        except VersionVacuumed as exc:
            exc.restored = done
            if done:                  # the up-front check could not run here, so this is found late: say what was done
                exc.args = (f"{exc.args[0]} Already restored before it was found: {', '.join(done)}.",)
            raise
        done.append(table)
    return sorted(moved)


class _Real:
    """The one transaction SQL Server has however many times it was begun."""

    def __init__(self, implicit: bool, id: str):
        self.id = id
        self.versions: dict[str, int] = {}
        self.ids: dict[str, str | None] = {}  # each table's identity when its version was noted
        self.name: str | None = None         # the outermost level's name; an inner level's is never kept
        self.saves: list[tuple[str, dict[str, int]]] = []    # the savepoints not yet rolled back to, oldest first
        self.created: list[str] = []         # temp tables created inside it, dropped if it is rolled back
        self.depth = 0
        self.implicit = implicit
        self.refused = False                 # a restore of it was refused: it is over, and cannot be committed


class Transaction:
    """One BEGIN TRANSACTION, as a block. `commit` and `rollback` end it early; leaving the block commits, and leaving it
    with an exception rolls everything back, as a failed statement under XACT_ABORT ON does. The one exception that leaves
    it open is `ScopeAborted`: an error that ends the scope of a procedure ends neither the transaction the procedure
    opened nor the caller, which goes on inside it and may commit it or roll it back (ADR 0004, amended). With XACT_ABORT
    on the error is not a `ScopeAborted` but the batch's end, and rolls the transaction back. A restore that is refused ends
    the transaction: the refusal propagates, and a block that caught it and leaves normally raises the error of a commit
    without a begin, because there is nothing to commit."""

    def __init__(self, ss: "SessionState"):
        self.ss, self._real = ss, None

    def __enter__(self) -> "Transaction":
        self._real = self.ss._tx.begin()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._real is None:
            return
        if self.ss._tx.real is not self._real:             # already ended by a commit, or a rollback of the whole
            if self._real.refused and exc_type is None:    # ... or by a refusal that the block caught
                raise self.ss.fail("transaction_request_without_begin", request="COMMIT")
            return
        if exc_type is not None and issubclass(exc_type, ScopeAborted):
            self._real = None                               # the scope ended; the transaction is still open in its caller
            return
        if exc_type is not None:
            self.ss._tx.rollback()
        else:
            self.ss._tx.commit()
        self._real = None

    def commit(self) -> None:
        mine, self._real = self._real, None
        self.ss._tx.commit(mine)

    def rollback(self) -> None:
        self.ss._tx.rollback(self._real)
        self._real = None

    def save(self, name: str) -> None:
        self.ss._tx.save(name, self._real)

    def rollback_to(self, name: str) -> None:
        self.ss._tx.rollback_to(name, self._real)


class TxManager:
    def __init__(self, ss: "SessionState"):
        self.ss = ss
        self.real: _Real | None = None
        self._frames = itertools.count()
        self._flagged = False
        self.blocked: dict[str, str] = {}   # tables a refused restore left behind, with the refusal: never written again

    @property
    def trancount(self) -> int:
        return self.real.depth if self.real else 0

    def _new(self, implicit: bool) -> _Real:
        return _Real(implicit, f"{self.ss.run}-{next(self._frames)}")       # no randomness: a run's ids are its own sequence

    # ------------------------------------------------------------------ explicit transactions

    def begin(self, name: str | None = None) -> _Real:
        if self.real is None:
            self.real = self._new(implicit=False)
            self.real.name = name
        self.real.depth += 1
        self.real.implicit = False
        return self.real

    def commit(self, mine: _Real | None = ...) -> None:       # type: ignore[assignment]
        real = self.real if mine is ... else mine
        if real is None or real is not self.real or real.depth == 0:
            raise self.ss.fail("transaction_request_without_begin", request="COMMIT")
        real.depth -= 1
        if real.depth == 0:
            self._finish(real)

    def rollback(self, mine: _Real | None = ..., name: str | None = None) -> None:     # type: ignore[assignment]
        real = self.real if mine is ... else mine
        if name is not None:
            self.rollback_to(name, real)
            return
        if real is None or real is not self.real:
            raise self.ss.fail("transaction_request_without_begin", request="ROLLBACK")
        self._undo(real, dict(real.versions))

    def save(self, name: str, real: _Real | None) -> None:
        if real is None or real is not self.real:
            raise self.ss.fail("transaction_request_without_begin", request="SAVE")
        self._refuse_folded_match(name, real)
        real.saves.append((self._save_key(name), {t: deltaops.version(self.ss.spark, t) for t in real.versions}))

    def rollback_to(self, name: str, real: _Real | None) -> None:
        """`ROLLBACK TRANSACTION name`: to the latest savepoint of that name, which it consumes with every later one; else,
        if it is the outermost level's name (case-sensitive), the whole transaction."""
        if real is None or real is not self.real:
            raise self.ss.fail("transaction_request_without_begin", request="ROLLBACK")
        key = self._save_key(name)
        for i in reversed(range(len(real.saves))):
            found, saved = real.saves[i]
            if found == key:
                self._restore(real, {t: saved.get(t, v) for t, v in real.versions.items()})
                del real.saves[i:]
                return
        self._refuse_folded_match(name, real)
        if name != real.name:
            raise self.ss.fail("savepoint_not_found", name=name)
        self._undo(real, dict(real.versions))

    def _save_key(self, name: str) -> str:
        """A savepoint name as the library matches it: trailing spaces never count, case only under a case-sensitive or binary
        default collation. What else a collation ignores is left to `_refuse_folded_match`."""
        name = name.rstrip(" ")
        exact = re.search(r"_(CS|BIN2?)(_|$)", self.ss.default_collation, re.IGNORECASE)
        return name if exact else name.lower()

    def _refuse_folded_match(self, name: str, real: _Real) -> None:
        """Refuse a savepoint name that SQL Server may take for one already saved although the library does not: they
        differ only in accents (`_AI`), character width (no `_WS`) or kana type (no `_KS`)."""
        key, folded = self._save_key(name), self._folded(name)
        for other, _ in real.saves:
            if other != key and self._folded(other) == folded:
                raise UnsupportedCollation(
                    f"The savepoint names {other} and {key} differ only in what the collation "
                    f"{self.ss.default_collation} ignores (accents, width or kana type), so which one a rollback means "
                    f"cannot be reproduced: this is manual work.")

    def _folded(self, name: str) -> str:
        """`_save_key` with everything else the default collation may ignore folded away too."""
        key = self._save_key(name)
        flags = self.ss.default_collation.upper().split("_")
        if "BIN" in flags or "BIN2" in flags:
            return key
        text = unicodedata.normalize("NFD" if "WS" in flags else "NFKD", key)
        if "AI" in flags:
            text = "".join(c for c in text if not unicodedata.combining(c))
        if "KS" not in flags:                                   # katakana as the hiragana it sounds
            text = "".join(chr(ord(c) - 0x60) if "\u30a1" <= c <= "\u30f6" else c for c in text)
        return text if "CS" in flags else text.casefold()

    # ------------------------------------------------------------------ statements that write more than one table

    def begin_statement(self):
        """Statement-level atomicity for a write that fires triggers or cascades: if it fails, all of it is undone."""
        implicit = self.real is None
        if implicit:
            self.real = self._new(implicit=True)
            self.real.depth = 1
        real = self.real
        assert real is not None
        return _Statement(self, real, implicit, {t: deltaops.version(self.ss.spark, t) for t in real.versions})

    # ------------------------------------------------------------------ registering writes

    def register(self, spec) -> None:
        """Note a table's version before the transaction's first write to it."""
        real = self.real
        if real is None or not spec.transactional or spec.target in real.versions:
            return
        v = deltaops.version(self.ss.spark, spec.target)
        real.versions[spec.target] = v
        real.ids[spec.target] = deltaops.table_id(self.ss.spark, spec.target)
        self.ss.state.put("tx", f"{real.id}|{spec.target}", job=self.ss.job, run=self.ss.run, value=v,
                          heartbeat=self.ss.clock(), status="open", detail=real.ids[spec.target])

    def forget(self, target: str) -> None:
        """A table that no longer exists (a temp table dropped at the end of its scope) is not restored."""
        if self.real is not None:
            self.real.versions.pop(target, None)
            for _, saved in self.real.saves:
                saved.pop(target, None)
            if self.real.created.count(target):
                self.real.created.remove(target)
        self.blocked.pop(target, None)
        if self.real is not None or self._flagged:          # a flagged transaction's entries outlive it
            self.ss.state.delete(f"kind = 'tx' AND run = {lit(self.ss.run)} AND endswith(key, {lit('|' + target)})")

    def created(self, target: str) -> None:
        if self.real is not None:
            self.real.created.append(target)

    # ------------------------------------------------------------------ the mechanism

    def _restore(self, real: _Real, to: dict[str, int]) -> None:
        try:
            restore_all(self.ss.spark, to, deltaops.marker(self.ss.job, self.ss.run), real.ids)
        except (RestoreRefused, VersionVacuumed) as exc:
            self.flag(real)
            self.real, real.refused = None, True       # the transaction is over; its entries stay, flagged
            self.blocked.update(dict.fromkeys(real.versions, str(exc)))
            raise

    def flag(self, real: _Real) -> None:
        self._flagged = True
        self.ss.state.update(f"kind = 'tx' AND key LIKE {lit(real.id + '|%')}", status=lit(NEEDS_MANUAL))

    def _undo(self, real: _Real, to: dict[str, int]) -> None:
        """Roll the whole transaction back: restore, drop what it created, and end it."""
        self._restore(real, to)
        for target in real.created:
            self.ss._drop_physical(target)
        self._finish(real)

    def _finish(self, real: _Real) -> None:
        self.real = None
        real.depth = 0
        self.ss.state.delete(f"kind = 'tx' AND key LIKE {lit(real.id + '|%')}")

    def doom(self) -> None:
        """An error in a trigger rolls back the whole transaction (SQL Server ends the batch and the transaction)."""
        real = self.real
        if real is not None:
            self._undo(real, dict(real.versions))


class _Statement:
    def __init__(self, tx: TxManager, real: _Real, implicit: bool, saved: dict[str, int]):
        self.tx, self.real, self.implicit, self.saved = tx, real, implicit, saved

    def __enter__(self) -> "_Statement":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        tx, real = self.tx, self.real
        if tx.real is not real:
            return                                               # a trigger's error already ended the transaction
        if exc_type is not None:
            if self.implicit:
                tx._undo(real, dict(real.versions))
            else:
                tx._restore(real, {t: self.saved.get(t, v) for t, v in real.versions.items()})
        elif self.implicit:
            tx._finish(real)
