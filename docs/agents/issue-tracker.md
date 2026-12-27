# Issue tracker: GitHub

Issues and specs for this repo live as GitHub issues. Use the `gh` CLI for all operations.

## Conventions

- **Create an issue**: `gh issue create --title "..." --body "..."`. Use a heredoc for multi-line bodies.
- **Read an issue**: `gh issue view <number> --json title,body,labels,comments`, filtering comments with `--jq` where needed. The plain `gh issue view <number> --comments` can print nothing at all in a non-interactive shell.
- **List issues**: `gh issue list --state open --json number,title,body,labels,comments --jq '[.[] | {number, title, body, labels: [.labels[].name], comments: [.comments[].body]}]'` with appropriate `--label` and `--state` filters.
- **Comment on an issue**: `gh issue comment <number> --body "..."`
- **Apply / remove labels**: `gh issue edit <number> --add-label "..."` / `--remove-label "..."`
- **Close**: `gh issue close <number> --comment "..."`

Infer the repo from `git remote -v`; `gh` does this automatically when run inside a clone.

## The build tickets and their blocking graph

`python tools/tickets.py` lists every build ticket (sub-issues of #35, and their sub-issues in turn: GitHub holds at most 100 under one parent and #35 is full, so later tickets sit under open grouping parents, as the next section says) on one line each, with its open blockers, and checks the blocking graph for cycles. `--ticket N` shows what blocks one ticket and what it blocks; `--open` and `--json` filter and format. Use it instead of looping `gh issue view` over tickets, and after changing any blocking edge.

### Which parent a new ticket goes under

#35 is full (100 sub-issues), so a new build ticket is made a sub-issue of the open grouping parent for its kind. A grouping parent holds no work of its own, sits under #35 itself, and closes when every ticket under it does. `tools/tickets.py` lists everything under #35 at any depth, so it finds tickets under a grouping parent too.

| Kind of ticket | Parent |
|---|---|
| Procedural generation | [#151](https://github.com/Bach-To-The-Future/data-migration/issues/151) |
| Lowering gaps, and constructs that read the server | [#152](https://github.com/Bach-To-The-Future/data-migration/issues/152) |
| Build infrastructure and developer tooling: CI, the sandbox and its toolbox image, the test gate, the tools under `tools/` that serve the build | [#175](https://github.com/Bach-To-The-Future/data-migration/issues/175) |
| Defects and hardening of the shipped support library (`engine/src/migrt_spark/`); new helpers stay with the build tickets that own them | [#183](https://github.com/Bach-To-The-Future/data-migration/issues/183), which is top-level |
| Something the spec or an ADR requires that a closed build ticket left unbuilt, outside the support library (typically found by a [drift report](design-reviews.md)) | [#225](https://github.com/Bach-To-The-Future/data-migration/issues/225) |
| Client text the support library cannot yet reproduce: more collations, code pages and character forms, and warnings about them | [#262](https://github.com/Bach-To-The-Future/data-migration/issues/262) |
| Work deferred from v1, each ticket with the trigger that brings it back | [#328](https://github.com/Bach-To-The-Future/data-migration/issues/328) |
| Anything else | A new grouping parent for that kind |

[#183](https://github.com/Bach-To-The-Future/data-migration/issues/183) is not a sub-issue of #35, by the owner's decision, so `python tools/tickets.py` does not list its tickets and does not check their edges for cycles. Run `python tools/tickets.py --parent 183` as well when looking for work. A ticket under #35 that one of them blocks still shows that blocker.

To make a new grouping parent:

1. Move one finished, closed ticket of that kind from #35 to the new parent, to free a slot in #35. Choose a ticket whose blocking edges no open ticket still waits on.
2. Make the new parent a sub-issue of #35.
3. Add a row to the table above.

Moving a ticket keeps its blocking edges. Update the `## Parent` link at the top of its body.

## Pull requests as a triage surface

**PRs as a request surface: no.** _(Set to `yes` if this repo treats external PRs as feature requests; `/triage` reads this flag.)_

When set to `yes`, PRs run through the same labels and states as issues, using the `gh pr` equivalents:

- **Read a PR**: `gh pr view <number> --comments` and `gh pr diff <number>` for the diff.
- **List external PRs for triage**: `gh pr list --state open --json number,title,body,labels,author,authorAssociation,comments` then keep only `authorAssociation` of `CONTRIBUTOR`, `FIRST_TIME_CONTRIBUTOR`, or `NONE` (drop `OWNER`/`MEMBER`/`COLLABORATOR`).
- **Comment / label / close**: `gh pr comment`, `gh pr edit --add-label`/`--remove-label`, `gh pr close`.

GitHub shares one number space across issues and PRs, so a bare `#42` may be either: resolve with `gh pr view 42` and fall back to `gh issue view 42`.

## When a skill says "publish to the issue tracker"

Create a GitHub issue.

## When a skill says "fetch the relevant ticket"

Run `gh issue view <number> --comments`.

## Wayfinding operations

Used by `/wayfinder`. The **map** is a single issue with **child** issues as tickets.

- **Map**: a single issue labelled `wayfinder:map`, holding the Notes / Decisions-so-far / Fog body. `gh issue create --label wayfinder:map`.
- **Child ticket**: an issue linked to the map as a GitHub sub-issue (`gh api` on the sub-issues endpoint). Where sub-issues aren't enabled, add the child to a task list in the map body and put `Part of #<map>` at the top of the child body. Labels: `wayfinder:<type>` (`research`/`prototype`/`grilling`/`task`). Once claimed, the ticket is assigned to the driving dev.
- **Blocking**: GitHub's **native issue dependencies**, the canonical, UI-visible representation. Add an edge with `gh api --method POST repos/<owner>/<repo>/issues/<child>/dependencies/blocked_by -F issue_id=<blocker-db-id>`, where `<blocker-db-id>` is the blocker's numeric **database id** (`gh api repos/<owner>/<repo>/issues/<n> --jq .id`, _not_ the `#number` or `node_id`). GitHub reports `issue_dependencies_summary.blocked_by` (open blockers only, the live gate). Where dependencies aren't available, fall back to a `Blocked by: #<n>, #<n>` line at the top of the child body. A ticket is unblocked when every blocker is closed. **A blocking edge means a real build dependency only, never priority:** a ticket blocks another only if the other cannot be built and tested until it is. The one other use is the release: an edge to the release gates, [#75](https://github.com/Bach-To-The-Future/data-migration/issues/75), is only for a data-safety bug, a silent wrong result, or work the measurement itself needs. Every open data-safety bug (an issue labelled `bug` under [#183](https://github.com/Bach-To-The-Future/data-migration/issues/183)) blocks it, so give a new one that edge when it is filed. A construct that is not built yet needs no edge: #75 fails a release while a manual item in the corpus has a `waits_for`, so its ticket holds the release back through the measurement (decided by the owner on 27 December 2026). Priority is the order of the sub-issues under their parent, said in a note in the parent's body.
- **Frontier query**: list the map's open children (`gh issue list --state open`, scoped to the map's sub-issues / task list), drop any with an open blocker (`issue_dependencies_summary.blocked_by > 0`, or an open issue in the `Blocked by` line) or an assignee; first in map order wins.
- **Claim**: `gh issue edit <n> --add-assignee @me`, the session's first write.
- **Resolve**: `gh issue comment <n> --body "<answer>"`, then `gh issue close <n>`, then append a context pointer (gist + link) to the map's Decisions-so-far.
