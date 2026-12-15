# Drift detection and fresh-reviewer passes

Two checks on the design documents, from the trial of the [Elephant-Goldfish Model plugin](https://github.com/google/elephant-goldfish-model) (Apache 2.0) on 15 December 2026. They are tools of the development process, never part of the engine or of delivered code.

**What is used.** The plugin `egm` 0.2.0 (commit `1843d18`), installed for the user with `claude plugin marketplace add google/elephant-goldfish-model` and `claude plugin install egm@egm`. Only `egm-drift-report`, `egm-review` and the review agents are used. Not used: its brainstorm, draft, bootstrap, lite, resolve and review-loop skills, and its `concepts_brief.md`, `design_draft.md` and `docs/designs/` files. The plugin registers them all the same, so this is a rule, not a block. After an update of the plugin, check again what this page says about isolation.

Both skills can only be started by a person (`/egm:egm-drift-report`, `/egm:egm-review`). A session asked to run one reads its `SKILL.md` and follows it.

## Drift report

**When.**

- **Before each release,** over all of `docs/spec/` and `docs/adr/` against `engine/`.
- **After a large ticket,** over the ADRs and spec sections it implements or amends. Large means it added or amended an ADR, added a module, or merged in slices.

**Rules.**

- **It only reports.** Nothing changes until the owner decides which side of each finding is wrong.
- Each finding quotes the passage, names the code, says whether it was run or only read, and carries a recommendation. Findings are ranked by risk.
- Something not built that an open ticket owns (`python tools/tickets.py`) is listed apart, not as drift.
- An approved finding becomes a ticket under the right parent ([issue tracker](issue-tracker.md)).
- The report is `docs/research/drift-report-<date>.md`, in place of the skill's file name, and says what it did not compare.
- The skill also asks for every behaviour that no document mentions. Do not: on this engine it buries the disagreements.

The [first report](../research/drift-report-2026-12-15.md).

## Fresh-reviewer pass

**The standard is the prompt below, run on the plugin's review agents. `egm-review` itself is not the standard pass.** It does not meet the isolation required here: a fresh subagent that sees only the document and its referenced sources, and lists every file it opened.

| Requirement | `egm-review` as shipped |
|---|---|
| Fresh subagent | **Met.** No parent conversation, no `CLAUDE.md`, no memory |
| Sees only the document and its sources | **Not enforced.** The agents can read and search the whole disk. Two of three stayed within what they were given; the code-reading one also searched the spec, the tests, the README and `.git` |
| Lists every file it opened | **Not met.** No reviewer is asked to. Two of three said what they had read; the one that read most named only its main files |
| Referenced sources | **Partly.** It adds linked files in the repo by itself; a linked issue is left out unless someone approves and saves it |
| Also in the reviewer's context | Git status, recent commit subjects, the git user name and the working directory |

It is also built around files and gates this repo does not use: five stages with their own report files, and a "resolve" option that edits the document under review.

Its reviewers are worth keeping. On [ADR 0021](../adr/0021-delivered-jobs-hold-a-write-lease-on-every-table-they-write.md) they led to two defects that were then reproduced and one confirmed by reading the code, none of which the drift pass had found ([report](../research/drift-report-2026-12-15.md), findings 1, 3 and 4).

**When to run the standard pass.** Before the owner is asked to accept a new or materially amended ADR that bears on client data or on a verdict, and after a spec section is rewritten.

**Procedure.**

1. Make a new folder outside the repository. Copy in the document and every source it references, saving each linked issue as a file (`gh issue view <number> --comments`).
2. Spawn a new agent for each lens, never a fork or a resumed one: `egm:egm-design` for the design, `egm:egm-comprehension` (document only, no sources and no standard) for whether it reads cold. These two agent types leave out `CLAUDE.md`; a general-purpose agent does not.
3. Give it this prompt, with the paths filled in (the persona and standard are under the plugin's folder, `~/.claude/plugins/cache/egm/egm/<version>/`):

   ```
   Mode: REVIEW
   Target: <folder>/<document> (whole file)
   Persona file: <plugin>/agents/design_critic.md
   Document standard: <plugin>/resources/document_standards/feature-spec-standard.md
   GoldfishContext: the other files in <folder>

   Isolation rules for this review:
   1. Besides your persona file and the document standard, open only files inside <folder>. Do not search or read anywhere else. A link that does not resolve inside that folder is unavailable to you.
   2. Ignore any git status or commit history in your context.
   3. End your report with a section "Files opened" listing every file you read or searched, one path per line.
   ```

4. **Check the list against the transcript** (`~/.claude/projects/<project>/<session>/subagents/agent-*.jsonl`, its `tool_use` entries). The folder rule is an instruction, not a block: a reviewer that opened anything else is discarded and run again.
5. Put the findings to the owner. Nothing in the document changes without their decision.

For a review of the whole spec, use a model other than the one that wrote it, as [issue #28](https://github.com/Bach-To-The-Future/data-migration/issues/28) did.

**Checking a document against the code** is a different question, and isolation cannot hold for it: `egm:egm-codebase-details`, told which trees it may read, with the same "Files opened" section.

**When to use `/egm:egm-review`.** As a second, wider opinion on a high-risk design, when the owner starts it. Its findings do not replace the standard pass, and its "resolve" option is not used.
