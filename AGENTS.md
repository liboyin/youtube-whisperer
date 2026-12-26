This file owns the working principles of this project and the standards that every change must meet.

- All agents MUST read [WORKFLOW.md](WORKFLOW.md), and follow it, this file and the user's explicit instructions.
- Platform instructions with a higher priority prevail.
- The capitalized requirement words, such as MUST and MAY, have the meanings that BCP 14 (RFC 2119 and RFC 8174) defines.

# This Project

The sections below add what is specific to this project.

## Environment

Agents work in the repository's dev container (`.devcontainer/`), with harness permissions set to Full Access or bypass ([D29](DESIGN.md#d29)).

- If you are not running in a Docker container, stop and confirm with the user before you continue.
- The dev container has no Docker daemon, no GPU and no real host data. A host check is a check that needs any of them.

## Documents

[DESIGN.md](DESIGN.md) owns the product requirements, the architecture and the user's accepted decisions. These documents add to the list in WORKFLOW.md:

- **[project-reviews.md](project-reviews.md):** historical project reviews and finding provenance, and the dispositions that predate completion records.
- **[TRANSCRIPTION_REDESIGN.md](TRANSCRIPTION_REDESIGN.md):** the research that led to the coordinator. It is history.

In DESIGN.md, only [Coordinator redesign](DESIGN.md#coordinator-redesign) and [Engineering governance](DESIGN.md#engineering-governance) describe this repository. The other sections describe the old system at the tag `monolith-final`, until T16 (switch-over) removes them.

## Public interfaces

A task's compatibility surface checks each of these:

- The [HTTP API](DESIGN.md#coordinator-api) of the coordinator.
- The settings that [README](README.md#configuration) lists, and the names of the Compose project and its volume.
- The SQLite database.

The Python modules are internal. The coordinator also depends on the HTTP APIs of `youtube-collector` and `media-transcriber`, which their own repositories define.

## Tasks

- New tasks and ad-hoc completion records take the next `T` ID ([D57](DESIGN.md#d57)). The older B, N and NB IDs keep their names.
- After a task group's commits, including its review fixes, the main agent reviews the committed range for gaps ([D44](DESIGN.md#d44)). It reports each gap before it fixes one, unless the user asked for fixes.

## Gates

`scripts/run-gates.sh` is the default script, with no gate added or changed.

## Tests

- No test reaches another service, through any client. This includes a real collector and a real transcriber. The [network guard](tests/README.md#network) enforces it for Python sockets.
- Each test's SQLite database is test-owned, like every other path that a test reads or writes.
- These high-impact invariants need mutation evidence:
  - A transcription is never sent twice, and never to a transcriber that the job does not name.
  - A transcriber never has two unfinished jobs of the coordinator.
  - A cancelled job is never sent to a transcriber.
  - A failed or unknown job of a service is never reported as done.
  - Unfinished work survives a restart, and retention deletes only what has expired.

## Review

The user chooses Claude Code or Codex as the main harness. Every formal review uses Codex.

- Under Codex, the main agent starts the reviewer as a Codex subagent.
- Under Claude Code, `dispatch.py` runs the Codex CLI without its sandbox, in the dev container. The user accepted that in DESIGN [D30](DESIGN.md#d30) on 2026-10-02.

## Safety

- Real host data is the coordinator's production database, and everything behind the two services: the staging share, the media library, the browser profile and the model weights. No development run or test run reads or writes it.
- NEVER read or copy that browser profile. It holds live session cookies.
- Never read a `.env` file. It can still hold the Azure Speech key of the old system, so never echo, log, commit or transmit its values.
- Each run of the coordinator against the address of a real service needs the user's explicit authorization. This includes a manual end-to-end check.
- Such a run can use the user's YouTube account and risk a flag on it. Azure Speech bills each transcription.
- The same authorization is needed to run the old system from its tag.
- `docker compose down -v` needs the user's explicit authorization, in every Compose project. It destroys the coordinator's job records, the Redis volume of the old system, or the state of the dev container.
