# Review Profile

This file names the review focus areas and the scratch-copy safety rules of this project. The [review skill](skills/adversarial-review/SKILL.md) tells the reviewer to read it. It is local to this project, and a sync never touches it.

## Focus areas

- SQLite transactions, and the uniqueness and retention rules of jobs.
- The point at which a job counts as sent, and the handling of unclear answers.
- Races between a cancellation, giving up a job and the workflow loop.
- Restart recovery at every step of a job.
- The independence of the services: one that is silent must not delay the others.
- The assumptions about the HTTP contracts of the collector and the transcriber.
- Unexpected cost, such as a second Azure transcription.

## Risk appetite

Classify findings against realistic use of this project:

- A finding is Blocking only if realistic use can corrupt data, break a public contract, weaken security or certify the wrong work.
- A finding that needs an unusual environment outside this project's documented assumptions is at most Non-blocking.
- A visible failure that stops clearly and succeeds on a retry after a fix is at most Non-blocking.

## Scratch-copy safety

- A scratch copy does not isolate settings, services or host data. The safety rules of [AGENTS.md](../AGENTS.md) apply to every scratch run.
- An invalid hostname, synthetic credentials or temporary settings do not prevent a network attempt.
- A mutant that weakens a guard removes that guard's protection. Its probes MUST target destinations that reach nothing, as the [network conventions](../tests/README.md#network) describe.
- A mutant MUST NOT reach a real collector, a real transcriber or any path that the test does not own.
