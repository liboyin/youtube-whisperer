# Two targets: `runtime` is what every Compose service runs, and `dev` adds the locked dev
# group for the dev container (selected in .devcontainer/docker-compose.devcontainer.yaml).
# Every PyPI package, dev tools included, is installed here through PYPI_PROXY when it is
# set, so creating the dev container needs no PyPI access.
FROM nvidia/cuda:12.6.3-cudnn-runtime-ubuntu24.04 AS runtime

ARG APT_PROXY
ARG PYPI_PROXY

# The application runs from a uv-managed venv built from the distro's python3; uv never
# downloads an interpreter. The venv lives outside the project directory because the dev
# container bind-mounts the workspace over it, which would hide an in-project .venv.
# UV_PROJECT_ENVIRONMENT points the dev container's `uv sync` (scripts/update-dependencies.sh) at the
# same venv.
ENV DEBIAN_FRONTEND=noninteractive \
    NVIDIA_DRIVER_CAPABILITIES=all \
    PYTHONFAULTHANDLER=1 \
    PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH

# Install OS packages and pinned Python dependencies first, so editing source does not
# invalidate these layers and force a full dependency reinstall on every rebuild.
#
# The apt/uv steps use the shared build helpers, supplied as the named build context
# `build_common` and pinned in docker-compose.cpu.yaml. They are bind-mounted rather than
# copied: they are build-time only, so nothing is left behind in the image. A build that
# bypasses compose must supply the context itself, otherwise BuildKit looks for an image
# by that name on Docker Hub:
#   docker buildx build --target runtime --build-context build_common=<git-url-or-local-clone> .
#
# git fetches the pathlib-extensions git dependency.
RUN --mount=type=bind,from=build_common,target=/build-common \
    /build-common/apt_install.sh curl ffmpeg git python3 unzip

# Deno is yt-dlp's JavaScript runtime (`js_runtimes` in youtube_whisperer/downloaders/).
RUN export DENO_INSTALL=/usr/local && curl -fsSL https://deno.land/install.sh | sh

# uv stays in the image because the dev container runs it (`uv sync`, `uv lock`). The tag
# names the version; the digest makes the pin immutable.
COPY --from=ghcr.io/astral-sh/uv:0.13.7@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490 /uv /usr/local/bin/uv

# The venv and the project directory belong to the runtime user from the start, so the dev
# container's `uv sync` (scripts/update-dependencies.sh) can update the venv without a recursive
# chown, which would copy the whole venv into another layer.
RUN install -d -o ubuntu -g ubuntu /opt/venv /workspaces/youtube-whisperer
USER ubuntu
WORKDIR /workspaces/youtube-whisperer

COPY --chown=ubuntu pyproject.toml uv.lock .python-version ./
RUN --mount=type=bind,from=build_common,target=/build-common \
    /build-common/uv_install.sh /opt/venv --no-emit-project

# Copy the rest of the source and install the project itself in editable mode.
COPY --chown=ubuntu . .
RUN --mount=type=bind,from=build_common,target=/build-common \
    /build-common/uv_install.sh /opt/venv

# Mount points of the media library and the model cache, created by the runtime user. Docker
# initializes a new named volume from the image's directory, ownership included, so the
# runtime user can write there; without these directories a new volume, such as the dev
# container's dev_assets and dev_models, would belong to root. The build context excludes
# assets/, so the COPY above does not create it. These are the last runtime steps, so a change
# here does not invalidate the dependency layers.
RUN install -d /workspaces/youtube-whisperer/assets /home/ubuntu/.whisper

FROM runtime AS dev

# Build args are scoped to the stage that declares them.
ARG PYPI_PROXY

# The GitHub CLI, which the release procedure of agent-workflow-common runs (draft pull requests
# and scripts/release_check.py). It comes from GitHub's official apt repository, as
# https://github.com/cli/cli/blob/trunk/docs/install_linux.md describes. The build fails unless
# the keyring's primary keys are exactly the two fingerprints that the guide publishes. An apt pin
# takes gh only from cli.github.com: Ubuntu's universe has an older gh, and without the pin a
# failed fetch of GitHub's index, which apt only warns about, would install that one. gh is in
# the dev image only, and holds no login: `gh auth login` runs in the container.
USER root
ARG APT_PROXY
RUN --mount=type=bind,from=build_common,target=/build-common \
    keyring=/etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && install -d -m 755 /etc/apt/keyrings /etc/apt/sources.list.d \
    && curl -fsSL -o "$keyring" https://cli.github.com/packages/githubcli-archive-keyring.gpg \
    && chmod go+r "$keyring" \
    && GNUPGHOME="$(mktemp -d)" \
    && export GNUPGHOME \
    && test "$(gpg --show-keys --with-colons "$keyring" \
        | awk -F: '$1 == "pub" { primary = 1; next } $1 == "fpr" && primary { print $10; primary = 0 }' \
        | sort | tr '\n' ' ')" \
        = "2C6106201985B60E6C7AC87323F3D4EA75716059 7F38BBB59D064DBCB3D84D725612B36462313325 " \
    && rm -rf "$GNUPGHOME" \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=$keyring] https://cli.github.com/packages stable main" \
        > /etc/apt/sources.list.d/github-cli.list \
    && printf 'Package: gh\nPin: origin cli.github.com\nPin-Priority: 1001\n\nPackage: gh\nPin: release o=Ubuntu\nPin-Priority: -1\n' \
        > /etc/apt/preferences.d/github-cli \
    && /build-common/apt_install.sh gh
USER ubuntu

# Mount point of the dev container's dev_persist volume (Claude Code and Codex state),
# created by the runtime user so a new volume initializes writable for it.
RUN install -d /home/ubuntu/persist

# uv pip sync makes the venv match the export exactly, so this keeps the runtime packages and
# the editable project and only adds the dev group.
RUN --mount=type=bind,from=build_common,target=/build-common \
    /build-common/uv_install.sh /opt/venv --group dev
