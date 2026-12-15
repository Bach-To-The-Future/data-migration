# Drift report, 15 December 2026

The first run of `egm-drift-report` ([when to run it](../agents/design-reviews.md)): `docs/spec/` and `docs/adr/` against `engine/`, at commit 73b8d34. The run itself changed nothing. **The owner approved every finding the same day.** Where each went: 1, [#226](https://github.com/Bach-To-The-Future/data-migration/issues/226), with shared read leases later in [#228](https://github.com/Bach-To-The-Future/data-migration/issues/228); 2, [#229](https://github.com/Bach-To-The-Future/data-migration/issues/229); 3, [#227](https://github.com/Bach-To-The-Future/data-migration/issues/227); 4, [#205](https://github.com/Bach-To-The-Future/data-migration/issues/205); 5, [#230](https://github.com/Bach-To-The-Future/data-migration/issues/230); 6 to 9, corrected in the documents. The findings below are as they stood at commit 73b8d34.

The skill can only be started by a person, so the session followed its `SKILL.md`. **Findings 1, 3 and 4 were first raised by the `egm-review` reviewers trialled the same day on ADR 0021,** and then confirmed against the code; the drift pass alone had not found them.

## Findings, highest risk first

| # | Risk | Finding | Side that looks wrong |
|---|---|---|---|
| 1 | High | Two jobs together can break a foreign key | ADR 0021's design, and the code with it |
| 2 | High, latent | The sandbox is never compared with the client's server | Code |
| 3 | Medium | An interrupted recovery demands manual reconciliation of a correct table | Code |
| 4 | Medium | A forced recovery is not shown in the next report | Code |
| 5 | Low | A snapshot cannot be exported to a file | Code, or the two documents |
| 6 | Low | ADR 0021 still states rules its amendments replaced | ADR |
| 7 | Low | The spec lacks ADR 0021's amendment on failed heartbeats | Spec |
| 8 | Low | Spec section 4 is out of date | Spec |
| 9 | Low | The engine README says the language settings are not read | README (outside the scope asked) |

### 1. Two jobs together can break a foreign key

- **Document.** [ADR 0003](../adr/0003-write-wrapper-enforces-source-constraints.md): the write wrapper checks the source's constraints, foreign keys among them, "and raises the matching T-SQL error, because without it these procedures run without error and produce wrong data". [ADR 0021](../adr/0021-delivered-jobs-hold-a-write-lease-on-every-table-they-write.md): the assumption is "at most one writer per table", enforced by a lease on every table a job writes.
- **Code.** `engine/src/migrt_spark/session.py`: a job leases only the tables it writes. The check of an `INSERT` or `UPDATE` reads the parent table with no lease (`check_foreign_keys`, given `self._read`). Under `NO ACTION`, a parent's `DELETE` or key `UPDATE` reads the child and takes no lease on it (`_run_delete`, `_check_update`).
- **Reproduced** on local Spark: job A's check of a child row passed, job B deleted the parent, job A inserted. Both succeeded, one orphan row remained, and neither job broke the one-writer-per-table assumption.
- **Recommendation.** Fix the design, then the code: a job also holds the tables its constraint checks read. The cost needs deciding, since an exclusive lease on a common parent (a lookup table) would serialise every job that inserts under it; a shared read lease avoids that and is more to build. Until then, the sign-off should not promise foreign keys across concurrent jobs. File as a data-safety bug under [#183](https://github.com/Bach-To-The-Future/data-migration/issues/183), blocking [#75](https://github.com/Bach-To-The-Future/data-migration/issues/75).

### 2. The sandbox is never compared with the client's server

- **Document.** Spec section 16: a database at level 100 or above on 2017 or later runs on "a container of that version". Testing Decisions, Reconciliation: the sandbox is "matched to the client in server collation (which temp tables use), version [...] and time zone", and "a mismatch the tool can't fix carries 'assumed' provenance". [ADR 0012](../adr/0012-only-reconciled-counts-as-converted.md): nothing degrades silently.
- **Code.** `sources/sqlserver/reconciliation.py` creates the scratch database with the client database's collation and compatibility level, and records the sandbox's version in the verdict. Nothing compares that version, the sandbox's server collation or its time zone with the client's, and no degradation is recorded.
- **Why latent.** No verdict can be "Reconciled" yet (layers 3 and 6 are not built).
- **Recommendation.** Code. Record each difference in the verdict and the report before the first "Reconciled" verdict is possible. Routing to a container of the client's version is already [#74](https://github.com/Bach-To-The-Future/data-migration/issues/74); I found no ticket for the server collation, the time zone or recording a mismatch.

### 3. An interrupted recovery demands manual reconciliation of a correct table

- **Document.** ADR 0021: at the start of a run, session state restores the recorded versions of a crashed run. [ADR 0002](../adr/0002-compensating-restore-transactions-by-default.md), 8 December: a flag marks another writer's commit, and "a retry that succeeds ends it [...] with no human step".
- **Code.** A recovering session's `RESTORE` commit carries the recovering run's marker. If it dies before removing the dead run's entries, the next run counts that commit as foreign (`deltaops.check_restorable`) and flags the transaction.
- **Reproduced** on local Spark: the table was already restored, and the next run failed with `RestoreRefused` and left the transaction "needs manual reconciliation". Every writer of the table then stops until a person clears it.
- **Recommendation.** Code: recognise recovery's own commits. It fails safe, so file it as a bug under #183 without the release block.

### 4. A forced recovery is not shown in the next report

- **Document.** Spec section 7, "Recovery on start", and ADR 0021, 25 October: a forced recovery "is recorded in the state table, and is shown in the next report".
- **Code.** `migrt_spark/recovery.py`: `start_up` adds cleared records to its report and no forced ones. `Report.forced` is filled only by the call that forces. `forced_recoveries()` reads the record, and nothing in the engine calls it. (Read, not run.)
- **Recommendation.** Code. Add it to [#205](https://github.com/Bach-To-The-Future/data-migration/issues/205), which changes what every recovery report includes.

### 5. A snapshot cannot be exported to a file

- **Document.** [ADR 0007](../adr/0007-postgres-control-database-per-engagement.md): "A file export of a snapshot exists so two snapshots can be compared with ordinary diff tools." Spec section 14 says the same.
- **Code.** `core/control_db.py`, `engine.py` and `cli.py` have no export. I found no ticket that owns it.
- **Recommendation.** Mark it as not built in both documents unless the release needs it. A ticket would need a new grouping parent.

### 6. ADR 0021 still states rules its amendments replaced

- **Document.** "A second generated writer that finds a live lease fails at once", and the 25 October "It fails at once" for a restart, stand with no note; the 7 November amendment makes a restart of the same job wait. "Recovery on start" also reads as if every restore succeeds: refusals and held-back runs are only in ADR 0002.
- **Code.** Follows the newest amendment (it waits). Spec section 7 is right.
- **Recommendation.** ADR: mark the two lines as replaced and point to ADR 0002 for refused restores.

### 7. The spec lacks ADR 0021's amendment on failed heartbeats

- **Document.** ADR 0021, 8 December (retry a failed heartbeat; commit nothing meanwhile). Spec section 7, "Write leases", says neither.
- **Code.** Follows the old rule. Building the amendment is [#184](https://github.com/Bach-To-The-Future/data-migration/issues/184).
- **Recommendation.** Spec: add it with #184's docs.

### 8. Spec section 4 is out of date

- **Document.** "177 operations (52 procedural, 36 query, 89 expression)", and "the first views generate from it; procedural code does not yet".
- **Code.** `operation-vocabulary.json` holds 178 (90 expression), as Annex A says. Procedures are partly generated (section 6, issues #50 and #118).
- **Recommendation.** Spec.

### 9. The engine README says the language settings are not read

- **Document.** `engine/README.md`: "DATEFIRST, DATEFORMAT and the language are not read by the extractor".
- **Code.** `engine.py`, `_semantic_settings`, takes all three from the extracted server facts.
- **Recommendation.** README.

## Disagreements that open tickets already own

Not counted as findings:

- A failed heartbeat ends the run, and no commit waits for one. A run whose lease a forced recovery removed, and which writes nothing more, ends with no error: #184.
- `settings.json` carries neither `RECURSIVE_TRIGGERS` nor the nested-triggers option, so the library uses its defaults: [#122](https://github.com/Bach-To-The-Future/data-migration/issues/122). Spec section 7's list of semantic settings does not name them.
- Vendoring and versioned names ([#49](https://github.com/Bach-To-The-Future/data-migration/issues/49)), `money()` and `ss.typed` ([#87](https://github.com/Bach-To-The-Future/data-migration/issues/87)), report documents ([#71](https://github.com/Bach-To-The-Future/data-migration/issues/71)).

## Design questions the review trial raised

Also from the reviewers on ADR 0021.

- **Can two jobs both win one lease, or draw one sequence value?** `_lease`'s tie-break relies on "Delta lets concurrent inserts through". If that is so, a job with the larger run id can take the lease before the other's insert lands, and both then hold it. 20 rounds of each on local Spark gave one holder and distinct values, so **not reproduced**; a test should settle whether the comment or the race is wrong.
- **Not checked:** whether an older library version can still write the state table once a column is added; how two expiry settings for one lease behave; what a job leaves behind if it fails to get its second lease after writing under its first.

## What was covered, and what was not

- **Read in full:** the 28 ADRs; spec sections 1 to 7 and 14 to 19; Testing Decisions from "The testing module" to "Testing the tool itself".
- **Not compared:** spec sections 8 to 13 (AI steps, repair, runs, the orchestrator, caching, lessons), which open build tickets still own; Acceptance Criteria and Build Commitments; Annexes F and G. Annexes C and D are checked by `engine/tests/test_differences.py` and were not re-read.
- **Code** was checked by searching for and reading what each claim names, not line by line. A claim with no finding is not proved true.
- **The skill's other direction,** reporting every behaviour no document mentions, was not done.
