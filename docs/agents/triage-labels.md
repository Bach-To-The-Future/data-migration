# Triage Labels

The skills speak in terms of five canonical triage roles. This file maps those roles to what this repo's issue tracker uses. Three have a label. The other two are shown by the lack of one, and no label is created for them.

| Role in mattpocock/skills | In our tracker                                       | Meaning                                  |
| ------------------------- | ---------------------------------------------------- | ---------------------------------------- |
| `needs-triage`            | No label: an open issue with neither `ready-for-*`   | Maintainer needs to evaluate this issue  |
| `needs-info`              | No label: the same, with a comment asking for it     | Waiting on reporter for more information |
| `ready-for-agent`         | `ready-for-agent`                                    | Fully specified, ready for an AFK agent  |
| `ready-for-human`         | `ready-for-human`                                    | Requires human implementation            |
| `wontfix`                 | `wontfix`                                            | Will not be actioned                     |

When a skill mentions a role (e.g. "apply the AFK-ready triage label"), use what this table gives for it. Where it gives no label, apply none and remove any `ready-for-*` label.

A defect also carries `bug`. It says what kind of issue it is, not where it stands.

Grouping parents hold no work of their own, carry no label and are not waiting for triage ([issue tracker](issue-tracker.md), Which parent a new ticket goes under).
