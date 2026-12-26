"""The coordinator's FastAPI application (DESIGN "Coordinator API").

The task T14 adds the endpoints and starts the workflow loop. Until then
the application only publishes its title and an empty API document.
"""

from fastapi import FastAPI

from youtube_whisperer.config import Settings

__all__ = ['create_app']


def create_app(settings: Settings) -> FastAPI:
    """Build the application for one set of settings, which it keeps in ``app.state.settings``."""
    app = FastAPI(
        title='youtube-whisperer',
        description='Coordinate video downloads and transcriptions across separate services.',
    )
    app.state.settings = settings
    return app
