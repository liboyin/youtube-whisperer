# System Design and Decisions

This document owns the current system design, product contracts, accepted user decisions and their rationale. [README](README.md) covers setup and operation. [tasks/](tasks/TODO.md) owns outstanding work and unresolved choices. [AGENTS](AGENTS.md) and the repository skills own working procedures.

Decisions are grouped by topic and retain their D identifiers for backlog references. Implemented decisions remain constraints, not open tasks. Explicitly marked future decisions and historical premises do not describe current runtime behavior; superseded rules defer to their named successors. Do not recycle decision IDs or silently reinterpret accepted trade-offs. Record supersession and update affected backlog dependencies when a decision changes. Accepted limitations require no implementation unless their revisit condition is met or the user changes the decision; they do not waive AGENTS' safety requirements.

- [Product scope and trust](#product-scope-and-trust)
- [Architecture and resource ownership](#architecture-and-resource-ownership)
- [Task submission, queues and recovery](#task-submission-queues-and-recovery)
- [Media and subtitle behavior](#media-and-subtitle-behavior)
- [Deployment and configuration](#deployment-and-configuration)
- [Coordinator redesign](#coordinator-redesign), which describes this repository
- [Engineering governance](#engineering-governance)

## Product scope and trust

### Filesystem as the source of truth

The asset directory is intentionally a human-browsable media library rather than a cache. For YouTube sources, the video is archived locally even if a matching transcript already exists. Completed work is inferred from files on disk rather than from a separate metadata store.

### Security / trust model

The API is **unauthenticated by design** and assumes a trusted, LAN-only or single-user deployment. It exposes destructive and powerful operations — `DELETE /tasks`, `DELETE /assets`, and arbitrary filesystem-glob task sources — to any client that can reach it. Do **not** expose it directly to the public internet; put it behind a VPN, a reverse proxy with authentication, or a firewall.

### Transcription requests and upgrades

Both engines transcribe speech in the supplied source language. Tasks contain `source`, `transcriber`, and `language`; there is no operation selector or target language. Every supplied HTTP `mode` field, including `transcribe`, returns 422 before queue submission. Arrow-language forms such as `zh->en` and `en->en` also return 422.

For callers upgrading from translation support, omit `mode` and supply one source language. The Python `TranscriberMode` enum, `LanguageCode.target`, target conversion methods, and `MissingTargetLanguageCode` exception have been removed. Whisper waveform helpers now accept `(model, waveform, language)` and `(waveform, language)`; the file helper retains `(input_file_path, language, output_file_path=None, overwrite=...)` without a mode argument. Source-language conversion methods and other transcription APIs remain available.

When upgrading from a translation-capable version, stop old producers and inspect queue/dead-letter compatibility before switching. D25 records a historical empty-store report, not an assurance about a later deployment. No legacy-payload migration reader is provided; unexpected persisted payloads require manual repair under the existing queue policy. Existing media and SRT files remain untouched and eligible for the same completion/reuse checks, including SRTs created by past translations.

### Language-code whitelist

Language codes are validated by `LanguageCode` in `adaptors/lang_code_adaptor.py` against a small whitelist: BCP-47 `en-us` and `zh-cn` (used by Azure) plus their ISO 639-1 forms `en` and `zh` (used by Whisper). BCP-47 forms work with both engines; ISO forms work with Whisper, while Azure requires BCP-47 at execution. A source-language request outside this set is rejected; target-language arrows are not accepted. To support another language, add its BCP-47 code to `BCP_LANG_CODES` (its ISO form is derived automatically).

| ID | Accepted decision and rationale | Applies to |
|---|---|---|
| <a id="d5"></a>D5 | The API is unauthenticated and LAN-only by design. This document owns the trust model. | legacy finding 25 |
| <a id="d23"></a>D23 | Remove all project translation features instead of implementing translation-caption routing. This changes the product contract; NB32 implemented the removal. | B4; NB32; related README and backlog references |
| <a id="d24"></a>D24 | Remove the mode enum, target-language APIs, and mode parameters outright; the user accepts the resulting Python API break. Reject every supplied HTTP `mode` field with 422, including `transcribe`, so obsolete clients cannot silently request a different operation. This supersedes D18 only for the APIs and parameters removed by NB32; unrelated transcription APIs retain their compatibility contract. | NB32; Task and LanguageCode; Whisper helpers |
| <a id="d25"></a>D25 | **Historical rollout premise (2026-09-29), not current queue state:** the user reported no queued tasks or dead letters. No legacy-payload migration or compatibility reader was planned. This is user-provided state, not a live Redis inspection; deployment must keep old producers from creating incompatible payloads during the switch. | NB32 rollout; D12 remains in force |
| <a id="d26"></a>D26 | Preserve existing media/SRT files and existing SRT reuse behavior, including files that may contain past translations. Do not add automatic classification, cleanup, or mandatory manual review of those files. | NB32 rollout; filesystem completion contract |

## Architecture and resource ownership

Four components cooperate:

1. **REST API** (`api/app.py`) — Accepts tasks. URL tasks are queued directly for the YouTube worker. Filesystem glob patterns are resolved in the API process itself because that is a cheap local operation with no network I/O. `task_preparation.py` owns request preparation (URL classification, rejection of local `none` sources, filesystem resolution and successful/failed bookkeeping) and loads neither FastAPI nor Redis; the endpoint submits the prepared routing lists through `queueing` and serializes the HTTP response.
2. **YouTube worker** — Expands playlists and channels, then processes each expanded video independently: it downloads video/audio, attempts a transcript download, and enqueues a follow-up filesystem transcription task (for the requested transcriber) as soon as that video turns out to still be missing an SRT. A `none` transcriber requests download only, so no follow-up transcription task is ever enqueued.
3. **Transcription workers** — The Whisper and Azure workers consume their Redis streams via a shared consumer group and write SRT files.
4. **Redis** — Stores the streams, tracks each consumer's Pending Entries List (PEL), and holds the dead-letter list.

`domain.py` owns `TranscriberType` and `is_url`; models and queueing import domain values directly and construct no Settings, Redis pool, or Redis client when imported. Existing `utils.TranscriberType` and `utils.is_url` imports forward the same objects. Ordinary imports of `utils`, the API and workers also construct no settings or Redis resources; `task_preparation` imports only domain values and models. Explicit access to legacy `utils.REDIS_POOL`/`REDIS_CLIENT` creates a lazy compatibility runtime closed at process exit; legacy path exports resolve settings on each access. Existing public imports and positional transcription/download calls remain available.

The worker entrypoint loads no transcription or download engine when imported, when showing CLI help, or when rejecting an invalid role. Once a role is valid, it imports only that role's worker inside the runtime's cleanup scope: Whisper loads faster-whisper/CTranslate2, Azure loads Azure Speech, and YouTube loads yt-dlp/caption support. Direct worker-module classes and the older `workers.__main__` class imports remain available; the latter resolve lazily.

### Workers as separate processes

Workers run as independent Docker services rather than background tasks inside the API. The compose files define `youtube_worker`, `whisper_worker`, and `azure_worker`. The CLI resolves each worker's consumer name from `--slot` when supplied, otherwise `<role>-<WORKER_SLOT_ID>` when configured, and otherwise the hostname (see [Redis Streams and a shared consumer group](#redis-streams-and-a-shared-consumer-group)). The shared `BaseWorker` in `workers/common.py` owns stream and consumer identity, compatible accessors, runtime resources, and the recovery/acknowledgement loop. Role subclasses (`youtube_worker.py`, `whisper_worker.py`, `azure_worker.py`) supply identity during construction and retain their per-task work. The poller shares payload validation and missing-group recovery while keeping own-pending, orphan-claim, and new-work reads explicit.

### Settings and runtime ownership

API lifespan and worker execution each own one `Runtime` settings snapshot, configured asset/model paths, Redis client and pool. The CLI shares its snapshot with slot resolution and worker execution. Later environment changes do not alter claims, downloads, Azure credentials or model configuration for that runtime. `create_app(settings, client)` and worker keyword arguments accept supplied snapshots and concrete borrowed clients. Created clients and owned pools close on completion, startup failure and interruption; supplied clients/pools are borrowed unless pool ownership is explicitly transferred with `owns_pool=True`. Redis blocking reads retain no socket timeout, a five-second connection timeout and 60-second health checks.

Standalone download/model-parameter/CUDA/Azure helpers resolve missing defaults at invocation. Explicit paths and settings take precedence. A directly constructed worker resolves settings at construction and closes its own runtime when its queue loop exits; a supplied `runtime` remains caller-owned.

| ID | Accepted decision and rationale | Applies to |
|---|---|---|
| <a id="d18"></a>D18 | Preserve existing public Python APIs while simplifying internals. Low internal call counts do not justify removing `TranscriptDownloader`, convenience wrappers, or language helpers used by external scripts. Use compatible forwarding where internal ownership moves. | Simplification work; NB25–NB27 |
| <a id="d19"></a>D19 | Create settings and long-lived resources explicitly at API/worker startup, and load only the selected worker engine. Domain imports should not initialize unrelated Redis resources. CLI and HTTP behavior remain stable. | NB25, NB26 |
| <a id="d20"></a>D20 | Each API/worker process uses one settings snapshot; standalone Python helpers resolve defaults when called. This replaces the mixed import-time/per-task lookup policy, while preserving environment-only direct-run configuration (D14), explicit overrides, and the resident Whisper model. | NB25 |
| <a id="d21"></a>D21 | Pass stream and consumer identity into the shared base worker as constructor data, eliminating repeated getter-only overrides. Retain the existing worker subclasses and authoritative recovery/acknowledgement loop; preserve compatible public accessors where needed under D18. | NB27 |
| <a id="d27"></a>D27 | Accept without change the NB25 review's non-blocking race on concurrent first access to legacy `utils.REDIS_CLIENT`/`REDIS_POOL`. At acceptance, the user reported a clean deployment with no Redis entries and declined further work on this compatibility path. Empty Redis does not remove the Python first-access race; revisit if concurrent legacy callers require one shared client/pool pair. | NB25 compatibility exports; review at e8b34dd |
| <a id="d42"></a>D42 | The user decided (2026-10-11) that the `DELETE /assets` helpers `map_path_to_suffixes` and `redundant_media_paths` are endpoint internals that D18 does not require preserving. N1 replaced them in place: `group_files_by_stem` groups actual files and `redundant_media_paths` selects actual paths, instead of keeping their lowercased-suffix signatures. The user also chose a new `youtube_whisperer/task_preparation.py` module for `POST /tasks` preparation, which NB29 implemented; `api.app.resolve_filesystem_tasks` forwards the same object. Endpoint coroutines keep their names and parameters. | N1, NB29 (implemented) |

### Project Structure

```
youtube_whisperer/
├── config.py                   # Pydantic Settings resolved from environment
├── domain.py                   # Resource-free transcriber enum and URL classifier
├── models.py                   # Pydantic domain + request/response models (Task, DeadLetter, ...)
├── utils.py                    # Redis pool factory and lazy compatible exports
├── runtime.py                  # Settings snapshot, configured paths, Redis ownership
├── queueing.py                 # Redis Streams: enqueue, snapshot, dead-letter
├── task_preparation.py         # POST /tasks preparation: classify, resolve globs, report failures
├── overwrite.py                # Supported overwrite policies and the existing-output preflight (D48)
├── adaptors/
│   ├── lang_code_adaptor.py    # BCP-47 / ISO 639-1 LanguageCode type
│   └── srt_deduplicator.py     # Neutral SRT formatting, serialization and deduplication
├── downloaders/
│   ├── __init__.py             # download_video_and_transcript_with_default_title
│   ├── playlist_downloader.py  # Expand playlists/channels into video URLs
│   ├── transcript_downloader.py# Fetch an existing YouTube transcript as SRT
│   ├── video_downloader.py     # Download video/audio via yt-dlp
│   └── utils.py                # Shared yt-dlp defaults, title/ID lookup, default filenames, Firefox cookie detection
├── transcriber/
│   ├── whisper_transcriber.py  # faster-whisper transcription (process-wide cached model)
│   ├── azure_transcriber.py    # Azure Speech transcription
│   ├── model_parameters.py     # Whisper model and CPU/GPU device defaults
│   ├── rejection_policy.py     # Reject known-bad Whisper output
│   └── waveform_loader.py      # ffmpeg waveform / WAV loading
├── api/
│   └── app.py                  # REST API endpoints (uses youtube_whisperer.models)
└── workers/
    ├── __main__.py             # Worker entry point: role dispatch
    ├── common.py               # BaseWorker and the stream-consume loop
    ├── youtube_worker.py       # Expand, download, enqueue follow-up tasks
    ├── whisper_worker.py       # Consume stream:whisper (with GPU health check)
    └── azure_worker.py         # Consume stream:azure

tests/                          # pytest suite mirroring the package layout
tasks/                          # Task rules, open tasks and completion records (D60)
.devcontainer/                   # Dev container: development-only storage by default, real-data/ opt-in (D54)
assets/                         # Media library and SRT output (source of truth)
Dockerfile                      # CUDA-based image build
docker-compose.yaml             # GPU services (extends the CPU compose file)
docker-compose.cpu.yaml         # CPU services: redis, app, and the three workers
uv.lock                         # Locked dependency resolution (D50)
scripts/                        # Gate command, synced dependency update and the SRT utilities (D62)
.agents/                        # Synced shared workflow tools and skills, plus the local review profile (D62)
agent-workflow.json             # Shared workflow configuration and the sync manifest (D62)
```

> Note: the web layer lives in `youtube_whisperer/api/` (renamed from `fastapi/`) so the package no longer shadows the third-party `fastapi` distribution, and the Pydantic models live in a neutral `youtube_whisperer/models.py` rather than inside the web layer, so the queue and worker layers do not import from the API layer.

## Task submission, queues and recovery

### Data Flow

1. A user submits one or more tasks via `POST /tasks`. Each task specifies a `source` (required — a YouTube URL or a filesystem glob), a transcriber (`whisper`, `azure`, or `none` to download a URL without transcribing it), a single source language (`en-us` by default).
2. The API routes URL tasks to `stream:youtube`. Filesystem glob patterns are expanded immediately; only files (including file symlinks, with no extension restriction) are pushed to `stream:whisper` or `stream:azure`, in glob order. Admitted paths are made absolute relative to the API working directory without resolving symlink aliases, so workers can run from a different working directory. Patterns matching no files are reported as failed.
3. The YouTube worker expands playlist/channel URLs into individual video URLs, then handles each video on its own: it downloads the media and tries to fetch an existing transcript.
4. If a transcript is already present (or the transcriber is `none`), that video is complete and no follow-up transcription task is queued.
5. Otherwise, if a transcript is missing, the YouTube worker immediately enqueues a concrete filesystem task for that video into the requested transcriber's stream, before moving to the next video.
6. If a video fails to download, fails a caption step for any reason other than a caption-service error, or its follow-up cannot be enqueued, that one video is dead-lettered under its own video URL and the remaining videos are still processed. A caption-service error after a successful download is logged and treated as missing captions under [D16](#d16). See [Playlist videos succeed or fail independently](#playlist-videos-succeed-or-fail-independently).
7. A Whisper or Azure worker consumes the task via the consumer group, processes the media, and only then runs `XACK` + `XDEL` — so a failure dead-letters the task and a crash leaves it recoverable rather than silently dropped.

### Queue Layout

- **`stream:youtube`** — URL tasks awaiting playlist/channel expansion, download, and transcript lookup.
- **`stream:whisper`** — Concrete filesystem media files awaiting Whisper transcription.
- **`stream:azure`** — Concrete filesystem media files awaiting Azure Speech transcription.
- **`tasks:dead-letter`** — A list of failed tasks, each with its origin stream and error message.

`GET /tasks` reads each stream with `XRANGE` and its consumer group's pending entries with `XPENDING`, then reports transcription messages as *pending* when unclaimed and *active* when claimed (in-flight); the `youtube` field combines both states. `GET /dead-letters` returns the dead-letter list.

### HTTP contracts

The [API](https://github.com/liboyin/youtube-whisperer/blob/189cccc0538cbb45ad22011850bf5c33740e1c98/youtube_whisperer/api/app.py) uses the [task and response models](https://github.com/liboyin/youtube-whisperer/blob/189cccc0538cbb45ad22011850bf5c33740e1c98/youtube_whisperer/models.py). Interactive schemas are available at `/docs` on the running service.

| Endpoint | Current behavior |
|---|---|
| `POST /tasks` | Accepts a list of tasks; returns 201 with `successful` and `failed` lists, even when all valid patterns are non-actionable. A source is required, trimmed and nonblank; defaults are transcriber `whisper` and language `en-us`. URL tasks are submitted before resolved filesystem tasks, while response lists retain input/expansion order. Patterns matching no files and local sources with `none` are reported as failed. Submission is best-effort under D11. |
| `GET /tasks` | Returns `youtube`, `whisper_pending`, `whisper_active`, `azure_pending` and `azure_active`; the YouTube field combines unclaimed and in-flight tasks. This is a queue snapshot, not a completion history. |
| `DELETE /tasks` | Returns the snapshot read before deleting all routing streams; concurrent arrivals can be lost under D6. A concurrent submission that recreates a deleted stream is still delivered ([D43](#d43)). It does not cancel work already executing in a worker. |
| `GET /dead-letters` | Returns failed tasks in insertion order, each with `task`, origin `queue` and `error`. |
| `DELETE /dead-letters` | Returns the list read before deletion; concurrent appends can be lost under D9. |
| `GET /assets` | Returns sorted paths of all entries recursively under the configured asset directory, including directories. |
| `DELETE /assets` | Removes the actual MKV/WAV/MP3 files sharing a path without suffix with an MP4 + SRT pair, matching suffixes case-insensitively (every case variant, such as `video.wav` and `video.WAV`, is removed); stems themselves are compared exactly. Returns the sorted removed paths as spelled on disk; MP4/SRT files are retained. A selected file already gone at deletion is skipped and not reported; other deletion errors return 500. |

Model validation errors return 422, including a `language` value that is not a string (number, `null`, list, object or boolean). Unexpected endpoint exceptions return a generic 500 response while the server logs the exception. Filesystem task sources are not restricted to the asset directory; this is part of the trusted deployment contract.

### Redis Streams and a shared consumer group

The Whisper, Azure, and YouTube workers each read their stream through one shared consumer group (`workers`) using `XREADGROUP`. The worker loop provides recovery and consumer identity as follows:

- **Crash recovery:** before asking for new work, a worker re-reads its own PEL (`XREADGROUP ... 0-0`), so a task that was in flight when the worker crashed is reprocessed by the restarted worker under the same consumer name.
- **Orphan recovery:** a worker then runs `XAUTOCLAIM` to claim any message that has been idle longer than `WORKER_CLAIM_MIN_IDLE_SECONDS` (default 6 hours). Each generator follows the returned scan cursor across polling cycles, including empty pages, wraps when Redis returns `0-0`, and restarts its scan after recreating a missing group. It scans one claim page per cycle; an empty claim still permits a read for new work. This rescues tasks stranded in the PEL of a consumer name that will never come back (e.g. a container that was removed), which would otherwise show as "active" forever. The threshold is intended to exceed expected transcription duration; it is an idle-time heuristic, not a guarantee that a live task cannot be reclaimed.
- **Group creation:** submitters and workers create a missing `workers` group from the start of the stream (ID `0`), and a worker recreates it the same way after `NOGROUP`. Workers acknowledge and delete every processed entry, so anything left in a stream is unprocessed and is delivered once the group exists again, including a task whose submission recreated a stream deleted by `DELETE /tasks` ([D43](#d43)). An existing group is never reset.
- **Unique identities when scaled:** each worker's consumer name defaults to its container hostname, so `docker compose up --scale azure_worker=3` yields three distinct consumers. If setting `WORKER_SLOT_ID` or `--slot`, assign a unique name to each concurrent consumer of the same stream; a shared value defeats this isolation.

### YouTube work runs outside the API

The API only performs local filesystem glob expansion. All network-facing YouTube work (expansion, download, transcript lookup) happens in the dedicated YouTube worker, so a slow or failing download never blocks an API request.

Caption listing and fetching share one `requests` session per video, closed when the lookup ends. Each caption HTTP request defaults to a 10-second connect and 30-second read timeout ([D38](#d38)), so a stalled caption response cannot hold the single YouTube worker indefinitely. The read timeout bounds silence between bytes, not total transfer time: a response that keeps trickling data remains unbounded. Video download and playlist expansion run through yt-dlp and are not covered by this timeout.

### API requests do not block the event loop

The API runs as one uvicorn process with a single event loop. Each endpoint remains an `async def` coroutine function ([D18](#d18)) and runs its blocking Redis, glob, directory-traversal and deletion work through one `starlette.concurrency.run_in_threadpool` call per request; FastAPI already runs the synchronous `get_redis_client`/`get_assets_dir` dependencies in the same threadpool. A stalled Redis call or a large traversal therefore holds one worker thread instead of the event loop, and independent requests keep completing. Exceptions from offloaded work still reach the sanitized 500 handler.

Limitation: the threadpool uses anyio's default capacity limiter (40 tokens, shared with FastAPI's synchronous dependencies), which bounds how many requests can be blocked at once; further requests wait for a token. Per-request timeouts and threadpool sizing are not configured, and the Redis client keeps no socket read timeout (see [Settings and runtime ownership](#settings-and-runtime-ownership)). Because requests can now overlap, concurrent `DELETE /assets` requests may select the same file; the one that finds it already gone skips it, as described under [HTTP contracts](#http-contracts). A `POST /tasks` that overlaps `DELETE /tasks` can recreate a stream without its consumer group; the group is then recreated from the stream start, so that task is still delivered ([D43](#d43)).

### Playlist videos succeed or fail independently

A playlist or channel task fans out into many videos, and one unavailable video should not cost the others their work. The YouTube worker therefore enqueues each video's follow-up transcription task as soon as that video is downloaded, instead of buffering them until the whole playlist finishes. A video that fails is dead-lettered under its own concrete video URL, carrying `stream:youtube` as its origin queue, and expansion continues with the next video. The parent playlist task is acknowledged once every expanded video has been attempted, so `GET /dead-letters` lists exactly the videos that need attention and each can be resubmitted on its own.

Two failures still belong to the parent task: a failure while expanding the playlist itself, and a failure to write the dead letter. Both propagate to the shared worker loop, which dead-letters (or, for an interrupt, leaves pending) the original task — follow-ups already enqueued for completed videos stay durable either way.

Existing-file checks limit repeated work. A recovered or resubmitted playlist re-downloads nothing that already exists under `OverwritePolicy.NEVER`, and a video whose SRT has since been written reports its transcript as present, so no follow-up is queued for that completed file. Recovery before the SRT exists can enqueue duplicate transcription work; this is not an exactly-once guarantee.

| ID | Accepted decision and rationale | Applies to |
|---|---|---|
| <a id="d6"></a>D6 | `clear_task_queues` snapshots and then deletes non-atomically. Accepted without change and documented as a known limitation. | legacy finding 11 |
| <a id="d9"></a>D9 | Accept the read-then-delete race for dead letters as well as task queues. A concurrent append may be removed without appearing in the returned snapshot. | `DELETE /dead-letters`; extends D6's accepted limitation |
| <a id="d11"></a>D11 | Accept best-effort batch submission: a later enqueue failure may return 500 after earlier tasks were queued, and a client retry can duplicate them. | `POST /tasks` |
| <a id="d12"></a>D12 | Manual Redis repair is acceptable for malformed/older persisted payloads; automated quarantine or schema recovery is not requested. | Worker deserialization and queue administration |
| <a id="d13"></a>D13 | Support API and worker processes launched from different working directories by resolving filesystem task paths absolutely. | NB22 |
| <a id="d16"></a>D16 | After successful video download, caption-service errors allow download-only completion or the requested transcription fallback. NB24 implemented it. | NB24; supersedes fatal caption-service errors for this case |
| <a id="d17"></a>D17 | A playlist/channel video that fails does not stop the remaining videos. Each failed video is dead-lettered under its own concrete video URL so it can be retried alone, and the parent task is acknowledged once every expanded video has been attempted. The user chose continue-and-report over stopping at the first failure because one private or unavailable video should not cost a large playlist its work. | B3 (implemented); NB24 keeps it for non-caption-service failures |
| <a id="d38"></a>D38 | Bound each caption HTTP request with a fixed 10-second connect and 30-second read timeout. The value is a module constant, not a setting. The user chose a per-request timeout over a configurable value or a wall-clock watchdog, accepting that slow-drip responses remain unbounded. | NB19 (implemented) |
| <a id="d39"></a>D39 | Report a caption-service error absorbed under D16 as a WARNING log with URL and traceback, without a dead letter. The user chose this so `GET /dead-letters` keeps meaning "needs attention" and resubmission does not repeat completed work. | NB24 (implemented) |
| <a id="d43"></a>D43 | Create a missing consumer group from stream ID `0` instead of the default `$`. Concurrent `POST /tasks`/`DELETE /tasks` requests (possible since NB15) or a YouTube follow-up racing `DELETE /tasks` could recreate a stream without its group, and a group created at `$` silently skipped that task while `GET /tasks` listed it as pending forever. Every processed entry is acknowledged and deleted, so starting at `0` delivers only unprocessed work; a manually destroyed group with in-flight entries may redeliver them, consistent with the existing duplicate tolerance. A main-agent gap review (2026-10-11) offered this fix or documenting the outcome under D6; the user asked for the gap to be fixed. D6 still allows a task to be lost if its stream is deleted after the append. | NB35; `ensure_consumer_group` |

Under D16 and [D39](#d39), the caption step that follows a successful video download treats `youtube_transcript_api.YouTubeTranscriptApiException` and `requests.RequestException` (including D38 timeouts) as missing captions. It logs a WARNING with the URL and traceback, and returns no transcript. The worker then completes a `none` task or enqueues the requested Whisper/Azure follow-up, without writing a dead letter. Disabled or unavailable-language captions keep their existing missing-caption handling. Every other error still dead-letters that one video under D17. This covers a failed media download (no captions are attempted), an unsupported URL rejected by video-ID parsing, local SRT publication errors, and programming errors. It also covers malformed caption payloads that the library does not wrap, such as XML `ParseError` or `KeyError`. A non-JSON innertube response is the exception: the library's `.json()` call raises `requests.exceptions.JSONDecodeError`, which is a `RequestException`, so it is absorbed as missing captions.

## Media and subtitle behavior

### Azure completion is synchronous per worker

`transcribe_audio_file()` blocks until Azure finishes, fails, or times out (`max(60s, 1.5 × audio duration)` — the floor keeps short clips from timing out during session startup). Audio duration is inspected before the recognizer is created, and every start attempt is followed by a stop on success, timeout, Azure cancellation, startup failure or interruption; no SRT is written when recognition fails. The worker acknowledges the message only after that call returns, so an Azure failure is dead-lettered rather than lost. Azure carries the caller’s overwrite policy through preflight and final SRT saving: `ALWAYS` replaces output, and the default `NEVER` preserves output even if it appears during recognition ([D48](#d48)).

For non-WAV input, the Azure worker calls `save_as_wav_file` under `NEVER`, which keeps and reuses an existing sidecar WAV and otherwise converts mono PCM16 audio at 16 kHz; the source must exist in both cases ([D49](#d49)). Conversion runs inside a `StagedFile` whose stage file takes the caller's destination name (default suffix `.wav`) through its name option, and writes that exclusively created file, so ffmpeg infers the container from that suffix even when a symlinked destination's target has another one ([D49](#d49)). Only a successfully completed, reaped ffmpeg child permits publication; errors and interruptions kill any running child, drain/reap it and close owned pipes before stage cleanup. A failed conversion preserves previous good output and never calls Azure; retry regenerates the sidecar when none was published. Existing legacy WAVs remain reusable without retroactive validation or repair.

### The Whisper model is kept resident

`get_default_whisper_model()` builds its default `WhisperModel` lazily on the first uncached invocation and keeps it resident. Runtime helpers pass an immutable identity containing model name, cache directory, device, compute type and CPU threads to the same cache, so matching configurations reuse a model and differing snapshots cannot reuse the wrong one. `cache_clear()` releases every cached identity. No-argument default calls retain their initial model until cache cleanup; supplied settings control runtime model configuration independently. Each Whisper task still performs its live GPU health check when CUDA is enabled.

Whisper decoding passes the input path to ffmpeg and captures the complete mono PCM16 output in Python before converting it to a one-dimensional normalized float32 waveform. If decoding produces no samples, file transcription raises an error before loading the model or writing an SRT. The worker records that failure in the dead-letter list before acknowledging and deleting the task; if recording fails, the task remains pending. An existing SRT still satisfies the worker's `NEVER` policy without decoding the media.

### Future transcription platform evaluation

| ID | Accepted decision and rationale | Applies to |
|---|---|---|
| <a id="d53"></a>D53 | **Superseded in part by [D63](#d63)**, which settles the split, the queues and the services. **Future evaluation direction, not implemented architecture (2026-11-06):** the user wants native Apple silicon GPU/ANE transcription while retaining NVIDIA CUDA and cloud options, accepts different backends when performance justifies them, and prioritizes single-file transcription. Evaluate full Whisper large-v3 on both platforms before choosing; within-file batching remains worth testing. The user selected `media-transcriber` and `youtube-collector` as the spin-off project names: the former stays independent of inference engine/hardware, and the latter encompasses media, captions, metadata and comments. Name availability is unverified. Component/repository extraction, queue topology and production backend choices remain proposals. The user requested a written handoff for separate follow-up sessions. | [Discussion and experiment handoff](TRANSCRIPTION_REDESIGN.md); future bounded assignments in TODO |

### Dual transcription engines

The project started as a privacy-focused transcriber using Whisper. Azure Speech was added later for two reasons: (1) transcribing public content where on-device privacy guarantees are unnecessary, and (2) working around occasional Whisper failures on non-English audio. The recorded selection rationale was cost in the Sydney, Australia region; this is historical context, not a current pricing comparison.

### Known-bad Whisper output rejection

Some Whisper runs occasionally emit a known nonsense phrase instead of a real transcription. Those phrases are listed in `REJECTED_SUBSTRINGS` in `transcriber/rejection_policy.py` (currently two recurring Chinese hallucination phrases). If any Whisper segment contains one, the whole run is rejected, no SRT is written, and the failure is raised so the worker dead-letters the task. Extend the list by editing that tuple.

### Filenames carry the title and video ID

Downloaded media and transcripts are named `Title [videoID].ext`, such as `Mr. Smith Goes to Washington [n9xhJrPXop4].mp4` ([D47](#d47)). The title keeps the library browsable, and the ID, which yt-dlp returns from the same metadata request as the title, keeps videos with equal or equally truncated titles apart. One rule in `downloaders/utils.py` names standalone video and caption downloads; the combined download derives its SRT path from the video path, so a video and its captions share a stem. OS-reserved characters in the title and ID are replaced, and pathlib-extensions' `build_filename` truncates only the title, at a UTF-8 character boundary, so the whole name fits in 220 bytes and the ID tag and suffix always survive ([D46](#d46)). A title with no character left to keep, such as an empty one, raises `ValueError`.

Files downloaded before IDs were added are named after the title alone. When the ID-tagged name does not exist but such a title-only file does, it is reused under its old name, so earlier downloads are not repeated. That match is by title alone and can still pair a different video with the same title with an existing file; the user accepted this for files that already exist. A title-only name ending in an 11-character ID-shaped tag that is not this video's own ID, such as `Title [aaaaaaaaaaa].mp4` for a video titled `Title [aaaaaaaaaaa]`, is never reused, because it can be another video's ID-tagged file; an old file of a video whose real title ends that way is downloaded again under the new name. No files are renamed.

Video downloads run inside a `StagedFile`, whose freshly created hidden `.staging-<random>` directory sits beside the resolved destination. yt-dlp writes a fixed `video.mp4` there, the name the caller gives the stage file through `StagedFile`'s name option ([D49](#d49)). Titles never enter yt-dlp's output template, and percent signs in directory components are escaped, so publication honors the literal requested filename. A parent path that yt-dlp would change through environment-variable or home expansion is rejected before creating the stage or constructing the downloader; variables in the title do not impose that limitation. Only a regular staged file after successful download and downloader context exit permits atomic publication. Failed downloads and interruption unwinding preserve previous output and remove the owned stage directory, including partial downloads and auxiliary files.

An abrupt process exit may leave a hidden `.staging-<random>` directory; automatic scavenging and power-loss durability are outside this behavior. Ordinary API glob patterns cannot enqueue files inside hidden stages, and media cleanup does not select those directories, though asset listing may show them. Each invocation gets an empty stage, so yt-dlp cannot reuse an old final file or resume a stale partial download.

### SRT as the output format

SRT was chosen to match an existing library of subtitle files. Engine-neutral timestamp/text conversion, SRT serialization and deduplication live in `adaptors/srt_deduplicator.py`. The public Whisper and Azure converters retain native segment handling; Azure converts its offset/duration ticks to seconds without importing Whisper for formatting. Shared formatting rounds total milliseconds before decomposition, always includes hours, uses comma milliseconds, and strips outer text whitespace before splitting on newlines. Supporting another output format (e.g. WebVTT, JSON) would mean adding a sibling serializer next to `save_segments_as_srt`.

SRT saving, caption download, and in-place deduplication publish through `publish_srt_text`: complete text is written to an exclusively created file inside a `StagedFile` and closed before atomic publication. A failed write, close, or publication preserves the prior valid SRT; a process interrupted before publication cannot expose a partial final file. Whisper's lazy segments are fully consumed and checked before staging, and in-place deduplication reads its input before publication. The existing-output policy is checked before expensive model/network work and reused for publication.

Video, SRT, and WAV publication share the same completion contract. pathlib-extensions' `StagedFile` owns the shared steps (target resolution, mode retention, stage creation, create-if-absent or replacement, and cleanup), each caller writes its output inside it, and `youtube_whisperer.overwrite.resolve_output_path` owns the existing-output preflight through the library's `OverwritePolicy.resolve` ([D48](#d48)). This project imports nothing else from the library's publication internals. Public functions accept only the `OverwritePolicy.ALWAYS` and `NEVER` members; any other value, including `RENAME`, a stale `OverwriteMode` member or a plain string, raises `ValueError` before any work, at each public entry point, because the library publishes such values as numbered copies that would break MP4/SRT pairing ([D48](#d48), [D49](#d49)). The SRT helpers in `adaptors/srt_deduplicator.py` default to `ALWAYS` ([D49](#d49)), `download_video` has no default, and every other public function with an overwrite parameter defaults to `NEVER`, the workers' policy. `NEVER` preserves existing output, including a competing file created during staging, using same-filesystem hard-link create-if-absent on Linux. A publication collision is skipped only when the destination is a file, including a symlink to a file; a late directory or dangling symlink propagates `FileExistsError` and removes the stage directory. Unsupported hard-link errors also propagate and remove the stage directory, without a fallback that could overwrite competing output. Approved replacement follows symlink targets and preserves existing mode bits; new SRT and WAV files use ordinary 0666 permissions filtered by the inherited umask, while new videos retain the downloader's file permissions. Replacement creates a new inode, so hardlinked aliases retain old contents and ownership, ACLs, and extended attributes may change.

This protects completion markers from process interruption, without guaranteeing durability across power loss. An abrupt exit may leave a hidden `.staging-<random>` directory beside the output; automatic scavenging is outside this behavior. Every publication gets its own newly created stage directory, and cleanup removes only that directory, so other writers' files are never touched. Existing legacy SRTs are still treated as complete under `NEVER`, without retroactive validation or repair.

| ID | Accepted decision and rationale | Applies to |
|---|---|---|
| <a id="d8"></a>D8 | Preserve deduplication that bridges silent gaps between consecutive identical text; that behavior is intentional. | `yield_deduplicated_srt_blocks` |
| <a id="d15"></a>D15 | Empty decoded audio must be reported as a failed task rather than acknowledged without output. | NB23; supersedes the documented successful skip |
| <a id="d22"></a>D22 | Publish completed artifacts by atomic inode replacement, preserving ordinary permission bits and following symlink targets. Hardlinked aliases retain the old contents; ownership, ACLs, and extended attributes may change. The user accepted these metadata limits because an interrupted write must not expose a false completion marker or truncate prior valid output. Scope is process interruption, without power-loss durability or stale-stage scavenging. | Video, SRT, and WAV publication (implemented) |
| <a id="d47"></a>D47 | The user decided (2026-10-14) to name default downloads `Title [videoID].ext`, so equal titles, sanitization collisions and truncation collisions can no longer make two videos share a file, while the library stays browsable by title. ID-only names were rejected for losing browsability, and adding the ID only on collision for needing ownership metadata the project does not keep. Existing title-only files are not renamed: when the ID-tagged name is absent and a title-only file exists, it is reused, which avoids repeated downloads but keeps title-only aliasing for those existing files. A one-off rename script was rejected because files that already collided cannot be told apart. After review showed that a title ending in another video's tag, such as `Title [aaaaaaaaaaa]`, would match that video's new ID-tagged file as its title-only name, the user decided (2026-10-14) that a title-only name ending in an 11-character ID-shaped tag other than the video's own ID is never reused; the rare old file whose real title ends that way is downloaded again. | B5; `resolve_default_media_path` |

Consecutive identical subtitle blocks intentionally merge across silent gaps (D8). New default names include the video ID ([D47](#d47)); only reuse of a title-only file from before that change can still pair a video with another video's file.

## Deployment and configuration

### Operating envelope

Run exactly one YouTube worker, one Whisper worker per GPU, and as many Azure workers as the service concurrency limit allows. Parallel playlist expanders are not supported. All workers and the API must see compatible filesystem paths. The media library is persistent application data, and the Whisper model remains resident per process. [README](README.md#configuration) lists environment variables and launch commands.

### Build helpers come from a shared repository

The `apt` and Python dependency steps of the image build live in [`docker-build-common`](https://github.com/liboyin/docker-build-common), not in this repo. They used to be local `docker_apt_install.sh` / `docker_pip_install.sh` scripts, copy-pasted across several projects and hand-synced, which drifted — fixes reached some repos and not others. This project uses `apt_install.sh`, `uv_install.sh` and, for the dev image's GitHub CLI, `gh_install.sh`. The library keeps `pip_install.sh` for projects that have not migrated to uv ([D50](#d50)).

Compose supplies the helpers as a named build context (`build_common`) pinned to a version tag, and the Dockerfile bind-mounts that context for the length of each `RUN`. Bind-mounting rather than `COPY` keeps them build-time only: nothing is added to a layer and nothing ships in the image. `BUILD_COMMON_CONTEXT` overrides the pinned URL with a local clone, which avoids fetching that helper context and allows testing a helper change before it is tagged; other image-build steps still need their dependencies.

| ID | Accepted decision and rationale | Applies to |
|---|---|---|
| <a id="d10"></a>D10 | **Superseded by [D54](#d54)**, which keeps the workers starting but against development storage. Opening the devcontainer is intended to start the application workers against the configured queue and volumes. | Development startup; automated-test ownership rules still apply |
| <a id="d14"></a>D14 | Document current configuration behavior: Compose injects `.env`, direct invocations need exported variables, and fresh Compose setup must create the required file. Do not add automatic dotenv loading. | N7/N8 (closed) |
| <a id="d45"></a>D45 | The user decided (2026-10-12) to raise `requires-python` to `>=3.12` instead of determining the lowest compatible version or adding a CI version matrix. The source imports `typing.Self`, so 3.10 was never supported, and 3.12 is the only version any repository environment runs: the devcontainer and the Ubuntu 24.04 image's system `python3`. Ruff infers its target version from this floor, so `runtime.py` imports `Self` from `typing` instead of the undeclared `typing_extensions`. Supporting an older version would need its own verification. | NB3 (closed); [README local install](README.md#local-install) |
| <a id="d46"></a>D46 | **Superseded in part by [D48](#d48)**, which moved publication to the library's `StagedFile` and removed the `youtube_whisperer.publication` forwarder. The user decided (2026-10-13) to move generic path utilities from this project to [pathlib-extensions](https://github.com/liboyin/pathlib-extensions), whose `OverwriteMode` and `prepare_output_file` they already build on, in this order. (1) `truncate_filename` keeps only the trailing run of extension-like suffixes (a dot followed by ASCII letters or digits, such as `.tar.gz` or `.mp4`) and truncates everything else as stem text, so a long title containing a dot no longer raises and a long name without a suffix no longer returns its parent directory. (2) The low-level publication functions (`resolve_publication_target`, `publish_staged_file`) and one shared overwrite-preflight helper move to the library. A full create-publish-clean-up context manager waits for a second consumer, because this project's callers own documented stage names and fault-injection tests. (3) Title-to-filename construction moves after the B5 naming decision. Library messages keep using `print()`. The user pushes library commits; this project updates its commit pin only after that push, and `youtube_whisperer.publication` stays as a compatible forwarder under [D18](#d18). | NB36, NB37, B5 |
| <a id="d48"></a>D48 | **Superseded in part by [D49](#d49)** for the SRT helpers' defaults. The user decided (2026-10-22) to adopt pathlib-extensions `fff2bf6`, whose `OverwritePolicy` (`ALWAYS`, `NEVER`, `RENAME`) replaces `OverwriteMode`. `PROMPT` is removed because a web app cannot ask for consent. Every public function that defaulted to `PROMPT` now defaults to `NEVER`, the policy the workers already use, and accepts `OverwritePolicy` only: a hard break of [D18](#d18) for these parameters, because the library will remove `OverwriteMode`. `RENAME` raises `ValueError` here: in the library it now writes a numbered copy such as `Title [id].1.mp4`, and a numbered SRT beside its video would break the MP4/SRT pairing that asset cleanup and `ls_mp4_without_srt.sh` rely on; nothing in the application used it. Video, SRT and WAV publication move to the library's `StagedFile`, superseding the part of [D46](#d46) that deferred a context manager until a second consumer needed one. The library will deprecate and then remove `OverwriteMode` and its `publication` module after this migration, so this project imports neither: the `youtube_whisperer.publication` forwarder is removed, superseding its D18 forwarding clause in D46; its commits were never pushed. | NB38, NB39, NB40 |
| <a id="d49"></a>D49 | The user decided (2026-10-23), after the D48 gap review, four follow-ups. (1) `require_supported_policy` accepts only the `OverwritePolicy.ALWAYS` and `NEVER` objects and raises `ValueError` for anything else, because the library routes every other value, including stale `OverwriteMode` members and plain strings, to its numbered `RENAME` path; this supersedes NB38's accepted absence of a runtime check, and mypy still guards typed callers. (2) `save_segments_as_srt` and `deduplicate_srt_file` default to `ALWAYS`, like `publish_srt_text`, so the whole SRT module shares one default and in-place deduplication works without an explicit policy; this supersedes D48's `NEVER` default for those two functions only, and the in-repository callers already pass explicit policies. (3) The Azure worker reuses a sidecar WAV through `save_as_wav_file(..., NEVER)` instead of its own existence check, so the source must now exist even when its WAV does. (4) pathlib-extensions gains a stage-file name option on `StagedFile`, which video and WAV publication adopt after the user pushes it; the library marks `OverwriteMode` and its `publication` module deprecated without removing them yet. A library staged text writer was declined. | NB42–NB45 |

### Dependencies are locked and installed with uv

Implemented by [NB46](tasks/closed/NB46.md) ([D50](#d50)) and [NB47](tasks/closed/NB47.md) ([D52](#d52)). This replaced a `pip freeze` snapshot (`requirements.txt`) that was installed into the system Python and regenerated whenever the devcontainer was created.

`pyproject.toml` declares dependencies and `uv.lock` pins the full resolution: every package version and artifact hash, and the commit of the `pathlib-extensions` git dependency. The lock changes only when someone runs `uv lock`, so lock refreshes become deliberate, reviewable commits. Dev tools (pytest, mypy, ruff and friends) live in the `dev` dependency group and are locked too, so a gate result no longer depends on which day the devcontainer was rebuilt.

The image installs the lock into a virtual environment at `/opt/venv`, created from the distro's `python3`. The venv sits outside the project directory because the devcontainer bind-mounts the workspace over `/workspaces/youtube-whisperer`, which would hide an in-project `.venv` built into the image. A venv also keeps apt-installed Python packages out of the application environment; the old snapshot captured Ubuntu's `setuptools` and `wheel` for that reason.

A lock resolved against PyPI cannot be installed through the `PYPI_PROXY` mirror with `uv sync`. Verified on 2026-11-06 with uv 0.13.7 and a local mirror that rewrites file URLs to itself, as devpi does: `uv sync --locked` reports that the lock needs updating because the index URL differs, and `uv sync --frozen` downloads from the `files.pythonhosted.org` URLs recorded in the lock, bypassing the mirror. Exporting the lock to a hash-pinned requirements file and installing it with `uv pip sync` fetched all 90 artifacts through the mirror, and a corrupted hash failed the install. The shared helper `uv_install.sh` therefore installs by export, in two steps: dependencies before the source is copied, so a source change keeps that layer, then the editable project. The Dockerfile has two targets. `runtime` is what every Compose service builds; `dev`, built only for the devcontainer's `app` service through `.devcontainer/docker-compose.devcontainer.yaml`, adds the `dev` group through the same helper ([D52](#d52)). Every PyPI package therefore comes through the mirror (the `pathlib-extensions` git dependency still comes from GitHub), and creating the devcontainer needs no PyPI access. Because the helper exports with `--frozen`, the image build does not check that the lock matches `pyproject.toml`; the devcontainer creation hook does, with `uv lock --check --offline`. With PyPI as the configured index, and an up-to-date lock, that check works from the files alone: verified on 2026-11-06 with an empty cache. A stale lock fails it, though uv's message is about being unable to fetch the git dependency offline. uv itself is copied into the image, pinned by tag and digest, because the devcontainer runs it (`uv lock`, and `uv sync` in `update-dependencies.sh`). The venv and project directory are created owned by the runtime user, so the devcontainer can update the venv without a recursive `chown` duplicating it into another layer. Refreshing the lock still needs PyPI, because a lock resolved through the mirror would record the mirror's URLs.

| ID | Accepted decision and rationale | Applies to |
|---|---|---|
| <a id="d50"></a>D50 | **Superseded in part by [D52](#d52)** for the devcontainer's dev install. The user decided (2026-11-06) to replace manual pip snapshotting with uv. (1) A full uv project: `uv.lock` is committed and `requirements.txt` is removed. (2) The image installs into a venv at `/opt/venv`, not the system Python, using the apt `python3` (3.12); uv never downloads an interpreter. (3) Dev dependencies move from the `dev` optional extra to a PEP 735 `dev` dependency group. (4) The image's uv install step is a new shared helper in [`docker-build-common`](https://github.com/liboyin/docker-build-common), added beside the unchanged pip helper and released under a new tag, so other projects can migrate one at a time; the user preferred this to a long-lived `uv` branch, which would recreate the drift the shared repository exists to prevent. On 2026-11-06 the user authorized the main agent to tag and push the library. The pin was committed in `5e03eb2` ahead of the tag; `v1.2.0` (commit `252780a`) was then published, and `git ls-remote` confirmed it, before any of this project's commits were pushed. (5) The first lock keeps the versions of the last `pip freeze` snapshot, so the migration does not also upgrade dependencies. (6) The user asked (2026-11-06) for a script to update dependencies: `update-dependencies.sh` runs `uv lock --upgrade` (or `--upgrade-package` for each named package) and then `uv sync --locked`. This supersedes NB5's earlier rejection of an `update_lock.sh`. That proposal belonged to the pip-snapshot mechanism, and the user has now asked for a script on top of uv. | [NB46](tasks/closed/NB46.md), [NB5](tasks/closed/NB5.md) |
| <a id="d51"></a>D51 | The user decided (2026-11-06) to stay on Python 3.12; a 3.14 migration is not planned. Recorded for any future revisit, as checked on 2026-11-06: Ubuntu 26.04's apt `python3` is 3.14.3, and NVIDIA publishes `nvidia/cuda` Ubuntu 26.04 images only for CUDA 13.x. The ctranslate2 4.8.4 wheel links `libcublas.so.12`, and its 4.8.x release notes do not mention CUDA 13, so a 26.04 CUDA image alone would break GPU transcription. PyPI had cp314 Linux wheels for ctranslate2 4.8.5, onnxruntime 1.31.1, av 19.0.2 and numpy 2.5.4, and a Python-version-independent Azure Speech SDK wheel. | Interpreter version; [D45](#d45) |
| <a id="d52"></a>D52 | The user decided (2026-11-06) that dev tools are installed through the PyPI mirror too, because their internet connection can be unstable. Of three options, they chose a separate `dev` Dockerfile target built only for the devcontainer's `app` service, rather than dev tools in every production image (larger images) or a creation-hook install via the mirror (a second copy of the helper's proxy logic). This supersedes the part of [D50](#d50) under which the devcontainer installed the dev group with `uv sync --locked` from PyPI: the hook now only runs `uv lock --check --offline`. | [NB47](tasks/closed/NB47.md) |

### Development container

The devcontainer is where agents work, so it never inherits the production mounts. Its default configuration starts the same services as production, against development-only storage. Real data is opt-in. The rules for agents inside either configuration live in [AGENTS](AGENTS.md#environment).

| ID | Accepted decision and rationale | Applies to |
|---|---|---|
| <a id="d54"></a>D54 | The user decided (2026-11-22) to isolate the devcontainer from host data, as youtube-collector does (its decision C28). This supersedes [D10](#d10). Opening the default devcontainer still starts Redis, the API container and the three workers. Every service gets development-only storage instead of the production mounts: a throwaway media library, its own model cache, no browser profile and its own Redis volume. The opt-in **youtube-whisperer (REAL DATA)** configuration (`.devcontainer/real-data/`) adds the real media library, model cache and a read-only profile back. It refuses to start without `ASSETS_DIR`, and it keeps the development Redis volume, so a development stack never shares the production queue. The devcontainer has its own Compose project, `youtube-whisperer-dev`, with no fixed container names and no published port, so it can run beside the production stack. Production Compose files are unchanged and keep the directory-named project, so production volumes and the queue persist. [T1](tasks/closed/T1.md) | Devcontainer storage and project; [README dev container](README.md#dev-container-recommended) |
| <a id="d55"></a>D55 | The user decided (2026-11-22) that the devcontainer uses SSH agent forwarding instead of a `~/.ssh` bind mount, as youtube-collector does (its decision C31). No key files enter the container. The creation hook writes GitHub's SSH host keys, fetched over HTTPS from `api.github.com/meta`, to `~/.ssh/known_hosts`. [T1](tasks/closed/T1.md) | Devcontainer mounts and creation hook |
| <a id="d56"></a>D56 | **Superseded in part by [D62](#d62)**, which removed the clone of `agent-workflow-common`. The user decided (2026-11-22) to provision persistent agent state and the shared `agent-workflow-common` checkout as youtube-collector does (its decision C61). The devcontainer's `dev_persist` volume holds Claude Code and Codex state, which survive rebuilds on one machine. The creation hook clones `agent-workflow-common` into that volume and links it at `/workspaces/agent-workflow-common`. The checkout is unpinned and never updated automatically, because the shared workflow is development tooling rather than part of the project. The user pulls it manually. [T1](tasks/closed/T1.md) | Devcontainer creation hook; shared agent tools |

## Coordinator redesign

**Accepted requirements, partly implemented (2026-12-26).** T15 (end-to-end tests) and T16 (the switch-over) are missing. This repository becomes a coordinator that calls two separate services over HTTP. `youtube-collector` downloads videos and captions, and `media-transcriber` transcribes media. T10 (the foundation) has replaced the code of the old system. Every other section except [Engineering governance](#engineering-governance) now describes only that system, at the tag `monolith-final`, until the [switch-over](#switch-over). [D50](#d50), [D52](#d52) and [D55](#d55), on dependencies and Git access, still hold for the coordinator.

The IDs that start with C or M belong to the DESIGN of `youtube-collector` and of `media-transcriber`.

### Scope of the coordinator

The coordinator remembers what the user asked for, sends each step to the right service, and reports the result.

- It downloads nothing, transcribes nothing, and never touches the staging share.
- The collector and the transcribers never call each other. Only the coordinator calls them, and only through their HTTP APIs.
- The collector and the transcribers still share the staging area as files. The collector writes the MP4, and a transcriber reads it and writes the SRT beside it ([D71](#d71)).
- The coordinator passes on the paths that the services report, which are relative to the staging root.
- The user moves finished files into the media library by hand.

Not included in this version:

- playlists, channels, file patterns and download-only jobs. The user can submit a playlist or a download-only job directly to the collector.
- automatic retries, fallback from one transcriber to another, and automatic choice of a transcriber.
- replacing an existing SRT.
- listing or cleaning the files on the share, which `GET /assets` and `DELETE /assets` do today.
- `/live/` URLs, which the collector rejects (C63). The user submits the watch URL after the stream has ended.
- notifications, a status page and a command-line interface.
- backward compatibility with the current HTTP API, Python functions, settings, queue or file names.

### Submission

One submission holds one or more entries. The coordinator accepts or refuses each entry on its own, and gives the reason for a refusal. An entry has these fields:

| Field | Meaning |
|---|---|
| Source, required | Exactly one of a video URL, or the path of a media file relative to the staging root |
| `language`, required | `en-US` or `zh-CN` |
| `transcriber`, required | `mac`, `cuda` or `azure` |
| Ignore captions, optional | Do not fetch captions from YouTube. It is off by default, and applies to a video URL only. An SRT that already exists still wins, so this does not guarantee a transcription. |

The coordinator removes whitespace around a URL. It normalizes a path as the transcriber does, so that `./a.mp4` and `a.mp4` are one file. It then refuses an entry in these cases:

- The URL does not name a single video, by the URL rules of the collector.
- The path is not a plain relative path to a media file, by the path rules of the transcriber.
- The named transcriber has no configured address.
- The entry conflicts with another job, by the rule below.

The coordinator checks only the form of a path. A missing file fails the job later, when the transcriber looks for it.

**One job for each output.** Two media files can lead to one SRT, such as `clip.mp4` and `clip.wav`. A job therefore reserves its video ID, or the SRT path that belongs to its file.

- A file at the staging root whose name starts with `<video ID> - ` also conflicts with a job for that video. It does not conflict with another file that has a different SRT path, because an ordinary name can look like a video ID.
- Entries of one submission are checked in order, so the first of two equal entries is accepted. A malformed entry does not affect the others.
- When the collector reports the media path, the coordinator checks the SRT path again. If another job has reserved it, the video's job fails with that reason.
- The coordinator cannot see the share. It does not detect two spellings of one file that differ in case, or symlinks. The user submits a path as the share spells it.
- The user does not replace a media file while its job runs. The transcriber would put the transcript of the old recording beside the new one.

### Workflow of a job

```text
video URL:      queued → downloading → ready → transcribing → done | failed
existing file:  ready → transcribing → done | failed
```

| State | Meaning | It can also become |
|---|---|---|
| `queued` | No request has reached the collector | `cancelled`, or `failed` if the collector refuses the job |
| `downloading` | The collector has the job, or may have it | `done`, `failed`, or `cancelling` |
| `cancelling` | The user cancelled a download that still runs | `cancelled` when it ends, or `failed` if the user gives up |
| `ready` | The job waits for its turn at the transcriber | `cancelled`, or `failed` if the transcriber refuses the job |
| `transcribing` | The transcriber has the job, or may have it. It does not show that the engine runs. | `ready` if the request was certainly not received |

1. For a video URL, the coordinator submits a `videos-with-captions` job to the collector. If the entry ignores captions, it submits a `videos` job instead.
2. The coordinator reads the collector's job at intervals until it is `finished`.
3. It decides by the state of the job's one item first, and by the captions only after that:

| Item | Captions | Result |
|---|---|---|
| `failed` | any | The job fails, even if an MP4 or an SRT was published |
| `done` | `downloaded` or `existing` | The job is `done` |
| `done` | `unavailable`, `error` or not requested | The job is `ready`, with the reported media path |
| missing, more than one, for another video, or without the media path that the next step needs | any | The job fails with the reason "unexpected answer" |

4. When [the transcriber is free](#one-job-at-a-time), the coordinator sends it the media path and the language.
5. The coordinator reads the transcriber's job at intervals until it ends. Both `transcribed` and `existing` make the job `done`.

A finished job shows where its SRT came from: `downloaded`, `transcribed` or `existing`. The language and the origin of an `existing` SRT are unknown.

An answer that breaks the contract of a service fails the job with the reason "unexpected answer", in every step. An unreadable answer to a submission is the exception, because it is an [unclear send](#state-and-recovery).

The order in step 3 matters. The collector publishes the SRT before the MP4 (C57), so a failed item can have captions that were `downloaded`.

### One job at a time

The coordinator gives each transcriber one job at a time, so that a machine that stops can hold at most one job ([D72](#d72)).

- It sends a job only if the transcriber's `/health` reports healthy, and no job that it sent there before is unfinished.
- A job that the transcriber may have received counts as unfinished until its result is known.
- It sends nothing to a transcriber whose `/health` does not name exactly the expected engine: `mlx-whisper` for `mac`, `faster-whisper` for `cuda`, and `azure-speech` for `azure`. An address that is set wrongly could otherwise cost money.
- It keeps reading a job that it sent, even while `/health` reports a problem.
- Ready jobs for one transcriber go in the order of their submission. The transcribers do not wait for each other.
- A ready job that is not sent yet can still be cancelled.
- A job that the user has [given up](#waiting-failures-and-cancellation) no longer counts.
- The rule does not apply to the collector, which receives each job at once.
- The user does not send jobs directly to a transcriber while the coordinator runs, except for maintenance ([D74](#d74)). The coordinator does not see such jobs, so they can compete with its own.

### Languages and captions

| `language` | Caption candidates for the collector, in order | Sent to the transcriber |
|---|---|---|
| `en-US` | `en-US`, `en` | `en-US` |
| `zh-CN` | `zh-CN`, `zh-Hans`, `zh` | `zh-CN` |

- The candidates are broader than the language because the collector has no fallback to a shorter tag (C12). A request for `en-US` alone would miss a plain `en` track.
- Captions that a person made and captions that YouTube generated both count. The collector prefers the first kind.
- For `zh-CN`, captions in Traditional Chinese are acceptable, such as those for Hong Kong or Taiwan.

### Waiting, failures and cancellation

| Event | Result |
|---|---|
| A service cannot be reached, its work is paused, it runs the wrong engine, or the transcriber is unhealthy or has another job of the coordinator | The job waits without a time limit, and shows the service that it waits for |
| The download fails | The job fails with the collector's reason |
| YouTube has no matching captions, or the caption service fails after a successful download | The job continues with transcription, also with `azure`, which costs money. The job shows the caption error. |
| Transcription fails, finds no speech, or its output is rejected | The job fails with the transcriber's reason |
| A service reports a failure without a reason, because its record was cleared | The job fails, and says that the details are gone |
| The media file is gone before transcription | The job fails, and the reason says that the file is missing |
| A service no longer knows a job that the coordinator sent | The job fails with the reason "result unknown", and never counts as a success |

- A job stays with the transcriber that it names, whatever the state of that machine.
- The coordinator never repeats failed work. The user submits again, and MAY name another transcriber.
- A later success for the same video or the same SRT path clears the earlier failure.
- The user can cancel a job until a transcriber may have received it. The cancellation and the start of a send exclude each other, so exactly one of them wins.
- A `queued` or `ready` job is cancelled at once. A `downloading` job becomes `cancelling` and stays an ordinary active job, so its video stays reserved ([D77](#d77)).
- `cancelling` ends when the collector's job is finished or no longer known. Nothing is transcribed. If the coordinator does not know the collector's job ID, it waits until the collector lists no unfinished job for that video.
- The user can give up a job that a service has or may have ([D78](#d78)). The job fails at once and frees its reservation and its transcriber. The answer warns that the service can still finish the job, and that Azure can still charge for it.

### State and recovery

- One SQLite table holds one row for each job. It records the entry, the job ID at each service, the state, the error, the captions used, the file paths and the timestamps.
- One background loop moves every job forward. A service that does not answer MUST NOT stop the progress of jobs that wait for another service.
- After a restart, the loop continues from the saved job IDs.
- Every service has its own requests and deadlines, so one silent service cannot use up the time of the others.
- `done` and `cancelled` jobs stay for at least 30 days. `failed` jobs stay until the user clears them or a later success clears them.
- The services keep a finished job for at least 7 days by default. If the coordinator is off for longer, a result can become unknown.

**Unclear sends.** The answer to a submission can get lost, and the process can end before it saves the answer.

- Only a connection that failed before the request left counts as not received. The job then keeps its earlier state and can still be cancelled. A timeout, a server error or an unreadable answer to a submission is unclear.
- **Transcriber:** the coordinator never sends a transcription twice ([D76](#d76)). It creates a submission ID and saves it before it sends the job, and the transcriber shows that ID on the job.
- After an unclear send, or a restart without a saved answer, the coordinator searches the transcriber's job list for the ID. If it finds the job, it follows it from its current state.
- If a second search, at least one minute after the first, also finds nothing, the job fails with the reason "result unknown". The user then checks the share and submits again.
- While the transcriber cannot be reached or runs the wrong engine, the search waits, because the job can still be there. The search does not need a healthy transcriber.
- **Collector:** the coordinator sends the job again without an ID. The collector finds existing files, so the cost is at most repeated YouTube traffic, which C46 accepts.

### Coordinator API

| Endpoint | Purpose |
|---|---|
| `POST /jobs` | Submit one or more entries |
| `GET /jobs`, `GET /jobs/{id}` | Read the state, the service that a job waits for, the captions used and the file paths |
| `DELETE /jobs/{id}` | Cancel a job. With `?give_up=true`, give up a job that a service has. |
| `GET /failures` | List the failures that are not cleared |
| `DELETE /failures`, `DELETE /failures/{id}` | Clear all failures, or one |
| `GET /health` | The coordinator's own health, and the state of each configured service |

- FastAPI's `/docs` page is the user interface of the first version.
- `POST /jobs` answers 200 with one result for each entry, also if it refuses every entry. A body that is not a list, or an empty list, gives 422.
- `DELETE /jobs/{id}` answers 200 with the job. It answers 409 if the job has ended, or if only giving up is possible. An unknown ID gives 404. `DELETE /failures/{id}` also gives 404 for a job that has not failed.
- `/health` lists each service as up, paused, unhealthy or down, with the reason and the time of the last observation. Before the first observation, the state is unknown.
- `/health` passes on the collector's `warnings`, such as those about cookies, if the collector sends any.
- `/health` answers 503 only if the coordinator's own database or loop has failed. A problem of a service leaves it at 200.
- When the MP4 and its SRT are both visible on the share, the work is complete and the user can move them. An MP4 alone means that the job is in progress or has failed.
- `done` repeats what the services reported. It does not show that the files are still on the share.

### Deployment of the coordinator

- The coordinator runs as one container on the collector's Docker host, with one named volume for its database.
- It has no GPU, staging mount, browser profile, model cache or Azure key.
- The address of each service is a setting. A transcriber without an address is not available.
- The host ports are settings, because the collector and the transcriber both use 8000 by default, and the current system uses 8001.
- It uses Python 3.14, like the two services. The CUDA libraries that kept this repository on 3.12 ([D51](#d51)) move out.
- It is unauthenticated and for a trusted LAN only ([D5](#d5)).

### Switch-over

The user approved the start of the implementation on 2026-12-26, after the second design review. The coordinator is built on `main`, before the services are deployed.

**Before the switch:**

1. Tag the last version of the current system, as `monolith-final`. Its running containers stay untouched while the coordinator is built.
2. Record the running system's revision, Compose project name, containers, images, ports and volumes. Record the exact start command too, because `docker-compose.yaml` needs the NVIDIA runtime and `docker-compose.cpu.yaml` does not.
3. Keep a private copy of its `.env` with the checkout of the tag. The coordinator never reads that file.
4. Deploy the collector, the Mac transcriber and the Azure transcriber, and pass the checks that T16 (switch-over) lists. Do not recreate a transcriber's database while the coordinator has a job there.
5. Run the coordinator beside the current system, with its own Compose project name, port and volume. Try a few videos. Do not give one video to both systems, and do not let both download from YouTube at the same time.

**The switch:**

1. Stop submitting to the current system.
2. Let its YouTube queue finish first, because that queue creates transcription tasks. Then check all three streams and their pending entries. Review the dead letters separately.
3. Move its files off the share.
4. Stop it with its recorded project name, and without `-v`. Keep its Redis volume and images until the user is satisfied.
5. Once the way back is no longer needed, delete the old `.env` with its copy of the Azure key.

**Commands for the old system.** Its Compose project name comes from its folder, so a checkout in another folder starts with an empty queue. If this folder no longer holds the old version, use a checkout of the tag with `-p <recorded name>`, the same `.env` and absolute host paths.

**Going back:** stop submitting to the coordinator, and list its unfinished jobs. Cancel the jobs that no service has. Let the others finish, because the services do not stop with the coordinator. Then stop the coordinator, keep its database volume, and start the old system with its recorded command.

The CUDA transcriber joins when its machine and image are available.

At the switch-over, this document is rewritten to describe the coordinator.

### Coordinator assumptions

The user confirmed these points on 2026-12-26:

- If a service refuses a request as invalid, the job fails. If a service answers with a server error, the job waits as for an unreachable service. After a submission, a server error counts as an [unclear send](#state-and-recovery).
- If a submission to a transcriber gets no clear answer, the job counts as possibly received, so it can no longer be cancelled, only given up.
- Clearing a failure deletes its job from the coordinator. It does not clear the failure record that the service keeps.
- If the collector fails an item after its media was published, for example because an SRT cannot be written, the job fails.
- The polling interval and the request timeouts are implementation defaults.

### Coordinator decisions

The user made these decisions on 2026-12-26. [The design review](project-reviews.md#coordinator-design-review--2026-12-26) of the same day led to D73 to D75. [The second review](project-reviews.md#second-coordinator-design-review--2026-12-26) led to D76 to D78.

| ID | Accepted decision and rationale | Applies to |
|---|---|---|
| <a id="d63"></a>D63 | This repository becomes a coordinator over `youtube-collector` and `media-transcriber`, rewritten in place under its current name. Nothing keeps backward compatibility. Once T10 replaces the code, this supersedes [D18](#d18), the naming of [D47](#d47), the Python version of [D51](#d51) and the two dev container configurations of [D54](#d54), and it settles the open topology of [D53](#d53). | [Coordinator redesign](#coordinator-redesign) |
| <a id="d64"></a>D64 | Azure Speech stays available, as an engine of `media-transcriber` in its own CPU deployment. Most of that service does not depend on the engine, so a third repository would copy it. A coordinator that called Azure itself would need the share, ffmpeg and the key. | T27 of `media-transcriber` |
| <a id="d65"></a>D65 | Every job names `mac`, `cuda` or `azure`. There is no default, no generic Whisper choice and no fallback. The Mac and CUDA are both supported, and the coordinator works while either is absent. | [Submission](#submission) |
| <a id="d66"></a>D66 | The coordinator accepts single videos and files on the share. It accepts no playlists for now, which agrees with C47, and no channels, file patterns or download-only jobs. | [Submission](#submission) |
| <a id="d67"></a>D67 | One SQLite table and one polling loop replace Redis. Each service has its own queue (C1, M2), so the coordinator only follows jobs. | [State and recovery](#state-and-recovery) |
| <a id="d68"></a>D68 | The language is required, and is `en-US` or `zh-CN`. Manual and generated captions both count, and an entry can ignore captions. Requiring manual captions was rejected as the default, because it would transcribe many more videos and change the collector. | [Languages and captions](#languages-and-captions) |
| <a id="d69"></a>D69 | **Refined by [D77](#d77) and [D78](#d78)** for cancellation. No automatic retry, one active job for each video or output file, and cancellation only before a transcriber receives the job. A second transcription of one file could cost money, and on the Mac's share it could replace an SRT (M21). | [Waiting, failures and cancellation](#waiting-failures-and-cancellation) |
| <a id="d70"></a>D70 | The switch-over needs the collector, the Mac and Azure, but does not wait for CUDA. Its GPU is down for a few weeks, and the current system has Azure, which the user still needs. | [Switch-over](#switch-over) |
| <a id="d71"></a>D71 | The collector and the transcribers keep the shared staging area. The user prefers services that are coupled only through the coordinator's API calls, but accepts the shared files for now, because the media library is maintained by hand. The alternative was to upload media to the transcriber and return the SRT through the API. Revisit if the maintenance of the library is automated, or if a transcriber cannot mount the share. | [Scope of the coordinator](#scope-of-the-coordinator) |
| <a id="d72"></a>D72 | The coordinator sends each transcriber one job at a time, and only while it is healthy. A transcriber accepts jobs even when it has lost the share, and cannot cancel them. Sending every ready job at once could strand a whole batch on one machine. The accepted cost is an idle gap of up to one polling interval between jobs. | [One job at a time](#one-job-at-a-time) |
| <a id="d73"></a>D73 | **Superseded in part by [D76](#d76)**, which never sends a job twice and uses the ID only to find it. The coordinator gives each transcription job a submission ID, and a transcriber that receives the same ID again returns the original job. Without it, a lost answer could start and bill an Azure job twice. The collector gets no such ID, because C46 accepts repeated traffic there. Failing every unclear send was the alternative. | T28 of `media-transcriber`; [State and recovery](#state-and-recovery) |
| <a id="d74"></a>D74 | While the coordinator runs, the user sends transcriptions only through it, except for maintenance. A lock that also covers direct jobs would need a common owner for all transcribers, which one user does not need. | [One job at a time](#one-job-at-a-time) |
| <a id="d75"></a>D75 | A transcription without text is a failure, "no speech found", and writes no SRT. An empty SRT would look like finished work. | T29 of `media-transcriber` |
| <a id="d76"></a>D76 | After an unclear send, the coordinator looks for the job by its submission ID and never sends it again. If the job is not there, it fails as "result unknown". A repeat with the same ID is safe only while the transcriber remembers it, and a shorter retention or a new database would make Azure charge twice. The accepted cost is a rare manual resubmission. This also replaces the 6-day limit of the first version. | T28 of `media-transcriber`; [State and recovery](#state-and-recovery) |
| <a id="d77"></a>D77 | A cancelled download stays active as `cancelling` until the collector's job ends. A separate reservation for cancelled jobs could stay forever, or end too early if the collector's job ID was unknown. | [Waiting, failures and cancellation](#waiting-failures-and-cancellation) |
| <a id="d78"></a>D78 | The user can give up a job that a service has. A machine that is gone for good would otherwise block the video and its transcriber forever. | [Waiting, failures and cancellation](#waiting-failures-and-cancellation) |

## Engineering governance

These decisions record accepted policy and its rationale. [WORKFLOW](WORKFLOW.md), [AGENTS](AGENTS.md), the [review skill](.agents/skills/adversarial-review/SKILL.md) and the [group workflow](.agents/skills/grouped-task-execution/SKILL.md) own current requirements and procedures. Historical supersessions below do not reactivate retired requirements. Automated tests must remain isolated from live services, models and host data.

### Current decisions

These decisions still set this project's own rules:

- [D1](#d1): the mypy gate covers `youtube_whisperer` only, and tests are not type-checked.
- [D29](#d29): agents work in the dev container with harness permissions set to Full Access or bypass.
- [D30](#d30): under Claude Code, `dispatch.py` runs the Codex CLI for each formal review.
- [D44](#d44): after a task group's commits, the main agent reviews the committed range for gaps.
- [D57](#d57): new tasks and ad-hoc completion records take the next `T` ID.
- [D61](#d61): the Ruff configuration matches youtube-collector's.
- [D62](#d62): the shared workflow is installed from release tags of agent-workflow-common, and `scripts/run-gates.sh` is the one gate command.

The tables below are the history of the governance decisions. WORKFLOW.md and the synced skills now own the rules that the other rows set.

### Validation and coverage

| ID | Accepted decision and rationale | Applies to |
|---|---|---|
| <a id="d1"></a>D1 | Tests are not type-checked. The mypy gate covers `youtube_whisperer` only, and widening it is not planned work. | mypy gate |
| <a id="d4"></a>D4 | **Superseded by [D62](#d62)**, under which the shared `check_coverage.py` owns the coverage policy. `check-coverage.sh` owned the executable coverage policy. `pyproject.toml` keeps the pytest and aggregate coverage configuration. | Coverage policy |

### Tooling and review

| ID | Accepted decision and rationale | Applies to |
|---|---|---|
| <a id="d28"></a>D28 | **Superseded in the respects stated below.** Established valid scratch execution, invariant-based evidence, content-based baseline reuse and retained records. D29 supersedes permission handling; D34 refines validation cost and record requirements. | [AGENTS validation](WORKFLOW.md#validation-and-review); [review skill](.agents/skills/adversarial-review/SKILL.md) |
| <a id="d29"></a>D29 | Assume Full Access/bypass in the devcontainer while respecting enforced platform policies and preserving secret, host-data and test-ownership protections; supersedes D28's dispatch troubleshooting. | [AGENTS scope](WORKFLOW.md#scope-and-decisions) |
| <a id="d30"></a>D30 | Claude Code dispatches adversarial review through the standalone Codex CLI; Codex uses its native subagent tools. The devcontainer installs standalone Codex through its native installer; installer-owned commands and shell PATH setup replace the Claude Code plugin prerequisite, extension binary discovery and repair hooks. | [Reviewer dispatch](.agents/skills/adversarial-review/SKILL.md#reviewer-session); [devcontainer setup](README.md#dev-container-recommended) |
| <a id="d31"></a>D31 | **Superseded in the respects stated below.** Introduced reviewer continuity instead of fresh per-fix and separate Astra group reviewers. D34 supersedes the session-wide requirement with task/group continuity and optional replacement. | [Reviewer lifecycle](.agents/skills/adversarial-review/SKILL.md#reviewer-session) |
| <a id="d32"></a>D32 | Retain cosmetic reuse and delta-based follow-ups with full gates after non-trivial fixes. D34 supersedes mandatory additional group review. | [Review scope](.agents/skills/adversarial-review/SKILL.md#review-scope) |
| <a id="d33"></a>D33 | Require scratch copies for writable execution, not source/diff inspection or retained evidence output. | [Review procedure](.agents/skills/adversarial-review/SKILL.md#procedure) |
| <a id="d34"></a>D34 | The user approved proportionate governance to reduce validation and review overhead: targeted mutation evidence for high-impact invariants and removed/weakened coverage, relevant baselines with full gates for broad/uncertain baselines and substantive final candidates, one review per independent commit or cohesive combined change, additional group review only for uncovered integration risks, task/group reviewer continuity, compact records with detailed provenance for optional reuse, and justified non-blocking deferrals without routine approval. This supersedes the broader mutation mandate, full-baseline mandate, D31's session-wide lifecycle, D32's unconditional group review and mandatory user disposition of every non-blocking finding. Material decisions still require confirmation; test isolation, independent review and unresolved-blocker protections remain. | [AGENTS.md](AGENTS.md); [review skill](.agents/skills/adversarial-review/SKILL.md); [group workflow](.agents/skills/grouped-task-execution/SKILL.md) |
| <a id="d35"></a>D35 | **Superseded in part by [D59](#d59)**, under which the main agent implements a group itself. Refine D34 after NB6/NB7: allow one implementation agent for coupled tasks sharing code, one authoritative task boundary, one primary producer of mutation evidence with independent verification and required additions or reruns, and compact reports without duplicated logs or empty sections. Required gates, independent review, isolation, integrity checks and finding dispositions remain. | [Group workflow](.agents/skills/grouped-task-execution/SKILL.md); [review skill](.agents/skills/adversarial-review/SKILL.md); TODO maintenance |
| <a id="d36"></a>D36 | The user requested governance improvements after NB27/NB28/N12. The resulting policy was committed as `3afac8a`. Refine D34/D35 with an explicit candidate-freeze handoff, invariant-based evidence for consolidated tests, mutation containment under changed control flow, affected-case reruns for scratch-only corrections, and concise evidence retention with storage lifetime disclosure. Whole-batch reruns are not a policy requirement for scratch-only probe corrections. The user accepts temporary evidence storage with disclosed lifetime limits for this project. Required application gates, independent review and test ownership remain. | [AGENTS test guidelines](WORKFLOW.md#tests); [group workflow](.agents/skills/grouped-task-execution/SKILL.md); [review evidence](.agents/skills/adversarial-review/SKILL.md#evidence-retention); [scratch execution](.agents/skills/adversarial-review/references/scratch-testing.md) |
| <a id="d37"></a>D37 | **Superseded by [D60](#d60)**, which moved the records to `tasks/closed/` and replaced the closure index with Outcome lines. Closing a TODO task archives its boundary, disposition, evidence, review results and limitations in `completed_work/<ID>.md`, with a one-line TODO index entry in the same commit. This refines D36's temporary-storage allowance: working evidence may be temporary with disclosed lifetime limits, but essential completion evidence must persist in the archive or durable linked artifacts. | [TODO maintenance](tasks/README.md#maintaining-tasks); [review evidence](.agents/skills/adversarial-review/SKILL.md#evidence-retention) |
| <a id="d40"></a>D40 | **Superseded in part by [D59](#d59)**, under which the main agent implements without implementation agents. The user requested governance refinements after NB18/NB19/NB24. Implementation agents use the active harness's own subagent mechanism; the earlier group-workflow text assigning them `gpt-6.1-sol` was unintended, and that model remains fixed only for the reviewer. Claude Code reviewer dispatch through the standalone Codex CLI (D30) closes stdin so `codex exec` starts. Task boundaries name the affected compatibility surface, so D18 public APIs are checked before implementation rather than at review. Scratch runs retain one provenance summary line and failure excerpts instead of full passing logs. Tasks closed by one cohesive commit may share one full completion record. Required gates, independent review, isolation, evidence archival and finding dispositions remain. | [Group workflow](.agents/skills/grouped-task-execution/SKILL.md); [reviewer dispatch](.agents/skills/adversarial-review/SKILL.md#reviewer-session); [scratch recipe](.agents/skills/adversarial-review/references/scratch-testing.md); TODO maintenance |
| <a id="d41"></a>D41 | **Superseded in part by [D58](#d58)**, which moved the snapshot helper to the shared `agent-workflow-common` tools. Following the review of `48fff69`, the user requested implementation of the governance recommendations, then the Python snapshot rewrite with project tests and coverage. Plan commit boundaries before grouped implementation and link shared completion evidence while retaining candidate-specific results. Include advisory governance feedback in Close ([D44](#d44) moves it to the final report-and-reflect step); reflection does not authorize edits to governance or skills unless the user asks. Keep the snapshot helper skill-owned and outside the application package, using standard-library Python and deterministic JSON to preserve index fingerprints, symlink non-traversal and unusual filenames. Before any working-tree scan it refuses an index containing submodules or tracked paths below a working-tree symlink, because Git would then reach outside the root index; this repository has no submodules, and supporting them would need a separate design. File-based test loading and project coverage make the helper testable without application coupling. Required validation, review and evidence safeguards remain. | [Group workflow](.agents/skills/grouped-task-execution/SKILL.md); [TODO maintenance](tasks/README.md#maintaining-tasks); snapshot helper, now shared ([D58](#d58)); [test standards](WORKFLOW.md#tests); [test procedures](README.md#testing) |
| <a id="d44"></a>D44 | After the API group (N1/NB29/NB15), the user asked for a main-agent gap review independent of the adversarial-review skill, had its gaps fixed (NB35, N13) and the review repeated, then asked for that step to be added to the group workflow before the reflection. The workflow now closes with a gap review of the committed range followed by a separate report-and-reflect step; this moves the reflection out of Close, superseding D41 only in that placement. Gaps do not expand authorization: they are reported before fixing unless the user has asked for fixes, and fixes follow the normal boundary, gate, review and archival rules. | [Group workflow](.agents/skills/grouped-task-execution/SKILL.md) |
| <a id="d57"></a>D57 | The user decided (2026-11-22) that new tasks and ad-hoc completion records use the IDs `T1`, `T2` and so on. Existing B, N and NB IDs are kept and never renumbered. A severity prefix does not suit an ad-hoc completion record, and the new series cannot collide with the old IDs. | [TODO maintenance](tasks/README.md#maintaining-tasks); completion records |
| <a id="d58"></a>D58 | **Superseded in part by [D62](#d62)**, under which the shared tools are installed from releases. The user decided (2026-11-22) to use youtube-collector's review tooling, as the second change of the structure migration. The integrity snapshot, reviewer dispatch and documentation checks are the shared `snapshot.py`, `dispatch.py` and `check_docs.py` of the `agent-workflow-common` checkout ([D56](#d56)), configured by `agent-workflow.json`. This supersedes the part of [D41](#d41) that kept the snapshot helper skill-owned. The shared helper keeps its deterministic JSON, symlink non-traversal and refusals, and its tests live in that repository. Every scratch run goes through the skill-owned `mutate.py`, and `worktree_gates.py` can freeze a candidate in its own worktree. Both are ports of collector's tools. T2's review found containment and data-loss defects in them, which T2 fixed. `check-coverage.sh` is collector's, which refuses a `python3` that does not match `.python-version` or a `youtube_whisperer` resolving to another tree. T2 also made it refuse a package symlinked out of the working tree. Collector later ported T2's fixes in its T63, and [T5](tasks/closed/T5.md) ported back the further fixes of collector's T64. The reviewer model changes from `gpt-6.1-sol` with medium effort to `gpt-6.2-sol` with high effort, the shared default. Otherwise [D30](#d30)'s dispatch through the standalone Codex CLI and [D40](#d40)'s fixed reviewer model stand. The rest of the review skill is replaced in the governance change that follows. [T2](tasks/closed/T2.md) | [Reviewer dispatch](.agents/skills/adversarial-review/SKILL.md#reviewer-session); [scratch recipe](.agents/skills/adversarial-review/references/scratch-testing.md); [testing](README.md#testing) |
| <a id="d59"></a>D59 | The user decided (2026-11-23) to adopt youtube-collector's governance, as the third change of the structure migration. AGENTS.md follows collector's outline, and STYLE.md and `tests/README.md` are new. The two skills and the review references are collector's, with this project's review focus areas and task-rule links. The main agent implements a group itself, without implementation agents. The user reviews the diff of every governance edit before its commit. Every change that touches Markdown passes the documentation check, and the documents that predate STYLE are checked on changed lines only. Committed files do not refer to machine-local paths. Each run against real YouTube or Azure Speech needs the user's authorization for that run, because it can use the user's cookies and Azure bills each request. Until the task layout changes, the task rules stay in [TODO maintenance](tasks/README.md#maintaining-tasks). [T3](tasks/closed/T3.md) | [AGENTS](AGENTS.md); [STYLE](STYLE.md); [test conventions](tests/README.md); [group workflow](.agents/skills/grouped-task-execution/SKILL.md) |
| <a id="d60"></a>D60 | The user decided (2026-11-23) to adopt youtube-collector's task layout, as the last change of the structure migration. `tasks/README.md` owns the task rules, `tasks/TODO.md` holds the recommended order, the shared constraints and the index of open tasks, and each open task has a file in `tasks/open/`. Completion records live in `tasks/closed/`, whose listing is the index of closed tasks. Each record carries a one-line Outcome, which replaces the closure list that TODO kept. `completed_work/history.md` became `project-reviews.md`. No B, N, NB or T ID was renumbered, and the documentation check accepts all four series and the em-dash titles of the existing records. This supersedes [D37](#d37). [T4](tasks/closed/T4.md) | [Task rules](tasks/README.md); [open work](tasks/TODO.md) |
| <a id="d61"></a>D61 | The user decided (2026-11-23) that this repository's Ruff configuration is identical to youtube-collector's, as preparation for a shared governance framework. It selects `E`, `W`, `F`, `I`, `B`, `UP` and `D` explicitly, with the Google docstring convention and line length 120. An explicit selection does not depend on the default set of a Ruff version. Both locks pin the same Ruff version, because a newer version can add rules inside a selected family. A broader selection is changed in both repositories together. [NB2](tasks/closed/NB2.md) | `pyproject.toml`; [AGENTS Design and Documentation](WORKFLOW.md#design-and-documentation) |
| <a id="d62"></a>D62 | The user decided (2026-12-05) to install the shared workflow of agent-workflow-common as tagged releases, starting with `v5.3.1`. `.agents/tools/sync.py` installs the synced files, and `agent-workflow.json` records them. WORKFLOW.md holds the shared rules, and AGENTS.md keeps only this project's own sections. `.agents/review-profile.md` holds the review focus areas and the scratch-copy rules. `scripts/run-gates.sh` is the one gate command. It adds `sync.py --check` and the documentation check to the three earlier gates. The shared `check_coverage.py` replaces `check-coverage.sh`, and the user chose its default threshold of 90%, which every file already reached. The user also chose to move the two SRT utilities into `scripts/`, and to stop cloning agent-workflow-common in the creation hook, because an install fetches the release tag. The tests of the shared tools now live in agent-workflow-common, and [T6](tasks/closed/T6.md) maps each deleted test to its counterpart there. This supersedes [D4](#d4), the clone of [D56](#d56), and the copies and paths of [D58](#d58). [D30](#d30)'s dispatch through the standalone Codex CLI stands. [T6](tasks/closed/T6.md) | [AGENTS](AGENTS.md); [shared workflow](WORKFLOW.md); [shared tools](.agents/README.md); [testing](README.md#testing) |

### Documentation ownership

The user requested this split: DESIGN owns design, product contracts and decisions; README owns usage; TODO owns future work. It fulfills NB4 with DESIGN rather than a separate USER_STORIES document. D2, D3 and D7 were removed by the user and are not restored here; gaps in the identifiers are intentional. No cross-project governance synchronization requirement is carried forward.
