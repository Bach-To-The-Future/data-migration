---
status: accepted
---

# Delivered jobs hold a write lease on every table they write, and recover on start

Emulated transactions ([ADR 0002](0002-compensating-restore-transactions-by-default.md)), constraint enforcement ([ADR 0003](0003-write-wrapper-enforces-source-constraints.md)), and identity and row-version counters are correct only while nothing else writes the same table at the same time. That was stated as the **single-writer assumption**: "during a run, generated code is the only writer to the tables it writes". The independent review found two holes in it:

- It excluded writers outside the generated code, but not two generated jobs writing the same table at once. A rollback that restores a Delta version would then wipe out the other job's committed writes.
- "During a run" means nothing in production, where there is no tool run.

We decided:

- **The assumption is restated:** at most one writer per table at any moment, converted or not, across every project in the environment.
- **Enforcement by lease.** Each delivered job takes a lease on every table it writes before its first write, recorded in the support library's state table. _(Widened by the 15 December amendment below: also on every table its checks read.)_ A second generated writer that finds a live lease fails at once with a clear error naming the table and the holder, rather than proceeding. _(Replaced for a restarted run of the same job by the 7 November amendment below: it waits.)_ Writers outside the generated code cannot be stopped this way, and the restated assumption still binds them.
- **Recovery on start.** Delivered session state records each transaction's start versions and every scratch table in the same state table. At the start of every run it checks for unfinished transactions and scratch tables left by a crash, and recovers them before any other work: it restores the recorded versions, drops the scratch tables and releases the leases. The recovery command still ships in the project, for manual use. _(Narrowed by the amendment below: only the starting job's own entries and entries under expired leases are recovered, never anything under a live lease. A restore can also be refused, which holds back the runs that share its tables: [ADR 0002](0002-compensating-restore-transactions-by-default.md), amended.)_

Both are stated in the client sign-off document with the restated assumption.

We chose this because silent data loss under concurrency is worse than a failed job, and because the run catalog that recovers crashed runs during testing does not exist in production.

The full decision is in the resolution of [Independent review of the assembled spec](https://github.com/Bach-To-The-Future/data-migration/issues/28), findings R1 and R4.

## Considered options

- **State the restated assumption only, without enforcement.** Simpler. Rejected: a client's scheduler can start two jobs on the same table by accident, and the cost is silent loss of committed data.
- **A recovery command run by hand after a crash.** Rejected as the main route: a half-applied transaction would stay until someone noticed. The command is kept for manual use.

## Consequences

- **Generated jobs that share a table cannot run in parallel.** The second fails fast. Clients must schedule them serially.
- **The state table holds counters, leases, transaction start versions and scratch registrations.** Its schema is shared by every library version and is only ever extended ([ADR 0018](0018-the-support-library-ships-as-source-vendored-per-project.md)).
- **A job that dies holds its leases** until the next run's start-up recovery releases them, or an operator runs the recovery command. _(Amended below: a dead job's leases expire when its heartbeat stops, and then stop blocking other writers.)_
- **The testing module and the final validator exercise the lease and the recovery,** as they exercise the counter initialisation command.

## Amendment, 18 October 2026: which leases are live, and what recovery may touch

The second independent review found that recovery could undo a job that was still running. Decided in [Independent review of the assembled spec](https://github.com/Bach-To-The-Future/data-migration/issues/28), finding S1:

- **Liveness.** Each lease records the job run that holds it and a heartbeat, refreshed by a background thread independent of the job's work, so a slow but live job never looks expired. A lease is live while its heartbeat is fresher than the expiry (10 minutes by default, versioned), and expired otherwise.
- **What recovery touches.** Start-up recovery touches only the starting job's own unfinished entries and entries under expired leases, never anything under a live lease.
- **Taking over an expired lease** first recovers that lease's unfinished transactions and scratch tables, restoring their start versions, before any write.

A crashed job's leases therefore block other writers only until they expire.

## Amendment, 25 October 2026: restarts and the manual command

Decided in [Independent review of the assembled spec](https://github.com/Bach-To-The-Future/data-migration/issues/28), findings T2 and T3 of the final review:

- **A run restarted within the expiry** after a crash waits for its earlier run's lease to expire. It fails at once with an error stating when the lease expires, and does not try to tell a crashed run from a live one sooner. _("It fails at once" is replaced by the 7 November amendment below: a run of the same job waits.)_
- **The manual recovery command** by default touches only its own job's entries and entries under expired leases. Forcing recovery of a live lease requires naming the holder's run explicitly; the forced recovery is recorded in the state table and shown in the next report.

The cost of the first: a restart after a crash can wait up to the expiry, 10 minutes by default.

## Amendment, 7 November 2026: after the architecture review

**Same-job restarts wait** (finding A20, replacing the 25 October decision for the same job). A run of the same job restarted within the expiry waits, by default, for the lease to expire, polling up to a bounded timeout, instead of failing at once, because Databricks retries jobs within minutes. A different job finding a live lease still fails at once. The deployment steps state the required retry settings.

Decided by the owner on [the architecture review](https://github.com/Bach-To-The-Future/data-migration/issues/35#issuecomment-6707883287).

## Amendment, 8 December 2026: a failed heartbeat is retried until the lease expires, and holds back writes

A single failed heartbeat ended the run in `LeaseLost`, although its lease was still live. A passing fault, of Spark or of storage, failed a delivered job that had lost nothing ([#179](https://github.com/Bach-To-The-Future/data-migration/issues/179) was one).

**A failed heartbeat is tried again until the lease's expiry,** counted from the last one that succeeded. The run ends in `LeaseLost` only if the lease has actually expired, or another holder took it; a forced recovery that removed the lease counts as taking it.

**A write guard.** A run commits a write only while a heartbeat confirms its lease. After a failed heartbeat, or while one is overdue, the next commit waits for a successful one. If the lease expires first, the run ends in `LeaseLost`. The restores of a rollback are commits too: a run that ends in `LeaseLost` restores nothing, and leaves its transaction's entries for recovery. Without the guard, a run retrying its heartbeat would go on writing, unable to see a forced recovery of its lease.

The cost: while its heartbeat fails, a job that has something to write stands still, for up to the expiry.

**What the guard does not stop,** as nothing did before it: it is checked before a commit begins, so a commit already running when a heartbeat fails still lands. And a forced recovery made while heartbeats succeed is seen only at the next one, so a commit begun in between lands too.

**Until a design closes that** ([#189](https://github.com/Bach-To-The-Future/data-migration/issues/189)), forcing recovery of a live lease warns that the holder may be in the middle of a write, and requires an explicit confirmation naming the run, besides naming the run to force. The command's help says the same. The confirmation makes a person answer for the holder having stopped; nothing checks that it has.

Decided by the owner. The retry and the guard are built by [#184](https://github.com/Bach-To-The-Future/data-migration/issues/184); the confirmation is in place.

## Amendment, 9 December 2026: counters shared beyond one table do not rest on the lease

The first paragraph above counts the row-version counter among the things that are correct only while nothing else writes the same table. That holds for an identity counter, which is one per table: the table's lease keeps a second writer out. It does not hold for the row-version counter (one per database) or for a sequence's counter (one per sequence): jobs that write different tables hold different leases and still draw from the same counter. A draw that read the counter, moved it with a conditional update and then read it back to check could give two such jobs the same values, with no error.

**Each draw from a counter shared beyond one table is atomic in itself, whatever leases are held:** one conditional statement on the state table, won only if it changed or inserted the counter's row, and run again with a fresh draw if it did not. Each attempt tags its row with a token of its own, so a statement that committed and then failed, and was run again, is recognised as the caller's own and returned as won, with no gap. A gap appears only when another draw came in between, and never a repeat. An identity counter keeps resting on the lease, and behaves exactly as before. This amends the paragraph; it does not change the lease rule.

## Amendment, 15 December 2026: a job also holds the tables its checks read

Foreign-key checks and referential actions read parent and child tables the job held no lease on. Another job could delete a parent between a child's check and its write: both succeeded and an orphan row remained, with neither breaking the one-writer-per-table assumption ([#226](https://github.com/Bach-To-The-Future/data-migration/issues/226)).

**A statement takes the write lease on every table its constraint checks and referential actions read,** besides those it writes: the parents of an insert, or of an update of foreign-key columns; the children of a delete, or of an update of referenced columns, under every action, `NO ACTION` included; and what referential actions read and write in turn. The catalog, the kind of statement and the columns it sets fix the set, whatever rows match. The statement takes them sorted by table name, before it reads any of them. A table held only to be read is not written, but it is not read while a refused restore has flagged it either: [ADR 0002](0002-compensating-restore-transactions-by-default.md), amended.

**Jobs that write under one common parent table run one after another,** although neither writes the parent. Shared read leases would let them run together; they are a later ticket ([#228](https://github.com/Bach-To-The-Future/data-migration/issues/228)), not needed for the release.

**What this does not give:** leases are kept until the job ends, so the order covers one statement, not a job's whole run. Two jobs never wait for each other, since a different job fails at once, though each may fail on a table the other holds. Two runs of one job that run at the same time, which the restart rule does not expect, can each wait for the other until the wait times out.

**A statement that reads a flagged table is now refused too:** it takes the table's lease, which retries the restore and is refused if it still fails. This narrows ADR 0002's "writers of other tables go on". A plain read of a flagged table is refused as well, and does not retry the restore.

Two jobs asking for one lease never both get it, wherever one is stalled: the claim's statement reads the state table, so Delta fails a claim that another has beaten.

Decided by the owner.
