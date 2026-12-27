# Script Migration

Converts the script artefacts of a legacy data platform into equivalent code for a modern data platform. It converts scripts only: it does not move data or schemas.

## Language

### Sources and targets

**Source**:
A legacy platform whose script artefacts are converted, such as SQL Server. A source is a set of artefact types, not a single SQL dialect.
_Avoid_: Source dialect, input language

**Target**:
A platform together with the language of the files produced for it, such as PySpark on Databricks.
_Avoid_: Output dialect, destination

**Client**:
The organisation whose artefacts are converted.
_Avoid_: Customer, end user

**Operator**:
The person who runs the tool on a client's artefacts. In early use the operator is a delivery engineer, not a member of the client's staff.
_Avoid_: User

**Core**:
The part of the tool shared by every source and every target. A new source or target may add operations to the intermediate representation but may never change what an existing one means.

**Engine**:
The whole tool apart from its front ends: the core together with every source and every target.
_Avoid_: Core (when sources and targets are included), backend

**Front end**:
A thin layer through which an operator drives the engine, such as a command line or a graphical interface. It holds no conversion logic.
_Avoid_: UI (when the command line is also meant), app

**Artefact**:
One unit of legacy script handed to the tool: a query batch, stored procedure, view, user-defined function, trigger, SSIS package or SQL Agent job.
_Avoid_: Script (when a specific type is meant), object, file

**Artefact type**:
The kind of an artefact, which decides whether the tool converts it or only recognises it.

**Converted artefact type**:
An artefact type the tool turns into target code.

**Recognised artefact type**:
An artefact type the tool identifies and lists as manual work without producing target code for it.
_Avoid_: Unsupported, skipped

**Table shape**:
The columns and types of a table, used only as input to conversion.
_Avoid_: Schema migration

### Extraction

**Extractor**:
The part of the tool that builds the catalog from a read-only connection to a live server, from folders of exported files, or from both. It never executes client code and never reads a row of client data.

**Catalog**:
The versioned record of everything extracted from a source: table shapes, constraints, references between objects and artefact source code, each fact with where it came from. It is the only thing conversion reads.
_Avoid_: Metadata store, repository

**Snapshot**:
The catalog as one extraction left it. A snapshot never changes, and a run uses exactly one.
_Avoid_: Version, extract

**Raw capture**:
Every row of every metadata view the extractor reads, with every column, kept in the snapshot. Every other fact is built from it, and the final validator rebuilds the original's database from it.
_Avoid_: Dump, raw metadata

**Name adjustment**:
The name the target uses for a source name, by the target's rules, recorded once in the control database. Most names pass unchanged, and are recorded too, so a later name can never take theirs. Later extractions only add to the record, so adding an object never renames an existing one.
_Avoid_: Rename, sanitised name

**Marked secret**:
A span of source text, a job step or a raw row that the extractor's fixed patterns take for a credential or connection detail. It stays in the client's own catalog and is replaced by a named setting wherever text leaves it.
_Avoid_: Masked value (which is what replaces it)

**Control database**:
Where the tool keeps everything it persists for one engagement: catalog snapshots, the run catalog, observations and verdicts, that client's lessons and business-rules file, and the final validator's own evidence. There is one per engagement, and deleting a client's data means deleting it.
_Avoid_: Metadata database, repository

### Conversion

**Intermediate representation**:
The form of an artefact that the core works on, independent of any source or target.
_Avoid_: AST, syntax tree, model

**Lowering**:
Turning a source artefact into the intermediate representation.
_Avoid_: Parsing (which is only its first step), translation

**Raising**:
Rewriting part of an artefact's intermediate representation into a form closer to its intent, such as a cursor loop into a set-based step. Lowering never does this; raising is optional and recorded in the conversion report.
_Avoid_: Optimisation, refactoring

**Faithful form**:
The conversion of an artefact with no raising applied: every construct converted as written. It is always produced.
_Avoid_: Literal translation, baseline

**Raised form**:
The conversion of an artefact after raising. It is delivered only if it passes every check the faithful form passes.
_Avoid_: Optimised version, idiomatic version

**Generation**:
Turning the intermediate representation into target code.
_Avoid_: Translation, transpiling

**External reference**:
A reference from an artefact to an object outside the catalog, such as another database, a linked server or a system object.

**Unresolved external reference**:
A foreign key whose referenced table is missing from the folders an extraction read. The referencing table cannot be recreated faithfully, so artefacts that write it are "Not reconcilable locally" until the export is extended.

**Comparison rule**:
How two strings compare, taken from the collation that governs the comparison: whether case, accents and trailing spaces count, or binary order. Lowering names it on every operation that compares strings, by the source's own precedence (for SQL Server, an explicit `COLLATE` over a column's collation over the database default); two different column collations in one comparison are a conflict, kept as an opaque fragment.
_Avoid_: Collation (which is the setting a rule is taken from), sort order

**Opaque fragment**:
A piece of source kept verbatim, with its position and the reason, because lowering could not express it in the intermediate representation. It is never dropped.
_Avoid_: Flagged fragment (which is target code), unparsed block

**Scope barrier**:
An opaque fragment whose effect on what is in scope cannot be determined, so that everything it might have touched is treated as unknown from that point on. An opaque statement that can change nothing but what it names records those names (`touches`) instead and is not a barrier.

**Scope**:
What is in force at a point of a procedural artefact: its parameters, variables, table variables, temp tables, cursors (declared, and open) and open transactions (the range of levels that may be open, the `BEGIN` statements whose transaction may still be open, the savepoints that may be set), and the position of the last scope barrier before it. Every statement of the representation states it; the core derives it from the statements and the checker derives it again and refuses a difference. A variable is declared for the rest of its batch, not its block; a temp table made or dropped in a branch or a loop "may exist" after it. A rollback undoes the creation of the temp tables made inside the transaction and brings back the ones dropped inside it, but never undoes a table variable; a `TRY` block may stop after any of its statements, so its handler starts in what may be in scope after any of them.

**Divider**:
The core component that splits a long artefact along the boundaries of its statements and nested blocks, never by line count, so that no artefact is rejected for its length. A source's lexer-level division of text that does not parse is separate: it makes opaque fragments.

**Part**:
A run of consecutive statements of one block of an artefact, cut out by the divider, with the whole state its first statement starts in, the blocks around it, the declarations in scope and the labels. Parts together hold every statement once. A part is checked like an artefact. A statement too large for the budget, with nothing inside it to open, is a part of its own, flagged oversize.
_Avoid_: Chunk, segment (a part is cut along the parse tree, never by size alone)

**Generated description**:
A natural-language account of an artefact rendered by fixed rules from its intermediate representation, and so always faithful to it.
_Avoid_: Summary, documentation

**Intent summary**:
An AI-written account of what an artefact is for, written for readers of the conversion report. It is labelled as such, is never shown to a conversion step, and is never the source of truth. It is shown only after a deterministic check: one line of at most 160 characters, its tables and verbs matching the artefact's effects, every word from the artefact's own identifiers or a fixed plain-English list, and no assurance word such as "verified", "safe" or "tested".
_Avoid_: Description (which is generated), explanation

**Context builder**:
The part of the core that assembles everything an AI step is shown. An AI step never gathers its own context, and no model call carries anything over from another, except within one repair run.
_Avoid_: Prompt builder, retriever

**Idiom**:
A sub-pattern of the intermediate representation that recurs across an engagement, with identifiers and literals as placeholders and matched by exact structure only. It is converted once and its verified conversion reused, while every artefact containing it is still tested in full. Deferred from v1 (ADR 0022, amended).
_Avoid_: Template, snippet, cluster (which is a whole artefact)

**Worked example**:
An earlier input and its accepted output, shown to an AI step as a model of what to produce. It comes only from an artefact that reconciled and passed the pool's qualification rules, and is withdrawn if later found wrong. An artefact is never shown an example made from itself, and a benchmark run draws none from the benchmark half of the development corpus.
_Avoid_: Few-shot example, sample

### Conversion output

**Conversion report**:
What a run reports: its report data and the two documents rendered from it, the sign-off document and the engineering report. For each artefact it gives a status, and for each construct whether it was generated, generated with a caveat, raised, left as manual work, failed or blocked, and why.

**Report data**:
The one deterministic record of a run's results from which both report documents are rendered, in HTML and PDF, so that they cannot disagree. It ships with them.
_Avoid_: Report (when the data, not a document, is meant)

**Sign-off document**:
The short report for the client and their analysts, saying in plain words what is converted, what is not and why, and what the client must do, with a signature block that accepts only the converted items. A preview run's sign-off document has no signature block.
_Avoid_: Summary, executive report

**Engineering report**:
The complete report for engineers: every item that is not clean, worst first, every register, and every artefact with all its evidence.
_Avoid_: Technical appendix

**Whole**:
Said of an artefact whose conversion holds no manual work. It says nothing about whether the conversion is right: only reconciliation does that.
_Avoid_: Converted, complete

**Runnable**:
Said of a whole artefact when everything it runs, directly or further down, is whole too: the functions and procedures it calls, the views it reads and the enabled triggers on what it writes. It says nothing about whether reconciliation can execute or compare it.
_Avoid_: Executable, ready

**Flagged fragment**:
A piece of target code the report singles out for review, either because an LLM produced it or because it uses the escape hatch.

**Escape hatch**:
Target code that falls back to embedded SQL because the construct has no reasonable idiomatic equivalent in the target language.

**Session state**:
What generated code carries in place of the legacy database session: temp tables, the open transaction, the last row count, the last identity value and the error being handled. All writes go through it.
_Avoid_: Context (which the context builder assembles), connection

**Single-writer assumption**:
That at most one writer writes a table at any moment, converted or not, across every project in an environment. Emulated transactions, assigned identity values and constraint enforcement are correct only while it holds. Generated jobs enforce it among themselves with write leases.
_Avoid_: Concurrency caveat, exclusive access

**Write lease**:
A claim a delivered job records on a table before its first write to it, or before a constraint check or referential action of its own reads it, kept live by a heartbeat and expiring when the heartbeat stops. A second generated writer that finds a live lease fails at once instead of proceeding.
_Avoid_: Lock (which suggests the database enforces it)

**Error class**:
A neutral kind of failure the core names, such as divide by zero or key violation. Each target maps its runtime's failures to error classes, and each source maps error classes to its own error codes.
_Avoid_: Error number (which belongs to a source), exception type (which belongs to a target)

**Reserved number**:
The error number a source gives to a failure its error mapping does not cover, so that it cannot be mistaken for any error the mapping reproduces. A comparison in the original code against a number the mapping does not cover is flagged in the report.
_Avoid_: Unknown error, default error

**Guarded statement**:
A statement of a procedure that reads `@@ERROR`, run in a block that records the failure and then goes on, ends the procedure, or ends everything, as SQL Server does for that error (ADR 0004).
_Avoid_: Wrapped statement, try block (which is `TRY`/`CATCH`)

**Silent difference**:
A construct whose obvious target equivalent runs without error but gives a different result, such as integer division or trailing spaces in a comparison. Each is an entry in the differences catalogue, identified by its entry ID (such as 3.14).
_Avoid_: Gotcha, incompatibility (which suggests a loud failure)

**Differences catalogue**:
The silent differences as versioned data, split into a source half (how each source construct behaves, in vocabulary terms) and a target half (where the target's built-ins differ, and what reproduces the source), which share entry IDs. Each half speaks only of its own side, and both versions are part of the test definition's fingerprint.
_Avoid_: Tolerance catalogue (one of its uses), gotcha list

**Support library**:
The versioned package that generated code may import to reproduce source behaviour the target lacks.
_Avoid_: Helper library, runtime, utils

### Verification

**Testing module**:
The part of the core that decides whether a conversion is correct, by checks whose outcome never depends on an LLM.
_Avoid_: Validator, QA

**Reconciliation**:
Running an artefact and its conversion on the same data and comparing the results. An artefact counts as converted only if it reconciles and then passes final validation, so in a preview run nothing counts as converted.
_Avoid_: Validation (too broad), testing

**Observation**:
What one execution of an artefact produced, in a form shared by every source and target: result sets, output parameters, return value, row counts, any error raised, messages printed, and the state afterwards of every table it wrote, directly or through triggers and foreign-key actions, and of every table it read, so that a write only the generated code makes is seen. It includes the identity counter each written table is left with.
_Avoid_: Result, output

**Checkpoint**:
The part of an observation taken after one statement: the variables, temp tables and rows written at that point.
_Avoid_: Trace, snapshot

**Instrumented copy**:
A copy of an original into which the parser inserts statements that report checkpoints. It supplies checkpoints only, never the expected results, and is trusted only where it behaves exactly as the original does.
_Avoid_: Traced original, debug build

**Mutant**:
A copy of generated code with one small fault planted, which the tests must catch. One that is never caught is a survivor.
_Avoid_: Fault injection (which suggests runtime faults)

**Work budget**:
The fixed, versioned amount of testing one verification may do, counted in runs rather than time, so the same inputs always get the same verdict. Only the mutant sample and the number of the final validator's inputs shrink to fit it. A clock limit is only a safety stop, and what it stops is an incomplete test.
_Avoid_: Time budget (for the amount tested), timeout

**Verdict**:
The testing module's judgement of one artefact: a result for each layer of checks and one overall outcome, with the evidence behind it. No LLM takes part in it and nobody can change it.
_Avoid_: Test result, status (which is what the conversion report shows a reader)

**Hold-out seeds**:
Seeds for generating test data that are kept from every step able to change the conversion, and used once, for the final verdict.
_Avoid_: Test set, validation set

**Final validator**:
An independent audit that executes the delivered project in a fresh sandbox against the original, sharing no code with the testing module and nothing of its evidence. It runs after the pilot, on demand to confirm a lesson, and on the whole project after the consistency pass. An artefact that fails it is not converted.
_Avoid_: Second testing module, QA pass

**Data-quality dimension**:
One of seven headings under which every difference found by reconciliation is reported: completeness, uniqueness, validity, accuracy, consistency, conformity and timeliness.

**Domain profile**:
A versioned description of the business sense of one industry's data, shipped with the tool, which synthetic data follows for most rows.
_Avoid_: Data profile (which would mean profiling client data)

**Business-rules file**:
Optional engagement input from the operator or the client's analyst that describes their data's business sense. Only the testing module and the step proposing test inputs read it.

**Business invariant**:
A property every output must keep, such as postings netting to zero, checked on both sides of a reconciliation.

**Pre-existing issue**:
A defect in the legacy logic itself, such as a business invariant the original breaks or a result that depends on the query plan. It is flagged beside the verdict and never changes it.
_Avoid_: Bug (which could mean a conversion failure)

**Remote tier**:
A real platform instance, source or target, provided for an engagement, where reconciliation runs what the sandbox cannot. It receives synthetic data only, is never a production system, and the tool refuses to use it unless its guard's checks pass.
_Avoid_: Cloud sandbox, production

**Tester login**:
The login the tool uses on a source-side remote tier, to create its own scratch databases and run code there. It is never the extractor's login, and the extractor's login is never used there.
_Avoid_: Service account, admin login

**Validation result**:
The final validator's unchangeable record for one artefact: passed, failed or not validated. It is kept beside the verdict, never merged into it.

**Converted**:
The status of an artefact whose verdict is "Reconciled" and whose validation result is "passed". No other combination counts.
_Avoid_: Done, migrated, translated

**Audit sample**:
Unchanged artefacts that a run validates again with fresh seeds, chosen at random, although their earlier validation result still stands.

**Development corpus**:
The sample corpus and the public corpus minus the release hold-out: everything the tool may be developed, calibrated and benchmarked on.
_Avoid_: Training set

**Release hold-out**:
A fixed part of the public corpus never used to develop the tool, on which each release's acceptance criteria are measured and its headline numbers are taken.
_Avoid_: Hold-out seeds (which are test data inside one verification), test set

**Not reconciled**:
The report status of every artefact in a preview run. It is also the outcome of a verdict in which nothing failed while a layer, or something a layer needs for that artefact, is not built yet: without every layer, nothing is reconciled. It is never reported as converted.

**Preview run**:
A run with reconciliation disabled. Its report says so on its first line, and every artefact in it is not reconciled.
_Avoid_: Dry run, quick run

**Sandbox**:
A disposable instance of a source and a target that the tool controls fully. Reconciliation runs on it with synthetic data, and procedure result shapes are described on it.

**Sandbox fault**:
A failure of the sandbox itself, not of the original or the generated code, that survives its limited retries. The artefact's verdict is "Not tested: sandbox fault": it is not converted, is not sent to repair, and is tested again on the next run.
_Avoid_: Infrastructure error, flaky test, failed conversion

**Result shape**:
The columns of a procedure's first result set, or of a view or function. A procedure's is described in the sandbox, or taken from the client administrator's export, because the extractor's login never holds `EXECUTE`. One that SQL Server cannot describe is recorded as "could not be described", with the reason.

**Synthetic data**:
Rows generated from the catalog rather than copied from a client, deliberately including edge cases.

**Corpus**:
A set of artefacts used to judge the tool. The sample corpus is written for this project, the public corpus comes from published sample databases, and the real corpus comes from a client and is kept outside this repository.

### Learning

**Repair patch**:
A fix repair made to a region produced by deterministic rules, kept and reapplied on every regeneration while the region's inputs are unchanged, and flagged as model-produced.
_Avoid_: Hand edit, override

**Code-level patch**:
A repair patch made to generated code because the representation cannot express the fix. It states why, is listed in the report for a reviewer, marks the region's generated description as not generated from the representation, and drafts no lesson. Repair otherwise changes the representation, and the target's generator turns it into code again.
_Avoid_: Hand edit, hotfix

**Lesson**:
A recorded correction the tool applies to later conversions: a lesson pattern, the symptom it answers, a fix, its evidence and a status. A reviewer's fix is a lesson with a human source.
_Avoid_: Rule (which is fixed code in the tool), memory, feedback

**Lesson pattern**:
The structural pattern on the intermediate representation that decides where a lesson applies. Names and literals in it are placeholders, and it matches exactly, never by similarity.
_Avoid_: Trigger (which is a database trigger), condition, match rule

**Global lesson**:
A lesson made of abstract patterns only, with no client code, names or data, shared by every engagement through the tool's releases.

**Client lesson**:
A lesson that may refer to one client's objects. It applies only to that client's runs and is deleted with that client's data.

**Lesson set**:
The lessons in force for a run, with a version. Every result records the version it was verified under.

**Confirmation gate**:
What a lesson must pass to be applied beyond the artefacts it came from: it fixes them, and breaks nothing in the known-good suite.

**Known-good suite**:
Artefacts whose conversions reached "Reconciled", re-run to show a change breaks nothing.
_Avoid_: Regression suite (which also holds the known-bad cases)

**Known-bad case**:
A wrong conversion kept so that the tests must keep rejecting it.

**Consistency pass**:
The last stage of a run, which re-verifies every artefact under one frozen lesson set.

**Region replacement**:
Target code a reviewer supplies for one region of one artefact, as a client lesson. It is regenerated into the output each time, tested like any other code and flagged in the report.
_Avoid_: Hand edit, override, patch

### Autonomy

**Autonomy level**:
How much a component decides for itself: deterministic code, LLM step, or agent.

**LLM step**:
One model call with a fixed prompt at a fixed point in a pipeline written in ordinary code. It stays an LLM step when that code makes several calls for candidates, or calls again after a failed check: the code, not the model, decides what happens next.
_Avoid_: Agent (unless the model chooses its own next step)

**Candidate**:
One of several outputs an LLM step produces for the same input. Those that pass every check are kept, and a fixed rule picks one.
_Avoid_: Sample, attempt

**Model tier**:
A named pairing of a model and an effort level that an AI step can be routed to. Tiers are ordered; a retry after a failed check moves one tier up.
_Avoid_: Model size, quality level

**Complexity score**:
A number computed by code from the intermediate representation of the fragment or region an AI step handles, which decides the lowest tier the step may use.
_Avoid_: Difficulty (which suggests a judgement)

**Agent**:
A model in a loop that chooses its own next step and tools.
_Avoid_: Using "agent" for any module or any component that calls an LLM

**Fixed loop**:
An LLM step that code calls a bounded number of times, handing each stateless call the evidence it needs and the results of the earlier calls. The code, not the model, chooses what each call is shown and when to stop. It is the comparator an agent has to beat.
_Avoid_: Agent (the model chooses nothing)

**Orchestrator**:
The component that decides which step runs next for each artefact in a run. In v1 it is the plain pipeline, ordinary code; an agentic orchestrator is deferred (ADR 0020, amended).

**Run plan**:
The order a run must keep: its phases, and which artefacts must be verified before which. It is computed by code before any conversion and recorded in the run catalog. Within it, the orchestrator chooses what to take next.
_Avoid_: Schedule, queue

**Pilot**:
The construct-diverse set of artefacts a run converts and verifies before the rest, so that most lessons are learnt first.
_Avoid_: Sample (which is the sample corpus), first batch

**Run catalog**:
The record of every step taken during a run, from which a re-run replays earlier steps instead of deciding them again.
_Avoid_: Log, checkpoint store
