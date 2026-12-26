# TODO — Open work

This file holds the recommended order, the constraints that several tasks share, the index of open tasks and the index of deferred findings. [README.md](README.md) owns how tasks are recorded, bounded and closed.

- Read [WORKFLOW.md](../WORKFLOW.md), [AGENTS.md](../AGENTS.md), [DESIGN.md](../DESIGN.md) and the relevant operating instructions in the [project README](../README.md) before you accept an implementation task.
- A recorded task is not permission to combine unrelated changes or to redesign the service.
- For a group of related tasks, use the [grouped task execution skill](../.agents/skills/grouped-task-execution/SKILL.md).

## Recommended order

The tasks below implement the [coordinator redesign](../DESIGN.md#coordinator-redesign):

1. [T11](open/T11.md) and [T12](open/T12.md): the store and the service clients, which are independent of each other.
2. [T13](open/T13.md), then [T14](open/T14.md): the workflow loop, then the API.
3. [T15](open/T15.md): the offline end-to-end tests.
4. [T16](open/T16.md): the switch-over, which also waits for the deployments of the services.

[T10](closed/T10.md), the foundation, is done.

These items are outside the sequence:

- The [transcription redesign handoff](../TRANSCRIPTION_REDESIGN.md) is the history of the coordinator redesign.
- T12 needs the contract of T28 in `media-transcriber` (submission IDs).
- [D63](../DESIGN.md#d63) to [D78](../DESIGN.md#d78) are the product decisions that bind every task. The older ones describe the old system.

## Shared constraints

**Evidence.** An entry keeps the status of its original assessment. It does not claim current validation.

- **Validated** means that source inspection or a recorded command supported the finding at the cited revision.
- **Not independently validated** means that the finding came from a user request without separate evidence.
- Revalidate a finding before implementation. A historical line number locates code only at its assessment revision.
- [project-reviews.md](../project-reviews.md#evidence-provenance) holds the reviews of 2026-07 and 2026-09, with their revisions, environments, methods and limitations. Their gate results neither certify nor block today's tree.

**Checks that match the change.** WORKFLOW and AGENTS own the gates and the review. Add the checks that match what changed:

- For a change of the workflow or the store, check a restart at each step and the race with a cancellation.
- For a change of a client, check it against the code of the service at a named revision.
- For an infrastructure change, run a Compose smoke test on the host. The devcontainer has no Docker daemon.
- Clean static analysis is not proof of correct concurrent behavior.

**Live services.** Keep checks against the real services out of the automated suite. Each such run needs the user's authorization, under [AGENTS Safety](../AGENTS.md#safety). Record no keys and no personal media paths.

## Open tasks

- [T11](open/T11.md) — High. Job store and submission rules.
- [T12](open/T12.md) — High. Clients for the collector and the transcribers.
- [T13](open/T13.md) — High. Workflow loop.
- [T14](open/T14.md) — High. Coordinator API and process.
- [T15](open/T15.md) — Medium. Offline end-to-end tests.
- [T16](open/T16.md) — Medium. Switch over to the coordinator.

## Deferred findings

- `config.py` accepts an IPv6 scope with a space, and a host name of more than 253 characters. Deferred by [T10](closed/T10.md#review), because such an address fails visibly at the first request. Revisit trigger: [T12](open/T12.md) uses the addresses.
