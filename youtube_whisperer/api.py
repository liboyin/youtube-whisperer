"""The coordinator's FastAPI application (DESIGN "Coordinator API").

The endpoints, the job store and the workflow loop are added by the tasks T11 to T14. Until then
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
