"""Run the coordinator: ``python3 -m youtube_whisperer`` (DESIGN "Deployment of the coordinator").

One uvicorn process serves the API and runs the workflow loop, so there must never be several
server processes. The settings come from the environment (``config.Settings``).
"""

import contextlib
import logging
import os
import sys
from collections.abc import Mapping

import uvicorn

from youtube_whisperer.api import Coordinator, create_app
from youtube_whisperer.config import Settings, SettingsError

__all__ = ['cli', 'main']

# How long uvicorn lets open requests finish after SIGTERM before it cancels them.
REQUEST_SHUTDOWN_SECONDS = 5


def main(environ: Mapping[str, str]) -> None:
    """Read the settings, configure logging, and serve until stopped.

    Raises:
        config.SettingsError: If a setting is missing or invalid.
    """
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    settings = Settings.from_environ(environ)
    # uvicorn first waits for open connections, and only then ends the application's lifespan. No job may be
    # sent in between, because it can cost money. So the loop reads the flag that the signal sets at once.
    app = create_app(
        settings, lambda settings: Coordinator(settings, stop_requested=lambda: server.should_exit),
    )
    server = uvicorn.Server(uvicorn.Config(
        # workers=1 overrides an inherited WEB_CONCURRENCY. There must be exactly one workflow loop.
        app, host=settings.host, port=settings.port, workers=1,
        timeout_graceful_shutdown=REQUEST_SHUTDOWN_SECONDS, log_config=None,
    ))
    with contextlib.suppress(KeyboardInterrupt):  # uvicorn repeats Ctrl+C after its complete shutdown
        server.run()


def cli() -> None:
    """Run the service with the process environment, and exit with status 2 on an invalid setting."""
    try:
        main(os.environ)
    except SettingsError as error:
        print(f'youtube-whisperer: {error}', file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == '__main__':
    cli()
