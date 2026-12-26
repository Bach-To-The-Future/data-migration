# Early spikes (issue #84)

Throwaway measurement code for the run-time, tracing, Z3, mutation, validator-coverage and host spikes. Nothing here is
part of the tool, and nothing imports it. [criteria.md](criteria.md) holds the kill criteria, committed before the first
measurement run.

## Running

Timings come from CI runners only: `gh workflow run spikes.yml --ref <branch>`, or push a branch named `spike-run/<any>`.
`-f only="run-time z3"`, or a branch name ending `+run-time+z3`, starts just those.
Each job builds its own sandbox and uploads its figures. Then:

    gh run download <run id> -D spike-run
    python prototype/spikes/report.py spike-run

Locally, inside the toolbox, a spike runs as `python prototype/spikes/<name>.py` (`spike_z3.py` needs
`pip install z3-solver==4.15.4.0` first). Local timings are not reported.

## What is here

| File | What it is |
|---|---|
| `check_equivalence.py` | The spikes' own test: each hand-written module gives what SQL Server gives, traced or not |
| `common.py`, `sides.py`, `target_child.py` | The procedure taken through the engine as built, and both sandbox sides |
| `trace_sql.py` | The instrumented copy of the original |
| `hand_written/` | Hand-written PySpark for the two subject procedures |
| `spike_*.py`, `mutate.py`, `select_predicates.py` | One per spike |
| `report.py` | Figures to verdicts and estimates |
| `jobs.py` | The jobs a run starts |

## Where it departs from the tool as built

The generator converts neither subject procedure, so hand-written code stands in. `common.WORKAROUNDS` lists the rest, and
every results file repeats them.
