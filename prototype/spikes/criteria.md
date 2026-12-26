# Early spikes: kill criteria, fixed before the run

For [issue #84](https://github.com/Bach-To-The-Future/data-migration/issues/84). This file is committed before the first
measurement job, so a threshold cannot be chosen to fit a result. The tracing criterion's factor of 3 comes from the
ticket; the other thresholds were chosen by the session that ran the spikes, not by the owner.

Every verdict is **pass**, **fail** or **unclear**. Timings come from CI runners (the `spikes.yml` workflow). Two
variants are only ever compared within one job, alternating, and every timing is repeated. No timing from a local machine
counts.

The yardstick for run time is the spec's own estimate ([section 19](../../docs/spec/v1-architecture-spec.md#19-deployment)):
about 1,900 lane-hours for 2,000 artefacts, within a factor of 3, which is **57 lane-minutes per artefact**.

## S1. Run time, one procedure through every layer and the validator

Subject: `WideWorldImporters.Website.InvoiceCustomerOrders` (140 code lines; the 90th percentile of the 69 corpus
procedures is 146, of the development corpus 107).

Estimate of the lane time for this one procedure, with every layer and both judges, without LLM steps or repair:
- **pass** at most 57 min;
- **fail** over 171 min (three times the spec's figure);
- **unclear** between.

## S2. Statement tracing

Subject: the cursor procedure `RetailSample.sales.uspCloseStaleOrders`, at 5 and at 20 loop iterations.

Ratio = wall-clock of one input verified with full tracing / wall-clock of the same input verified untraced, both sides,
including resetting and loading the data. Full tracing as the spec designs it includes the equivalence guard, so it
runs each side both untraced and traced, collects the checkpoints and compares them. Checkpoints: after every statement
outside loops, once per iteration inside them.
- **pass** the ratio is at most 3 in every repeat at both loop sizes, and so is the ratio of execution time alone
  (the call, without reset and load);
- **fail** the ratio is over 3 in every repeat at either loop size;
- **unclear** otherwise, or if checkpointing after every statement inside loops as well would turn a pass into a fail.

## S3. Z3 on the 10 hardest predicates

Selection: every `WHERE`, `HAVING`, `IF`, `WHILE`, `CASE WHEN` and join condition of the development corpus (the release
hold-out is never read), scored by `select_predicates.py`, highest first, at most two from one artefact.

A predicate is **modelled** when its encoding covers every construct with T-SQL's three-valued logic, the column's
collation and its implicit conversions, the solver gives within 10 seconds an input that makes it true and one that
makes it not true (or shows one of the two impossible), and SQL Server confirms each input. It is **partly modelled**
when that holds only under a bound that the real column or table does not have (a shorter string, a narrower alphabet,
a fixed number of rows in a subquery).
- **pass** at most 3 of 10 are unmodelled or partly modelled;
- **fail** more than 3 of 10 are unmodelled;
- **unclear** otherwise.

The encodings are written by hand for these ten, so they show what the design can reach at best.

## S4. Mutation testing throughput

Subject: the same procedure as S1. Time for the sample the spec affords (300 mutants, or every mutant where there are
fewer), one lane:
- **pass** at most 29 min (half of the 57);
- **fail** over 57 min (mutation alone takes the whole artefact's share);
- **unclear** between.

## S5. The validator's coverage-guided generator

Subject: the same procedure. Coverage of the original's statements and branches, with a budget of 200 inputs, three
generator seeds.
- **pass** at least 95% of statements and 90% of branches, within the budget, on all three seeds;
- **fail** on none of them;
- **unclear** otherwise.

## S6. Reference host and parallelism

No kill criterion: the host is described and the throughput of 1, 2 and 4 concurrent lanes recorded.
