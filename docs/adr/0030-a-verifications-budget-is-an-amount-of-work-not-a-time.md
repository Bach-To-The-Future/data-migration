---
status: accepted
---

# A verification's budget is an amount of work, not a time

[The early spikes](0029-the-early-spikes-tracing-is-affordable-mutation-testing-is-not.md) found that verifying one long procedure costs far more than the 57 lane-minutes the deployment estimate allows, so a verification needs a limit that cuts something. The owner decided on [issue #301](https://github.com/Bach-To-The-Future/data-migration/issues/301), on 26 December 2026: **the limit is a fixed, versioned amount of work, so the same inputs always get the same verdict.** 57 lane-minutes is the target it is sized against, not a clock that stops a run.

- **Only the mutant sample and the number of the final validator's inputs may shrink.** Hold-out seeds and expression checks never do, and neither do the silent-difference helper swaps, which are all run.
- **Anything left out is named** in the report, and a mutant sample too small to judge cannot give a plain "Reconciled".
- **A clock limit is only a safety stop.** What it stops is an incomplete test, never a pass or a failure.

The size of the budget and the smallest sample that can be judged are calibrated ([issue #76](https://github.com/Bach-To-The-Future/data-migration/issues/76)). Neither can be sized until a run of generated code is much faster ([issue #304](https://github.com/Bach-To-The-Future/data-migration/issues/304)).

## Considered options

- **A time budget per artefact, whose overrun is reported as a degradation** (what the architecture review asked the spike to propose). Simple, and it bounds the cost of a run directly. Rejected: how much is tested would then depend on the machine and its load, so the same inputs could be "Reconciled" on one run and not on the next.
- **No budget:** every mutant and every input, however long it takes. Rejected: at the measured speed, 3,000 long procedures take about 100,000 lane-hours.
- **A fixed amount of work (chosen).** The cost: the time a run takes is only estimated, and a faster machine tests no more than a slow one.

## Consequences

- The budget is part of the test definition, so changing it changes the fingerprint, and a verdict reached under another one is stale.
- A verification stopped by the clock is never reused, since another run might finish it.
