This file owns the working principles of this project and the standards that every change must meet.

- All agents MUST read [WORKFLOW.md](WORKFLOW.md), and follow it, this file and the user's explicit instructions.
- Platform instructions with a higher priority prevail.
- The capitalized requirement words, such as MUST and MAY, have the meanings that BCP 14 (RFC 2119 and RFC 8174) defines.

# This Project

The sections below add what is specific to this project.

**Environment.** Agents work in the repository's dev container (`.devcontainer/`), with harness permissions set to Full Access or bypass ([D29](DESIGN.md#d29)).

- If you are not running in a Docker container, stop and confirm with the user before you continue.
- The dev container has no Docker daemon, no GPU and no real host data. A host check is a check that needs any of them.
- The opt-in REAL DATA dev container (`.devcontainer/real-data/`) mounts the media library, the model cache and the browser profile. Every rule here still applies inside it, and opening it authorizes no run.

**Documents.** [DESIGN.md](DESIGN.md) owns the product requirements, the architecture and the user's accepted decisions. These documents add to the list in WORKFLOW.md:

- **[project-reviews.md](project-reviews.md):** historical project reviews and finding provenance, and the dispositions that predate completion records.
- **[TRANSCRIPTION_REDESIGN.md](TRANSCRIPTION_REDESIGN.md):** the research handoff for a transcription redesign. It is a proposal, which DESIGN [D53](DESIGN.md#d53) summarizes.

**Public interfaces.** A task's compatibility surface checks each of these:

- The Python APIs that DESIGN [D18](DESIGN.md#d18) keeps compatible.
- The [HTTP contracts](DESIGN.md#http-contracts), the worker command line and the settings that [README](README.md) lists.
- The Redis streams and their payloads, and the names of the published media and subtitle files ([D47](DESIGN.md#d47)).

**Tasks.**

- New tasks and ad-hoc completion records take the next `T` ID ([D57](DESIGN.md#d57)). The older B, N and NB IDs keep their names.
- After a task group's commits, including its review fixes, the main agent reviews the committed range for gaps ([D44](DESIGN.md#d44)). It reports each gap before it fixes one, unless the user asked for fixes.

**Gates.** `scripts/run-gates.sh` runs `.agents/tools/sync.py --check`, `.agents/tools/check_docs.py`, `ruff check .`, `mypy youtube_whisperer` and `.agents/tools/check_coverage.py`. The coverage gate uses its default threshold of 90%.

**Tests.**

- No test reaches YouTube, Azure Speech, a real Redis server or a real Whisper model.
- [tests/README.md](tests/README.md#external-services) says how each test replaces these services.
- The high-impact invariants that need mutation evidence include the order of acknowledgement and dead-lettering, and the recovery of pending and stranded entries.
- They also include the atomic publication of media and subtitle files, and the overwrite policy that protects existing outputs.

**Review.** The user chooses Claude Code or Codex as the main harness. Every formal review uses Codex.

- Under Codex, the main agent starts the reviewer as a Codex subagent.
- Under Claude Code, `dispatch.py` runs the Codex CLI without its sandbox, in the dev container. The user accepted that in DESIGN [D30](DESIGN.md#d30) on 2026-10-02.

**Safety.**

- Real host data is the media library behind `ASSETS_DIR`, the browser profile behind `FIREFOX_PROFILE_DIR` and the model cache behind `WHISPER_MODELS_VOLUME`. No development run or test run reads or writes it.
- NEVER read or copy that browser profile. It holds live session cookies.
- Never read a `.env` file. It holds the Azure Speech key, so never echo, log, commit or transmit its values.
- Each run of the workers, or of any download or transcription code, against real YouTube or Azure Speech needs the user's explicit authorization. This includes a manual end-to-end check.
- Traffic to real YouTube can use the user's cookies, and it risks a flag on the user's account. Azure Speech bills each request.
- `docker compose down -v` needs the user's explicit authorization. It destroys the Redis volume that holds queued tasks and the state of pending entries.
