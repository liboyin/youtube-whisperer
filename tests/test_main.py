"""Tests for the entry point ``python3 -m youtube_whisperer``."""

import os
import runpy
import sys
from unittest.mock import patch

import pytest

import youtube_whisperer.__main__ as testee
from youtube_whisperer.config import SettingsError

ENVIRON = {
    'COORDINATOR_COLLECTOR_URL': 'http://collector.invalid',
    'COORDINATOR_HOST': '127.0.0.1',
    'COORDINATOR_PORT': '9123',
}


@pytest.fixture(autouse=True)
def no_inherited_settings(monkeypatch):
    """Remove every setting that the shell exports, so that only a test's own settings count."""
    for name in [name for name in os.environ if name.startswith('COORDINATOR_')]:
        monkeypatch.delenv(name)


def test_main_serves_one_process_at_the_configured_address():
    """The entry point builds the application from the settings and runs a single uvicorn server."""
    with patch.object(testee.uvicorn, 'run') as run, patch.object(testee.logging, 'basicConfig'):
        testee.main(ENVIRON)
    [app], options = run.call_args
    assert app.state.settings.collector_url == 'http://collector.invalid'
    assert (options['host'], options['port'], options['workers']) == ('127.0.0.1', 9123, 1)
    assert options['timeout_graceful_shutdown'] == testee.REQUEST_SHUTDOWN_SECONDS


def test_main_does_not_serve_with_invalid_settings():
    """A missing setting stops the service before it opens a port."""
    with patch.object(testee.uvicorn, 'run') as run, patch.object(testee.logging, 'basicConfig'), \
            pytest.raises(SettingsError):
        testee.main({})
    run.assert_not_called()


def test_the_command_exits_with_a_short_message_on_invalid_settings(capsys):
    """An operator sees the variable to fix, and no traceback."""
    with patch.object(testee.uvicorn, 'run') as run, patch.object(testee.logging, 'basicConfig'), \
            pytest.raises(SystemExit) as stopped:
        testee.cli()
    assert stopped.value.code == 2
    assert capsys.readouterr().err == (
        'youtube-whisperer: COORDINATOR_COLLECTOR_URL must hold the address of the collector\n'
    )
    run.assert_not_called()


def test_running_the_package_serves(monkeypatch):
    """``python3 -m youtube_whisperer`` serves with the process environment."""
    for name, value in ENVIRON.items():
        monkeypatch.setenv(name, value)
    # A fresh execution, as `python3 -m` performs; the imported module is restored afterwards.
    monkeypatch.delitem(sys.modules, 'youtube_whisperer.__main__')
    with patch.object(testee.uvicorn, 'run') as run, patch.object(testee.logging, 'basicConfig'):
        runpy.run_module('youtube_whisperer', run_name='__main__')
    run.assert_called_once()
