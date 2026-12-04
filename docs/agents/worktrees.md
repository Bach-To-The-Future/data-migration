# Working in parallel: worktrees and the shared sandbox

Several sessions may implement different tickets at once. Each works in its own git worktree, and all of them share one sandbox: one SQL Server and one Postgres server, started once by `python corpus/build.py`. Standing rule 1 in [`CLAUDE.md`](../../CLAUDE.md) sets the workflow. This note holds the mechanics.

## The workflow

1. From the main checkout, `git worktree add ../data-migration-wt-<ticket> -b ticket-<number> master`.
2. Copy `sandbox/.env` into the worktree's `sandbox/`. It is not tracked, and the compose file reads it.
3. Work there, tests first. Run the checks with `sh sandbox/engine-tests.sh` (arguments go to pytest; with no fast gate yet it runs the whole suite, which takes about an hour, so for a push run lint, types and the tests of the changed area instead, for example `docker compose -f sandbox/docker-compose.yml --profile tools run --no-deps --rm -T tools python -m pytest <files>`, and say in the pull request which you ran). The script mounts the worktree it sits in, and leaves a running sandbox alone (`--no-deps`): without that, compose would recreate the shared SQL Server because its configuration, which names the worktree's paths, differs.
4. When the ticket is done: `git fetch && git rebase origin/master`, run lint, types and the changed area's tests again, push the branch (`git push -u origin ticket-<number>`) and open a pull request (`gh pr create`) whose description says `Closes #<number>`: the merge closes the ticket, and the issue is never closed by hand before the pull request has merged (a ticket that is merged in slices has the first slices say `Refs #<number>` instead). **GitHub enforces the rest** (branch protection on `master`): the CI check `build-and-check`, which runs the full suite, must pass, and the branch must be up to date with `master`, for the owner too, so a push to `master` is refused. If `master` moves while the run is going, rebase again and wait for a fresh run: a rebase that changes the tree is never merged on the strength of the old one. Merge when it is green (`gh pr merge <number> --rebase --delete-branch`). Then, from the main checkout, `git pull --ff-only` and `git worktree list`. **`gh` (2.99.0 and later) removes the linked worktree where the pull request's branch is checked out, and deletes the local and the remote branch, as part of `--delete-branch`, so after a merge your worktree and branch are usually already gone: that is expected.** It never force-removes a worktree with uncommitted changes: it warns and leaves the worktree and the local branch, and then `git worktree remove ../data-migration-wt-<ticket>` and `git branch -d ticket-<number>` are yours to run. A ticket that is not finished may be merged in slices this way, and stays open.
5. Docs-only changes (the files named in rule 1) go through a pull request too, the same way: a short-lived branch from any checkout, `gh pr create`, merged when the check is green and the branch is up to date.

A rebase can conflict with another session that changed the same file. Resolve it, and run the checks again after, not before.

**Never remove a worktree with `--force`.** Commit or stash everything first, and let `git worktree remove` refuse if anything is uncommitted: its refusal is the check that nothing is about to be lost. Forcing the removal deletes uncommitted work with no way back (it has happened: review fixes made after a squash were lost this way and had to be written again). The same holds for `git branch -D`: use `-d`, which refuses a branch that is not merged. Before removing, `git status` must be clean and the branch's commits must be on `master`.

**The one exception: blind-build's throwaway worktrees** (standing rule 6). The `blind-build` skill gives its agents and its evaluation worktrees of their own, outside the ticket's worktree. Their changes are never committed there; they leave as patches, and each throwaway worktree gets `sandbox/.env` through the contract's install command. A session may remove those worktrees with `git worktree remove --force`, and their branches with `git branch -D`, only when all of these hold:

- this blind-build run recorded the worktree or branch as created by itself: a path its agents' results name, or the evaluation worktree it added, confirmed in `git worktree list`;
- the run's patches are committed on the ticket's branch;
- that commit is verified to contain them: `git show --stat <commit>` lists every file the patches name, and `git apply --check --reverse` of the patches succeeds in the ticket's worktree.

Never for the ticket's own worktree or branch, which follow the rules above, and never for one that another run or session created.

**A session removes only the worktree and the branch it created itself, never another session's, even one that looks finished** (its pull request merged, its directory idle, its branch gone from the remote). Another session may still be working in it, or may be about to remove it as part of its own step 4, and a worktree that disappears under a running session loses what that session had not yet committed. `git worktree list` shows what exists; leave every entry that is not yours, and if one looks abandoned, say so to the owner instead of removing it.

## Names that never collide

Every scratch database, schema and engagement created by the tests or the engine carries a per-run suffix, so one run never drops or reads another's.

- **Tests.** `conftest.RUN` is eight hexadecimal characters, new for each pytest process (`MIGRT_TEST_RUN` fixes it, for a test that starts runs of its own). The suite's scratch databases are `MigrtExtractTest_<RUN>` (`conftest.SCRATCH`) and `MigrtShapeTest_<RUN>`; engagements, and so their Postgres control databases, are `test_<RUN>_<unique>`; logins are `t_<unique>`. Tests refer to a scratch database by the variable, never by a literal name. A new test that creates a database, schema, login or engagement names it from `RUN` or a fresh UUID.
- **The engine.** The sandbox's scratch databases for result shapes are `migrt_sandbox_<label>_<unique>`, and reconciliation's are `migrt_reconcile_<label>_<unique>`, each with a database snapshot named after it (`..._snapshot`) and, while an input runs, an Extended Events session `migrt_reconcile_xe_<unique>`. `engine.Sandbox(..., label=...)` sets the label; the tests pass `RUN`, and a test that looks for its own leftovers filters on it. Each reconciliation also has a Spark process and a temporary folder of its own (`migrt_reconcile_<label>_*`), which it removes when it closes.
- **Corpus databases** (`RetailSample`, `AdventureWorks2022`, `WideWorldImporters`) are shared and read-only for tests. A test that changes one builds a scratch copy instead.

`engine/tests/test_parallel_runs.py` runs two pytest processes at once against the one sandbox, and two descriptions at once, and fails if either touches the other's objects.

## What a crashed run leaves

A run that is killed leaves its databases behind: `SELECT name FROM sys.databases WHERE name LIKE '%[_]<RUN>'`, `migrt[_]sandbox[_]%` and `migrt[_]reconcile[_]%` (drop a database's snapshot before the database), and possibly an event session (`SELECT name FROM sys.server_event_sessions WHERE name LIKE 'migrt[_]reconcile[_]xe[_]%'`). Drop the ones whose run is no longer going. Leftovers do not affect other runs.
