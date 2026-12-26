---
status: accepted
---

# The early spikes: tracing is affordable, mutation testing is not, because one generated run takes minutes

[The architecture review](https://github.com/Bach-To-The-Future/data-migration/issues/35#issuecomment-6707883287) put spikes with kill criteria ahead of the expensive layers ([issue #84](https://github.com/Bach-To-The-Future/data-migration/issues/84)). This record holds their results. The code is in `prototype/spikes/`, and the kill criteria (`criteria.md` there) were committed before the first measurement run. Only the tracing factor of 3 came from the ticket. The other thresholds were chosen by the session that ran the spikes.

Timings come from GitHub runners with 4 vCPUs and 16 GB (workflow runs 51925563783 and 51933227509; one of the four mutation jobs of the first ran into the workflow's time limit, after uploading what it had). The subject is `WideWorldImporters.Website.InvoiceCustomerOrders` (140 code lines, about the 90th percentile of the corpus) and, for tracing, `RetailSample.sales.uspCloseStaleOrders`. The generator converts neither, so hand-written PySpark stood in, checked against SQL Server on every seed. The support library, which the generated side spends its time in, was as on `master` at 97a3f34.

## Results

| Spike | Verdict | Figures |
|---|---|---|
| Run time: one procedure through every layer and the validator | **fail** (over 171 min) | 33 lane-hours, against 57 lane-minutes |
| Statement tracing | **pass**; the kill criterion did not fire | full tracing 2.0 to 2.2 times untraced (the call alone at most 2.5); a checkpoint after every statement, 2.1 to 2.3 (at most 2.75) |
| Z3 on the 10 hardest predicates | **fail**; the kill criterion fired | 6 not modelled (they read catalog views), 4 modelled only under a bound; at most 50 ms to solve |
| Mutation throughput | **fail** (over 57 min) | 284 s a mutant; all 253 mutants take 20 lane-hours; 57 minutes buys 12 |
| Validator's coverage-guided generator | **unclear** | every reachable statement and branch in 30 to 53 inputs; 94.7% of statements when the one unreachable statement counts |
| Host | no criterion | 1, 2 and 4 lanes ran 23, 30 and 29 inputs an hour |

**The tracing fallback in the spec does not apply.** Full tracing stays the default. The ratios leave out comparing checkpoint contents between the sides (up to 1.5 MB an input), which the spike did not build.

**Z3 is fast enough; what it cannot model is the finding.** The list fixed before the run was dominated by `IF NOT EXISTS` over `sys.` views in configuration procedures, which no test data can change. A list drawn up afterwards without them gave 9 modelled only under a bound and 1 modelled, which is for information and decides nothing.

## Where the time goes

One run of the generated procedure on one input took about 150 seconds, against under 2 for the original:

| Part | Seconds |
|---|---|
| The call | 128 |
| of which the support library's write statements | 108 |
| in the support library's state table, timed separately and overlapping the row above | 70 |
| Loading the tables | 11 |
| Reading them back | 7 |
| Opening and closing the session | 6 |

The call ran 672 Spark jobs. An empty input still took 85 seconds, and at 5,000 rows a table the generated side took about as long as at 50. Reloading only the tables the last run wrote saved 23 seconds. A new process for one mutant on one input, which is how the runner is built, took 156 seconds.

One procedure needs about 1,000 such runs (16 for the traced layers, 670 for mutation, 190 for survivors' extra seeds, 200 for the validator), so fitting 57 minutes needs a run of about 3 seconds.

## The estimate

| Part | Lane-minutes |
|---|---|
| Setup, static check, 60 expression checks | 2 |
| 8 inputs, both sides, fully traced | 52 |
| 253 mutants | 1,199 |
| 5 extra seeds for each surviving mutant | 342 |
| Final validator, 200 inputs | 399 |
| **One procedure** | **1,994 (33 lane-hours)** |
| **3,000 procedures like it** | **100,000 lane-hours: 260 days on 16 lanes** |

Assumed, not measured:

- 60 scalar expressions in the procedure, one batch each like the one measured.
- The validator takes 200 inputs, 80% at 50 rows a table, 18% at 500 and 2% at 5,000, each run three times on the original.
- Mutants and extra seeds run in one long-lived process.
- All 3,000 procedures cost what this one does. It is long, so the total leans high on that count.
- No model call, repair, candidate, retry or unit-level check is counted, so the total leans low on those.
- Lanes scale evenly to 16. At most 4 were measured, on one runner, and they did not scale: on a host with 2 vCPUs a lane, each lane would be about 1.5 times slower than measured alone.
- The parts come from different jobs and runs, and runners differ by about 35%.

## Decided by the owner

On [issue #301](https://github.com/Bach-To-The-Future/data-migration/issues/301), on 26 December 2026:

- **Speed first:** a run of the generated code is made much faster, starting with the support library's write wrappers, with every guarantee kept ([issue #304](https://github.com/Bach-To-The-Future/data-migration/issues/304)). It blocks neither mutation testing nor solved inputs: small procedures can be tested now.
- **The budget is an amount of work, not a time,** sized against 57 lane-minutes ([ADR 0030](0030-a-verifications-budget-is-an-amount-of-work-not-a-time.md)).
- **Coverage leaves out only what is proven unreachable;** the final validator proves it with its own code.
- **A Z3 solution found under a bound is accepted** once SQL Server confirms it, and never proves a branch infeasible.
- **Before mutation testing is built,** the cost with expression faults batched into the expression checks is estimated. It is on [issue #57](https://github.com/Bach-To-The-Future/data-migration/issues/57): a third to 40% off mutation, still far over the budget. Whether to batch them is decided after [issue #304](https://github.com/Bach-To-The-Future/data-migration/issues/304) shows how fast a run can get; it is not built until then.

## Considered options

- **Judging the run-time spike by the validator or the layers alone:** rejected; the spec's figure is per artefact with both judges, and mutation alone exceeds it twentyfold.
- **Reporting Z3 on the list without the catalog predicates:** rejected as the verdict, since the list was fixed before the run.
- **Waiting for the generator to convert the subject procedure:** rejected; the layers to be built next need the figures now. The time is spent in the support library, which generated code calls the same way.

## Consequences

- The spec's deployment section holds the measured host, parallelism and run-time figures.
- The spikes can be run again after a change: `prototype/spikes/README.md`.
- The default of one lane per 2 vCPUs comes from one 4 vCPU runner. A second SQL Server container, more than 4 lanes and disk were not measured.
- Found on the way: a rollback that restores a table fails in the sandbox ([issue #298](https://github.com/Bach-To-The-Future/data-migration/issues/298)), and the check the support library makes before a restore can leave a rollback undone if it fails ([issue #305](https://github.com/Bach-To-The-Future/data-migration/issues/305)); the SQL Server runner cannot read geography columns ([issue #302](https://github.com/Bach-To-The-Future/data-migration/issues/302)); and tracing a procedure with `EXECUTE AS OWNER` needs the scratch database marked `TRUSTWORTHY`.
