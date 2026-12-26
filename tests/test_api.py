"""Tests for the application skeleton (DESIGN "Coordinator API")."""

from fastapi.testclient import TestClient

import youtube_whisperer.api as testee
from youtube_whisperer.config import Settings


def test_the_application_serves_its_api_document():
    """The skeleton starts, keeps its settings and publishes a document that has no endpoint yet."""
    settings = Settings(collector_url='http://collector.invalid')
    app = testee.create_app(settings)
    assert app.state.settings is settings
    with TestClient(app) as client:
        document = client.get('/openapi.json').json()
    assert document['info']['title'] == 'youtube-whisperer'
    assert document['paths'] == {}
