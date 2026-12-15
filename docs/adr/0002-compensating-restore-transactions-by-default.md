---
status: accepted
---

# Transactions are emulated by restoring Delta table versions

T-SQL procedures rely on multi-statement transactions, and open-source Spark with Delta has none: each write commits on its own. We decided that generated code always uses one support-library helper, a `transaction()` block, whose default mechanism records each written table's version at the start and restores those tables to those versions on rollback. We chose it over Databricks' own transactions because it runs in the sandbox, which keeps stored procedures, the lead artefact type, reconcilable.

The full decision is in [the resolution of the ticket that made it](https://github.com/Bach-To-The-Future/data-migration/issues/10#issuecomment-6142244199).

## Considered options

- **Databricks' own transactions.** Real atomicity, but SQL only, Runtime 18 or later, Unity Catalog managed tables only, and they cannot run in the sandbox. Kept as a setting: the same generated code switches to it for a client on a suitable runtime, and reconciliation then needs a real workspace or is reported as not reconcilable locally.
- **Leaving transactions out** and reporting each one as manual. Rejected: most stored procedures would then need manual work.

## Consequences

- **This is not isolation.** Other readers see uncommitted changes, and a restore discards anything else written to those tables in the meantime. It is correct when the job owns its tables during the run and wrong under concurrent writers. This is the single-writer assumption defined in `CONTEXT.md`. The owner accepted it knowingly.
- **Every transaction is flagged** in the conversion report with that caveat.
- **Start versions are recorded in the run catalog**, so a job that crashed mid-transaction restores them first when it is resumed or re-run.
- **The helper fails loudly** if a version it would restore to no longer exists because of `VACUUM` retention.
- **Table variables are left out of the restore**, because in T-SQL a rollback does not undo changes to them.

## Amendment, 18 October 2026

The single-writer assumption is restated and enforced by a write lease, and delivered code recovers unfinished transactions automatically at the start of every run: see [ADR 0021](0021-delivered-jobs-hold-a-write-lease-on-every-table-they-write.md). In production, start versions are recorded in the support library's state table, not the run catalog.

## Amendment, 7 November 2026: after the architecture review

Before restoring, the helper reads each table's Delta commit history since the start version. If any commit was not made by this job run, identified by the job-run id the write wrapper writes into each commit, it refuses to restore, raises a named error, and marks the transaction for manual reconciliation in the state table (finding A7). A rollback can now fail loudly where it would otherwise have discarded another writer's commits silently.

Decided by the owner on [the architecture review](https://github.com/Bach-To-The-Future/data-migration/issues/35#issuecomment-6707883287).

## Amendment, 14 November 2026: transactions are statements as well as blocks

A transaction a procedure opens and does not close is still open in its caller, so a `transaction()` block cannot express every transaction. Lowering keeps `BEGIN`, `COMMIT`, `ROLLBACK` and `SAVE` as statements ([issue #85](https://github.com/Bach-To-The-Future/data-migration/issues/85)), and the support library offers one call for each besides the block (`begin_transaction()`, `commit_transaction()`, `rollback_transaction()`, `save_transaction()`, `rollback_to_save_point()`), on the same mechanism. The block is the form for a transaction that begins and ends in the same place.

## Amendment, 8 December 2026: how a transaction marked for manual reconciliation ends

The mark was erased when the run that met the refusal ended, and nothing could end it on purpose: the recovery command tried the same restore and was refused again, because the other writer's commit stays in the table's history ([#186](https://github.com/Bach-To-The-Future/data-migration/issues/186)).

**The mark stays until a restore succeeds or a person clears it.** A run that ends keeps the start versions it could not restore, and the leases on those tables, marked expired: the next writer of one of them retries the restore at once, and is refused if it still fails. Writers of other tables go on, unless a check or a referential action of the write reads a flagged table: **no read of a flagged table is allowed.** A plain select, a join, a constraint check or a referential action that reads one is refused, whichever run flagged it and this run included, with an error that names the table, says it is marked for manual reconciliation and points to recovery, and returns no rows. The check matches the physical table, its storage location, not the name the read uses: any name that resolves to a flagged table is refused, a name outside the catalog given to `ss.table` included, and the run's own flagged tables are not exempt. A reader does not retry the restore; a writer does, when it takes the lease ([ADR 0021](0021-delivered-jobs-hold-a-write-lease-on-every-table-they-write.md), amended 15 December). The table is readable again once a retry has succeeded or a person has cleared the mark. The check is made when the library builds the read, so a mark set later is not seen by a read already built. Decided by the owner on 15 December 2026; built by [#201](https://github.com/Bach-To-The-Future/data-migration/issues/201).

- **A retry that succeeds ends it,** with no human step: at start-up, at a lease take-over or from the recovery command. Flagged runs are retried before the others.
- **A person clears it** after reconciling the tables by hand. The recovery command, told only the run, retries the restore and, if it is still refused, shows each table's start version, current version and why it was not restored. Told who reconciled them, it removes the run's entries, restores nothing of that run, and keeps a cleared record (the run, the refusal, who, when), shown in later reports. Nothing checks that the tables were reconciled: the name makes a person answer for it.
- **A refused run holds back the runs that share its tables,** live or not, directly or through another run held back. They are not touched, and are listed as blocked by it: restoring one would move a table that a person is about to reconcile. For the same reason no transaction on a table another run has flagged is restored. Recovery goes on for the rest.
- **A table dropped or created again** since the transaction began is a refusal. Each start version is recorded with the table's Delta id.
- **A run id with a flagged transaction cannot be used again:** the run fails when it starts. A new run under that id would overwrite or release what the mark keeps.

The cost: until someone clears it, a refused transaction stops every writer of its tables, and every run held back by it.

Decided by the owner: the two ends, what the command shows, the cleared record and holding back runs that share a table. The rest was settled when it was built.

## Amendment, 9 December 2026: clearing takes two steps

A name was enough to clear a flagged transaction, so a first call could clear tables nobody had been shown. Now the first call, told only the run, shows the tables and returns a token derived from what it showed. Clearing takes that token and the name. A token that no longer matches, because something shown has since changed (a table's version or existence, why it is not restored, or another run's flag on it), is refused, and the command is run again to see the tables as they are now. The first call recovers the other runs as it would without a clearance.

The cost: a person who reconciles after the first call has to run it again before confirming.

Decided by the owner.

## Amendment, 9 December 2026: CATCH does not see a refused restore

SQL Server's `CATCH` never meets a rollback that cannot happen, and a handler often rolls back and then logs. A refused restore passes through `TRY`/`CATCH` and fails the job, because a handler that carried on would act as if the rollback had happened. It is not written to the application's own error-log tables: it appears in the job's failure and in the recovery report, which is where to monitor for it.

Not taken: a design that runs the rest of the handler and still fails the job.

The cost: the log row the source would have written is missing.

Decided by the owner.

## Amendment, 13 December 2026: a refused restore ends the transaction

A restore of part of a transaction (`ROLLBACK` to a savepoint, the undo of one failed statement) could be refused, and the transaction stayed open: the job could catch the error and commit, which deleted the flagged entries with the rest. The table kept changes that should have been undone and nothing recorded it. The run also still held its leases, so it could write the same tables again, in a statement or in a new transaction, and a later retry took those commits for the transaction's own and discarded them ([#194](https://github.com/Bach-To-The-Future/data-migration/issues/194)).

**After a refused restore, partial ones included, the transaction is over.**

- `@@TRANCOUNT` is 0 and the entries stay flagged.
- A later `COMMIT` in that run, or leaving a `transaction()` block normally, is SQL Server's no-matching-transaction error (3902) and commits nothing.
- A later write by the run to a table of the refused transaction, as a plain statement, in a new transaction, through a trigger or a cascade, or to a temp table the transaction wrote, raises a library error that names the refused restore and the table and points to recovery, and writes nothing. Writes to other tables, an error-log insert for example, are unaffected, except that a check of such a write which reads a flagged table is refused like any read of one.

So nothing can commit over a refused restore, the automatic retry is safe in every case, and it clears the record as the amendment of 8 December decided. There is no second kind of record. The run's own block lasts as long as the run: a live run is never recovered, and its leases hold until it ends.

Not taken: letting the job commit after a refusal and recording that it did. The retry would then restore tables the job had gone on to use.

The cost: a job that catches the library's error and carries on fails at its next write to those tables, or at its commit.

Decided by the owner.
