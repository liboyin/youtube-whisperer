"""Tests for the entry point ``python3 -m youtube_whisperer``, also as a real process with a fake transcriber."""

import os
import runpy
import signal
import socket
import sys
import time
from unittest.mock import patch

import pytest
from coordinator_process import WAIT_SECONDS, CoordinatorProcess
from fake_services import FakeTranscriber

import youtube_whisperer.__main__ as testee
from youtube_whisperer.config import SettingsError
from youtube_whisperer.store import Store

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
    with patch.object(testee.uvicorn, 'Server') as server, patch.object(testee.logging, 'basicConfig'):
        testee.main(ENVIRON)
    [config] = server.call_args.args
    assert config.app.state.settings.collector_url == 'http://collector.invalid'
    assert (config.host, config.port, config.workers) == ('127.0.0.1', 9123, 1)
    assert config.timeout_graceful_shutdown == testee.REQUEST_SHUTDOWN_SECONDS
    server.return_value.run.assert_called_once_with()


def test_main_does_not_serve_with_invalid_settings():
    """A missing setting stops the service before it opens a port."""
    with patch.object(testee.uvicorn, 'Server') as server, patch.object(testee.logging, 'basicConfig'), \
            pytest.raises(SettingsError):
        testee.main({})
    server.assert_not_called()


def test_the_command_exits_with_a_short_message_on_invalid_settings(capsys):
    """An operator sees the variable to fix, and no traceback."""
    with patch.object(testee.uvicorn, 'Server') as server, patch.object(testee.logging, 'basicConfig'), \
            pytest.raises(SystemExit) as stopped:
        testee.cli()
    assert stopped.value.code == 2
    assert capsys.readouterr().err == (
        'youtube-whisperer: COORDINATOR_COLLECTOR_URL must hold the address of the collector\n'
    )
    server.assert_not_called()


def test_running_the_package_serves(monkeypatch):
    """``python3 -m youtube_whisperer`` serves with the process environment."""
    for name, value in ENVIRON.items():
        monkeypatch.setenv(name, value)
    # A fresh execution, as `python3 -m` performs; the imported module is restored afterwards.
    monkeypatch.delitem(sys.modules, 'youtube_whisperer.__main__')
    with patch.object(testee.uvicorn, 'Server') as server, patch.object(testee.logging, 'basicConfig'):
        runpy.run_module('youtube_whisperer', run_name='__main__')
    server.return_value.run.assert_called_once_with()


# The process


@pytest.fixture
def transcriber():
    """Provide a fake Mac transcriber with one file on its share."""
    return FakeTranscriber({'a.mp4'}, 'mlx-whisper')


@pytest.fixture
def coordinator(tmp_path, transcriber, loopback_server):
    """Provide a coordinator that `python3 -m` starts, with production's pauses. Teardown kills it."""
    made = CoordinatorProcess(
        tmp_path, ['-m', 'youtube_whisperer'], COORDINATOR_COLLECTOR_URL='http://127.0.0.1:1',
        COORDINATOR_MAC_URL=loopback_server(transcriber.handler()),
    )
    try:
        yield made
    finally:
        made.kill()
        transcriber.open_gates()


FILE = {'path': 'a.mp4', 'language': 'en-US', 'transcriber': 'mac'}


def test_sigterm_lets_an_open_submission_finish(coordinator, transcriber):
    """The answer is saved before the process ends, so the next start needs no search. Then the exit is clean."""
    transcriber.answer_gate.clear()
    coordinator.start()
    [job_id] = coordinator.submit(FILE)
    assert transcriber.received.wait(WAIT_SECONDS)
    started = time.monotonic()
    coordinator.terminate()
    time.sleep(0.3)  # the shutdown must be under way, and nothing outside the process shows that
    assert coordinator.process.poll() is None
    transcriber.answer_gate.set()
    # uvicorn ends itself with the signal that it got, after a complete shutdown.
    assert coordinator.process.wait(WAIT_SECONDS) in (0, -signal.SIGTERM)
    assert time.monotonic() - started < 10  # below Docker's stop grace of 20 s
    with Store(coordinator.database, time.time) as store:
        assert store.get(job_id).transcriber_job_id == transcriber.jobs[0]['id']


def test_no_job_is_sent_after_sigterm_while_a_connection_is_open(coordinator, transcriber):
    """The server waits for the connection before it ends the application. A paid job must not start in that time."""
    transcriber.health_gate.clear()
    coordinator.start()
    assert transcriber.health_asked.wait(WAIT_SECONDS)  # the round is under way, and sends the job after the answer
    coordinator.submit(FILE)
    with socket.create_connection(('127.0.0.1', coordinator.port), WAIT_SECONDS) as unfinished:
        unfinished.sendall(b'POST /jobs HTTP/1.1\r\nHost: x\r\nContent-Length: 9\r\n\r\n[')
        assert coordinator.request('GET', '/health')
        coordinator.terminate()
        time.sleep(0.5)  # the shutdown must be under way, and nothing outside the process shows that
        transcriber.health_gate.set()
        time.sleep(0.5)  # only time can show that nothing is sent
        assert coordinator.process.poll() is None  # the connection still holds the shutdown back
    coordinator.process.wait(WAIT_SECONDS)
    assert transcriber.submissions == []
