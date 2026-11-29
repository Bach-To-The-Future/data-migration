---
status: accepted
---

# The release hold-out is selected once and recorded, not worked out again

The spec asks for a release hold-out of about a third of the public corpus, "chosen once and deterministically (stratified by artefact type, selected by a hash of the name, recorded in the manifest)", enlarged only from new public or real corpora, and for the rest of the development corpus to be split into a tuning half and a benchmark half. We decided that the rule is run once, that what it chose is kept in `corpus/membership.json`, and that the manifest and every tool take each artefact's set from that record. Nothing works a set out again.

The rule, in `corpus/tools/membership.py`: the hold-out is drawn from the public corpus, for each artefact type on its own, as the third (rounded to the nearest whole number) with the lowest SHA-256 of `release-hold-out`, a line feed and `database.name`, all case-folded. Everything else is halved, again for each type, by the SHA-256 of `tuning-benchmark`, a line feed and the name, an odd artefact going to the benchmark half. The sample corpus is split the same way as the rest of the development corpus. The rule and its tests were committed before it was first run on the corpus, so it could not be adjusted to what it chose.

Made while building [issue #38](https://github.com/Bach-To-The-Future/data-migration/issues/38).

## Considered options

- **Work the sets out from the rule at every build.** One thing fewer to keep, and the byte-for-byte check on the manifest would show a change. But the rule takes a share of each type by rank, so one artefact added to the corpus can move another across the line, into a hold-out that development has already seen or out of one it has not. That is no longer "chosen once".
- **A threshold on each name's hash** (held out if the hash falls in the lowest third of all hashes). It is stable as the corpus grows, with no record. But the share of each type then varies by chance, and with 10 public triggers or 13 public functions it can be far from a third: the spec asks for a stratified selection.
- **A share of each type by rank, run once and recorded (chosen).** Each type gives up its third, and nothing can move later. The cost is a second file that must agree with the corpus: a build fails if the corpus holds an artefact the record lacks, or the record one the corpus lacks.

## Consequences

- A corpus that grows needs an explicit decision about the new artefacts' sets before it builds, and a change to the record that leaves every existing set as it is. The test that runs the rule again over the corpus then has to be changed with it.
- Measurement tools measure the development corpus by default and never generate a held-out artefact; `--release-review` is the one way to the hold-out. This is a guard against accidents, not access control: anyone with the repository can pass the option or read the held-out sources.
- A failing test whose output names a held-out artefact has its whole report withheld. A developer then learns only which test failed, and fixes the failure once it is reproduced on a development artefact, as the spec asks.
- The hold-out was selected after development had seen structural facts about every public artefact (issue #38, "Seen before the selection"). The choice by hash cannot have been steered by them, but the hold-out is not wholly unseen.
