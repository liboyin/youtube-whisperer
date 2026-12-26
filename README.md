# YouTube Whisperer

`youtube-whisperer` coordinates two other services over HTTP. `youtube-collector` downloads YouTube videos and captions, and `media-transcriber` turns media into SRT subtitles. The coordinator remembers what you asked for, sends each step to the right service, and reports the result.

- [DESIGN.md](DESIGN.md#coordinator-redesign) owns the requirements and the design.
- [tasks/TODO.md](tasks/TODO.md) owns the outstanding work.
- [AGENTS.md](AGENTS.md) and [WORKFLOW.md](WORKFLOW.md) own the working standards.

**Status: the coordinator is complete but untried.** It is tested against fake services only. [T16](tasks/open/T16.md) is the switch-over. Until then, the old system does the work.

**The old system.** Its last version, which downloads and transcribes by itself, has the Git tag `monolith-final`. Use the README, the code and the Compose files of that tag to run it. [Switch-over](DESIGN.md#switch-over) says how to do that without losing its queue.

## Security / trust model

The service is unauthenticated and intended for a trusted LAN only ([D5](DESIGN.md#d5)). Do not expose it to the public internet. Any client that can reach it will be able to start downloads, and paid transcriptions with Azure.

## Dev Container (recommended)

Open the repository in VS Code and reopen it in the Dev Container (`.devcontainer/`).

**The image.**

- The container's `app` service builds the Dockerfile's `dev` target (`.devcontainer/docker-compose.devcontainer.yaml`).
- That target installs the locked runtime dependencies, the `dev` dependencies and the editable project into the venv at `/opt/venv`. The venv is first on `PATH`.
- If `PYPI_PROXY` is set, every PyPI package is fetched through it.
- The image is Ubuntu 26.04 with its distro Python 3.14. It also contains uv, git, curl, the GitHub CLI (`gh`) and the standalone Compose CLI (`docker-compose`).
- The service's `runtime` target keeps only Python and the venv. There, the project is installed as a regular package.
- The build fails if `uv.lock` no longer matches `pyproject.toml`.

**The creation hook.** The hook installs no Python packages. It does these steps:

1. It checks offline that `uv.lock` still matches `pyproject.toml`, and it fails if they differ. It never rewrites the lock.
2. It creates the state directories of the agent CLIs on the `dev_persist` volume, so sign-ins, settings and history survive rebuilds on this machine.
3. It runs `.devcontainer/setup-github-ssh.sh`, which fetches GitHub's SSH host keys over HTTPS from `api.github.com/meta` and writes them to `~/.ssh/known_hosts`.
4. It makes `ubuntu` the owner of `/workspaces` itself, but of nothing below it, so that reviewer worktrees can be created beside the project.
5. It installs the agent CLIs with their native installers.

Sign in with `codex login` before you use the direct CLI review, and with `gh auth login` before an agent opens a pull request. [The review skill](.agents/skills/adversarial-review/SKILL.md#reviewer-session) owns the dispatch.

**Git over SSH** ([D55](DESIGN.md#d55)).

- The container mounts your `~/.gitconfig` read-only. It mounts no SSH keys.
- Git over SSH uses the SSH agent that VS Code forwards from the host.
- Load your key into the host's agent, for example with `ssh-add`, before you open the container. Then check with `ssh-add -l` inside it.

**Storage.**

- The container needs no `.env` file. No address of a real service from `.env` reaches it.
- The development-only volume `dev_assets` hides the folder `assets/`, which is the default media library of the old system.
- It has a `dev_db` volume for a development database, and a `dev_persist` volume at `/home/ubuntu/persist`. `docker compose down -v` in its project deletes both, with any sibling checkout that you keep under `/home/ubuntu/persist`.
- Its Compose project is `youtube-whisperer-dev`. It publishes no port, so it can run beside the coordinator and the old system.

**The first rebuild after the old system.** The project keeps its name, so `dev_persist` carries over. The old development containers, such as the workers and Redis, are no longer part of the project. Docker leaves them behind as orphans, and you can remove these containers by hand.

## Running the service

Set the addresses in your shell or in a git-ignored `.env` file, and start the service on the host:

```sh
docker compose build
docker compose up -d
```

- The interactive API documentation at `http://<host>:8002/docs` is the user interface. It describes every field.
- Compose passes only the variables of the table below into the container. If `.env` still holds settings of the old system, they do not reach it.
- The Compose project is `youtube-whisperer-coordinator`. A command in this folder therefore never touches the containers or the Redis volume of the old system.
- The build fetches shared helpers from GitHub at `docker-build-common` tag `v1.3.0`. [The design](DESIGN.md#build-helpers-come-from-a-shared-repository) explains why.

### Using it

Submit a video, or a file that is already on the share:

```sh
curl http://<host>:8002/jobs -H 'Content-Type: application/json' -d '[
  {"url": "https://youtu.be/dQw4w9WgXcQ", "language": "en-US", "transcriber": "mac"},
  {"path": "clip.mp4", "language": "zh-CN", "transcriber": "azure"}
]'
```

- Each entry gets its own answer: the new job, or the reason why it was refused.
- `GET /jobs/{id}` shows the state, and what the job waits for.
- **When the MP4 and its SRT are both on the share, you can move them.** An MP4 alone means that the job still runs or has failed.
- `DELETE /jobs/{id}` cancels a job until a transcriber has it. After that, `DELETE /jobs/{id}?give_up=true` ends it on the coordinator's side only. The machine can still finish it, and Azure can still charge for it.
- `GET /failures` lists what failed. To try again, submit the entry again, with another transcriber if you like. The failure disappears when the new job succeeds.
- If a job fails with "Result unknown", look at the share first. The transcription can have finished, and with Azure it can have cost money.
- `GET /health` answers 200 as long as the coordinator itself works. It lists each service as up, paused, unhealthy or down.

### Stopping and failures of the process

- `docker compose stop` lets open requests to the services finish for up to 5 seconds. The next start continues every job.
- If the database fails, no job can move. `/health` then answers 503, and the process ends after 60 seconds, so that Docker starts it again.

### Running components directly

```sh
COORDINATOR_COLLECTOR_URL=http://<host>:8000 COORDINATOR_DATABASE=/path/to/coordinator.sqlite3 \
python3 -m youtube_whisperer
```

- A direct launch reads exported variables, not `.env`.
- An invalid setting ends the process with status 2 and a message that names the variable.
- The coordinator that is started from the dev container MUST NOT use the address of a real service, unless the user authorizes that run ([AGENTS.md](AGENTS.md#safety)).

### Local install

The package needs Python 3.14. Install [uv](https://docs.astral.sh/uv/), then create `.venv` with the locked dependencies and the editable project:

```sh
uv sync --locked
source .venv/bin/activate
```

## Configuration

The service reads its settings from the environment when it starts. An empty variable counts as unset.

| Variable | Default | Purpose |
| --- | --- | --- |
| `COORDINATOR_COLLECTOR_URL` | required | The address of the collector, such as `http://192.0.2.1:8000`. |
| `COORDINATOR_MAC_URL` | unset | The address of the Mac transcriber. |
| `COORDINATOR_CUDA_URL` | unset | The address of the CUDA transcriber. |
| `COORDINATOR_AZURE_URL` | unset | The address of the Azure transcriber. |
| `COORDINATOR_DATABASE` | `/var/lib/youtube-whisperer/coordinator.sqlite3` | The SQLite file. Compose sets it, on the `coordinator_db` volume. |
| `COORDINATOR_HOST`, `COORDINATOR_PORT` | `0.0.0.0`, `8000` | Where the server listens inside the container. Compose does not pass these through. |

- An address holds a scheme, a host and an optional port, and nothing else.
- A transcriber without an address is not available.
- Inside the container, `localhost` is the container itself. Use an address of the host, also for a service on the same machine.

Compose also reads these **interpolation** variables from your shell or `.env`:

| Variable | Default | Purpose |
| --- | --- | --- |
| `COORDINATOR_HOST_PORT` | `8002` | The host port that the service publishes on. |
| `APT_PROXY` | empty (none) | Optional apt caching proxy used during the image build. |
| `PYPI_PROXY` | empty (none) | Optional PyPI proxy for every PyPI package that the image installs. `scripts/update-dependencies.sh` still resolves against PyPI. |
| `BUILD_COMMON_CONTEXT` | pinned Git URL (`docker-build-common.git#v1.3.0`) | Shared build-helper source. A local clone avoids fetching that context. |

## Updating dependencies

`pyproject.toml` declares the dependencies, and `uv.lock` pins the full resolution. The [Python guide](.agents/languages/python.md#updating-dependencies) describes `scripts/update-dependencies.sh`, which refreshes the lock and applies it to the container's venv.

- The script resolves directly against PyPI, because a lock that is resolved through the mirror would record the mirror's URLs.
- After an update, review the `uv.lock` diff, run the gates, and commit `pyproject.toml` and `uv.lock` together.
- Rebuild the image to deploy the new lock.

## Testing

For non-trivial code, test or configuration changes, run the gates before the commit. [WORKFLOW.md](WORKFLOW.md#validation-and-review) owns when they are required:

```sh
scripts/run-gates.sh
```

The script runs these gates in order, and stops at the first failure:

1. `.agents/tools/sync.py --check` checks that the synced workflow files match their release.
2. `.agents/tools/check_docs.py` checks the Markdown links and the style rules of [STYLE.md](STYLE.md). The documents that `agent-workflow.json` lists are checked on changed lines only.
3. `ruff check .` lints the project. The synced tools under `.agents/` are linted in agent-workflow-common instead.
4. `mypy youtube_whisperer` type-checks the package. Tests are outside the mypy gate ([D1](DESIGN.md#d1)).
5. `.agents/tools/check_coverage.py` runs pytest and requires 90% statement and branch coverage for every measured file and the project. It refuses a Python version that differs from `.python-version`.

- [.agents/README.md](.agents/README.md) describes the shared tools, and [agent-workflow.json](agent-workflow.json) configures them. The shared workflow is installed from release tags of [agent-workflow-common](https://github.com/liboyin/agent-workflow-common), as [Conform to the release](.agents/README.md#conform-to-the-release) describes.
- Tests run in random order. Reproduce an ordering failure with the printed `--randomly-seed=<seed>`.
- For focused checks, use `pytest --no-cov <paths>`. The option avoids the coverage failure that a partial selection causes.
- The tests of the Compose files run `docker-compose config`, which needs no Docker daemon.
- `tests/test_end_to_end.py` runs the coordinator's real process between fakes of the services, over loopback HTTP. No test contacts a real service.
- [tests/README.md](tests/README.md) owns how tests are written.

## Operational Notes

- Run exactly one coordinator.
- `docker compose down -v` deletes the job records.
- `scripts/extract_subtitle_text.sh` prints the text of an SRT file without its indexes, timing lines and blank lines.
- `scripts/ls_mp4_without_srt.sh` lists the videos in a folder that have no subtitles beside them.
