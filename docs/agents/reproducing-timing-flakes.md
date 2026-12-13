# Reproducing a timing flake

A test that fails now and then under load, and passes alone, usually rests on a margin of real time: a deadline, a `time.sleep` that is "long enough", a bound on elapsed time, or a lease and a heartbeat judged on the wall clock. Do not wait for the load to come back, and do not guess. Force the stall.

## Freeze the container at the suspected moment

`docker pause <container>` stops every process in the container while the wall clock goes on, as a machine swapping under memory pressure does. A test whose margin is shorter than the pause fails on demand, with its original failure message.

1. Name the test container: `docker compose -f sandbox/docker-compose.yml --profile tools run --no-deps --rm -T --name <name> tools ...`.
2. At the suspected moment, have the test touch a marker file under the worktree (it is mounted at `/work`) and sleep a few seconds. A fixture that wraps the call just before the step you suspect does this without editing the test.
3. On the host, loop while the run lasts: when the marker exists, remove it, `docker pause <name>`, sleep longer than the margin (33 s for a 30 s expiry), `docker unpause <name>`.
4. Run the test several times. The one in [#197](https://github.com/Bach-To-The-Future/data-migration/issues/197) failed 6 of 6 this way, with the failure the ticket had seen once.

## Show the fix with the same freeze

Run the unfixed test and the fixed one through the same freeze. Copy the unfixed module from `master` under another name (`git show master:engine/tests/<file>.py > engine/tests/<scratch>.py`), import the module by name from the scratch test, and select only those tests with `-k`: a star import collects every test of the module. Red before, green after, 6 of 6 each.

## Notes

- Load alone seldom reproduces a flake whose margin is 30 s. Measuring tells how near it comes (log the age a test sees against its expiry), but only a stall shows the failure.
- The fix is to take the real clock out of the judgement, not to widen the margin: see `StoppedClock` in `engine/tests/test_support_leases.py`.
- Keep scratch files out of the worktree before the gate (move them to the scratchpad): an untracked file makes `tools/changed_tests.py` select every slow test.
- Two Spark containers beside the sandbox's SQL Server do not fit in 11.7 GB of Docker memory (4 GB drivers, 4 GB SQL Server): the VM swaps, which is how a real stall happens.
