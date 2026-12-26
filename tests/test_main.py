"""Tests for the entry point ``python3 -m youtube_whisperer``, also as a real process with a fake transcriber."""

import contextlib
import json
import os
import runpy
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch

import pytest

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


WAIT_SECONDS = 20.0


def wait_until(condition, description):
    """Wait for something that another process brings about, and fail after a bound."""
    deadline = time.monotonic() + WAIT_SECONDS
    while not (result := condition()):
        assert time.monotonic() < deadline, f'timed out waiting for {description}'
        time.sleep(0.01)
    return result


class Transcriber:
    """A fake Mac transcriber that counts submissions, and that can hold its answer back."""

    def __init__(self):
        """Answer at once."""
        self.jobs, self.received, self.release = [], threading.Event(), threading.Event()
        self.checked, self.healthy = threading.Event(), threading.Event()
        self.release.set()
        self.healthy.set()

    def handler(self):
        """Return the request handler of this transcriber."""
        fake = self

        class Handler(BaseHTTPRequestHandler):
            """Answer as media-transcriber does."""

            def reply(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == '/health':
                    fake.checked.set()
                    fake.healthy.wait(WAIT_SECONDS)
                    self.reply(200, {
                        'healthy': True, 'database': {'ok': True}, 'staging': {'ok': True, 'paused': False},
                        'engines': [{'name': 'mlx-whisper'}],
                    })
                elif self.path == '/jobs':
                    self.reply(200, {'jobs': fake.jobs})
                else:
                    self.reply(200, next(job for job in fake.jobs if self.path == f'/jobs/{job["id"]}'))

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                job = {
                    'id': f't{len(fake.jobs)}', 'state': 'running', 'outcome': None, 'srt_path': None, 'failure': None,
                    'path': body['path'], 'submission_id': body['submission_id'],
                }
                fake.jobs.append(job)
                fake.received.set()
                fake.release.wait(WAIT_SECONDS)
                with contextlib.suppress(OSError):  # the coordinator can have been killed meanwhile
                    self.reply(202, job)

            def log_message(self, format, *args):
                """Keep request logs out of the test's streams."""

        return Handler


@pytest.fixture
def transcriber(loopback_server):
    """Provide a fake transcriber with its address, whose open requests end with the test."""
    fake = Transcriber()
    fake.url = loopback_server(fake.handler())
    yield fake
    fake.release.set()
    fake.healthy.set()


@pytest.fixture
def start(tmp_path, transcriber):
    """Provide a function that starts a coordinator process. Teardown kills and reaps each one."""
    processes = []
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]

    def request(method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        call = urllib.request.Request(
            f'http://127.0.0.1:{port}{path}', data, {'Content-Type': 'application/json'}, method=method,
        )
        try:
            with urllib.request.urlopen(call, timeout=5) as response:
                return json.load(response)
        except urllib.error.URLError:
            return None

    def run():
        with open(tmp_path / 'log', 'a') as log:
            process = subprocess.Popen(
                [sys.executable, '-m', 'youtube_whisperer'], cwd=tmp_path,
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                env={
                    'PATH': os.environ['PATH'], 'HOME': str(tmp_path), 'TMPDIR': str(tmp_path), 'LC_ALL': 'C.UTF-8',
                    'PYTHONPATH': str(Path(testee.__file__).parents[1]),
                    'COORDINATOR_COLLECTOR_URL': 'http://127.0.0.1:1', 'COORDINATOR_MAC_URL': transcriber.url,
                    'COORDINATOR_DATABASE': str(tmp_path / 'jobs.sqlite3'), 'COORDINATOR_HOST': '127.0.0.1',
                    'COORDINATOR_PORT': str(port),
                },
            )
        processes.append(process)
        wait_until(lambda: request('GET', '/health'), 'the coordinator to answer')
        return process, request

    run.port = port
    yield run
    for process in processes:
        if process.poll() is None:
            process.kill()
        process.wait(WAIT_SECONDS)


FILE = {'path': 'a.mp4', 'language': 'en-US', 'transcriber': 'mac'}


def test_a_killed_process_continues_without_a_second_transcription(start, transcriber):
    """The process dies after the transcriber has the job and before the answer. The next one finds it by its label."""
    transcriber.release.clear()
    process, request = start()
    [result] = request('POST', '/jobs', [FILE])
    job_id = result['job']['id']
    assert transcriber.received.wait(WAIT_SECONDS)
    process.kill()
    process.wait(WAIT_SECONDS)
    transcriber.release.set()
    _, request = start()
    transcriber.jobs[0] |= {'state': 'done', 'outcome': 'transcribed', 'srt_path': 'a.srt'}
    job = wait_until(
        lambda: (shown := request('GET', f'/jobs/{job_id}')) and shown['state'] == 'done' and shown, 'the job to end',
    )
    assert (job['srt_path'], job['srt_origin']) == ('a.srt', 'transcribed')
    assert len(transcriber.jobs) == 1


def test_sigterm_lets_an_open_submission_finish(start, transcriber, tmp_path):
    """The answer is saved before the process ends, so the next start needs no search. Then the exit is clean."""
    transcriber.release.clear()
    process, request = start()
    [result] = request('POST', '/jobs', [FILE])
    assert transcriber.received.wait(WAIT_SECONDS)
    started = time.monotonic()
    process.send_signal(signal.SIGTERM)
    time.sleep(0.3)  # the shutdown must be under way, and nothing outside the process shows that
    assert process.poll() is None
    transcriber.release.set()
    # uvicorn ends itself with the signal that it got, after a complete shutdown.
    assert process.wait(WAIT_SECONDS) in (0, -signal.SIGTERM)
    assert time.monotonic() - started < 10  # below Docker's stop grace of 20 s
    with Store(tmp_path / 'jobs.sqlite3', time.time) as store:
        assert store.get(result['job']['id']).transcriber_job_id == 't0'


def test_no_job_is_sent_after_sigterm_while_a_connection_is_open(start, transcriber):
    """The server waits for the connection before it ends the application. A paid job must not start in that time."""
    transcriber.healthy.clear()
    process, request = start()
    assert transcriber.checked.wait(WAIT_SECONDS)  # the round is under way, and sends the job after the answer
    [result] = request('POST', '/jobs', [FILE])
    assert result['accepted']
    with socket.create_connection(('127.0.0.1', start.port), WAIT_SECONDS) as unfinished:
        unfinished.sendall(b'POST /jobs HTTP/1.1\r\nHost: x\r\nContent-Length: 9\r\n\r\n[')
        assert request('GET', '/health')
        process.send_signal(signal.SIGTERM)
        time.sleep(0.5)  # the shutdown must be under way, and nothing outside the process shows that
        transcriber.healthy.set()
        time.sleep(0.5)  # only time can show that nothing is sent
        assert process.poll() is None  # the connection still holds the shutdown back
    process.wait(WAIT_SECONDS)
    assert transcriber.jobs == []
