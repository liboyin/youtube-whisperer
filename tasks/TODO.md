# TODO — Open work

This file holds the recommended order, the constraints that several tasks share, the index of open tasks and the index of deferred findings. [README.md](README.md) owns how tasks are recorded, bounded and closed.

- Read [WORKFLOW.md](../WORKFLOW.md), [AGENTS.md](../AGENTS.md), [DESIGN.md](../DESIGN.md) and the relevant operating instructions in the [project README](../README.md) before you accept an implementation task.
- A recorded task is not permission to combine unrelated changes or to redesign the service.
- For a group of related tasks, use the [grouped task execution skill](../.agents/skills/grouped-task-execution/SKILL.md).

## Recommended order

The tasks below implement the [coordinator redesign](../DESIGN.md#coordinator-redesign):

1. [T10](open/T10.md): the foundation. It waits for the second design review and the user's approval.
2. [T11](open/T11.md) and [T12](open/T12.md): the store and the service clients, which are independent of each other.
3. [T13](open/T13.md), then [T14](open/T14.md): the workflow loop, then the API.
4. [T15](open/T15.md): the offline end-to-end tests.
5. [T16](open/T16.md): the switch-over, which also waits for the deployments of the services.

These items are outside the sequence:

- NB31 (Compose repetition) becomes obsolete with T10, so it is not worth doing first.
- The [transcription redesign handoff](../TRANSCRIPTION_REDESIGN.md) is the history of the coordinator redesign.
- T12 needs the contract of T28 in `media-transcriber` (submission IDs).
- For the coordinator tasks, [D63](../DESIGN.md#d63) to [D75](../DESIGN.md#d75) replace the older product decisions. The next two rules bind any other task.
- The settled decisions bind every task. Examples are file naming ([D47](../DESIGN.md#d47)), playlist continuation ([D17](../DESIGN.md#d17)), caption errors ([D16](../DESIGN.md#d16)), and compatibility, resource ownership, settings lifetime and worker identity ([D18](../DESIGN.md#d18) to [D21](../DESIGN.md#d21)).
- Keep the existing Python entry points and all accepted product behavior. The translation interfaces that [D23](../DESIGN.md#d23) and [D24](../DESIGN.md#d24) removed are the only exception.

## Shared constraints

**Evidence.** An entry keeps the status of its original assessment. It does not claim current validation.

- **Validated** means that source inspection or a recorded command supported the finding at the cited revision.
- **Not independently validated** means that the finding came from a user request without separate evidence.
- Revalidate a finding before implementation. A historical line number locates code only at its assessment revision.
- [project-reviews.md](../project-reviews.md#evidence-provenance) holds the reviews of 2026-07 and 2026-09, with their revisions, environments, methods and limitations. Their gate results neither certify nor block today's tree.

**Checks that match the change.** WORKFLOW and AGENTS own the gates and the review. Add the checks that match what changed:

- For a worker change, check queue and dead-letter behavior.
- For a downloader change, check extraction behavior.
- For an infrastructure change, run a Compose smoke test on the host. The devcontainer has no Docker daemon.
- Clean static analysis is not proof of correct concurrent behavior.

**Live services.** Keep checks against YouTube and Azure Speech out of the automated suite. Each such run needs the user's authorization, under [AGENTS Safety](../AGENTS.md#safety). Record no keys and no personal media paths.

## Open tasks

- [T10](open/T10.md) — High, blocked on the second design review. Replace the current system with the coordinator's foundation.
- [T11](open/T11.md) — High. Job store and submission rules.
- [T12](open/T12.md) — High. Clients for the collector and the transcribers.
- [T13](open/T13.md) — High. Workflow loop.
- [T14](open/T14.md) — High. Coordinator API and process.
- [T15](open/T15.md) — Medium. Offline end-to-end tests.
- [T16](open/T16.md) — Medium. Switch over to the coordinator.
- [NB31](open/NB31.md) — Non-blocking, Low. Compose repeats the shared application-service configuration.

## Deferred findings

None.
