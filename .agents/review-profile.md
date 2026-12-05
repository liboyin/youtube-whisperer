# Review Profile

This file names the review focus areas and the scratch-copy safety rules of this project. The [review skill](skills/adversarial-review/SKILL.md) tells the reviewer to read it. It is local to this project, and a sync never touches it.

## Focus areas

- Redis stream and consumer-group semantics.
- The order of acknowledgement and dead-lettering.
- The recovery of pending and stranded tasks.
- Atomic publication of media and subtitle files, and the overwrite policy.
- The ownership of resources and of concurrent work.
- Paths in the media library and the model cache.
- Failure handling for yt-dlp, captions, Whisper and Azure Speech.

## Risk appetite

Classify findings against realistic use of this project:

- A finding is Blocking only if realistic use can corrupt data, break a public contract, weaken security or certify the wrong work.
- A finding that needs an unusual environment outside this project's documented assumptions is at most Non-blocking.
- A visible failure that stops clearly and succeeds on a retry after a fix is at most Non-blocking.

## Scratch-copy safety

- A scratch copy does not isolate settings, services or host data. The safety rules of [AGENTS.md](../AGENTS.md) apply to every scratch run.
- An invalid hostname, synthetic credentials or temporary settings do not prevent a network attempt.
- A mutant that weakens a guard removes that guard's protection. Its probes MUST target destinations that reach nothing, as the [external-service conventions](../tests/README.md#external-services) describe.
- A mutant MUST NOT reach a real Redis server, a real Whisper model, the media library or any path that the test does not own.
