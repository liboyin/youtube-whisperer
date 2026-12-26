# Stages: `base` holds what the coordinator needs at run time; `build` adds uv and builds the
# locked venv; `runtime` is what the Compose service runs, `base` plus that venv; and `dev`
# continues from `build` with the locked dev group and an editable project for the dev
# container (selected in .devcontainer/docker-compose.devcontainer.yaml). Every PyPI package,
# dev tools included, is installed here through PYPI_PROXY when it is set, so creating the dev
# container needs no PyPI access. This follows youtube-collector's build design. Ubuntu
# 26.04's distro python3 is Python 3.14. Base images are pinned by tag for readability and by
# digest so the pin is immutable.
FROM ubuntu:26.04@sha256:6a06111c3b0a8600feadb270aec771dc239bf407b25625f93f44ab00e11f4d3c AS base

ARG APT_PROXY

# The application runs from a uv-managed venv built from the distro's python3; uv never
# downloads an interpreter. The venv lives outside the project directory because the dev
# container bind-mounts the workspace over it, which would hide an in-project .venv.
# UV_PROJECT_ENVIRONMENT points the dev container's `uv sync` (scripts/update-dependencies.sh)
# at the same venv. It applies to every project, so unset it and VIRTUAL_ENV before running uv
# in another checkout, such as a sibling repository; otherwise uv re-syncs /opt/venv to that
# project's dependencies.
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONFAULTHANDLER=1 \
    PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH

# The apt/uv steps use the shared build helpers, supplied as the named build context
# `build_common` and pinned in docker-compose.yaml. They are bind-mounted rather than copied:
# they are build-time only, so nothing is left behind in the image. A build that bypasses
# compose must supply the context itself, otherwise BuildKit looks for an image by that name
# on Docker Hub:
#   docker buildx build --target runtime --build-context build_common=<git-url-or-local-clone> .
#
# Plain Ubuntu has no CA certificates, and the helper skips recommended packages, so
# ca-certificates is listed explicitly: without it every HTTPS request, at build and at run
# time, fails verification.
RUN --mount=type=bind,from=build_common,target=/build-common \
    /build-common/apt_install.sh ca-certificates python3

# The venv and the project directory belong to the runtime user from the start, so the dev
# container's `uv sync` (scripts/update-dependencies.sh) can update the venv without a recursive
# chown, which would copy the whole venv into another layer. The database directory is the mount
# point of a named volume; Docker initializes a new volume from the image's directory, ownership
# included, so the runtime user can write there.
RUN install -d -o ubuntu -g ubuntu /opt/venv /workspaces/youtube-whisperer /var/lib/youtube-whisperer
WORKDIR /workspaces/youtube-whisperer

FROM base AS build

ARG PYPI_PROXY

# uv stays in `dev` because the dev container runs it (`uv sync`, `uv lock`). The tag names
# the version; the digest makes the pin immutable.
COPY --from=ghcr.io/astral-sh/uv:0.13.7@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490 /uv /usr/local/bin/uv

USER ubuntu

# Install pinned Python dependencies before copying the source, so editing source does not
# invalidate this layer and force a full dependency reinstall on every rebuild. The helper
# exports the lock with --frozen, which never checks it against pyproject.toml, so check that
# first: a stale lock fails the build instead of installing outdated pins. --offline keeps the
# check off the network; an up-to-date lock is confirmed from the files alone.
COPY --chown=ubuntu pyproject.toml uv.lock .python-version ./
RUN UV_NO_CACHE=1 uv lock --check --offline
RUN --mount=type=bind,from=build_common,target=/build-common \
    /build-common/uv_install.sh /opt/venv --no-emit-project

# Copy the rest of the source and install the project itself. `runtime` copies this venv, so
# the project is installed as a regular package rather than in editable mode: the service
# image then needs neither the source tree nor uv.
COPY --chown=ubuntu . .
RUN --mount=type=bind,from=build_common,target=/build-common \
    /build-common/uv_install.sh /opt/venv --no-editable

FROM base AS runtime

# Same path and interpreter as in `build`, so the copied venv works unchanged. Root owns it in
# this stage: the service only reads it.
COPY --from=build /opt/venv /opt/venv
USER ubuntu

FROM build AS dev

# Build args are scoped to the stage that declares them.
ARG APT_PROXY
ARG PYPI_PROXY

# git is what the review tools and their tests run. curl runs the native CLI installers and
# fetches GitHub's SSH host keys in .devcontainer/postCreateCommand.sh. curl and gpg are also
# what gh_install.sh needs.
USER root
RUN --mount=type=bind,from=build_common,target=/build-common \
    /build-common/apt_install.sh curl git gpg

# The GitHub CLI, which the release procedure of agent-workflow-common runs (draft pull requests
# and scripts/release_check.py). The shared gh_install.sh takes it from GitHub's official apt
# repository: it checks the keyring's fingerprints and pins gh to cli.github.com, so Ubuntu's
# older gh never installs in its place. gh is in the dev image only, and holds no login:
# `gh auth login` runs in the container.
RUN --mount=type=bind,from=build_common,target=/build-common \
    /build-common/gh_install.sh

# The standalone Compose CLI, so that tests can render the Compose files without a daemon.
COPY --from=docker/compose-bin:v5.8.1@sha256:37ba7d58d1177e10aa5a1bd0053aab6b8c4e09f20f24f5f27b5684bd430164cb /docker-compose /usr/local/bin/docker-compose
USER ubuntu

# Mount point of the dev container's dev_persist volume (agent CLI state and sibling checkouts),
# created by the runtime user so a new volume initializes writable for it.
RUN install -d /home/ubuntu/persist

# uv pip sync makes the venv match the export exactly, so this keeps the runtime packages,
# adds the dev group, and replaces the regular project install with an editable one, which
# the dev container's workspace bind mount needs.
RUN --mount=type=bind,from=build_common,target=/build-common \
    /build-common/uv_install.sh /opt/venv --group dev
