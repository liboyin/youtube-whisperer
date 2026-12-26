"""Run the coordinator as a real process for a test, and talk to its API."""

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import network_guard

import youtube_whisperer

WAIT_SECONDS = 20.0
QUICK = str(Path(__file__).with_name('quick_coordinator.py'))


def wait_until(condition, description):
    """Wait for something that another process brings about, and fail after a bound."""
    deadline = time.monotonic() + WAIT_SECONDS
    while not (result := condition()):
        assert time.monotonic() < deadline, f'timed out waiting for {description}'
        time.sleep(0.01)
    return result


class CoordinatorProcess:
    """A coordinator on test-owned storage, which a test can start, end and start again.

    Args:
        directory: Holds the database and the log.
        arguments: What Python runs.
        addresses: The settings that name the services, such as `COORDINATOR_MAC_URL`.
    """

    def __init__(self, directory, arguments, **addresses):
        """Reserve a port. Nothing runs before `start`."""
        self.directory, self.arguments, self.addresses = directory, arguments, addresses
        self.database, self.log = directory / 'jobs.sqlite3', directory / 'log'
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = sock.getsockname()[1]
        self.process = None

    def start(self):
        """Start the process, and wait until it answers."""
        with open(self.log, 'a') as log:
            self.process = subprocess.Popen(
                [sys.executable, *self.arguments], cwd=self.directory, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                env={
                    'PATH': os.environ['PATH'], 'HOME': str(self.directory), 'TMPDIR': str(self.directory),
                    'LC_ALL': 'C.UTF-8', 'PYTHONPATH': str(Path(youtube_whisperer.__file__).parents[1]),
                    'COORDINATOR_DATABASE': str(self.database), 'COORDINATOR_HOST': '127.0.0.1',
                    'COORDINATOR_PORT': str(self.port), **self.addresses,
                },
            )
        wait_until(lambda: self.request('GET', '/health'), f'the coordinator: {self.log}')

    def request(self, method, path, body=None):
        """Return the JSON of an answer, also of an error, or None if the process does not answer."""
        data = None if body is None else json.dumps(body).encode()
        call = urllib.request.Request(
            f'http://127.0.0.1:{self.port}{path}', data, {'Content-Type': 'application/json'}, method=method,
        )
        try:
            with urllib.request.urlopen(call, timeout=5) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                return json.load(error)
        except (urllib.error.URLError, ConnectionError):
            return None

    def submit(self, *entries):
        """Submit entries that must all be accepted, and return the IDs of their jobs."""
        results = self.request('POST', '/jobs', list(entries))
        assert all(result['accepted'] for result in results), results
        return [result['job']['id'] for result in results]

    def job(self, job_id):
        """Return a job."""
        return self.request('GET', f'/jobs/{job_id}')

    def wait_for(self, job_id, state):
        """Wait until a job has a state, and return the job."""
        return wait_until(
            lambda: (job := self.job(job_id)) and job.get('state') == state and job, f'the job to be {state}',
        )

    def terminate(self):
        """Ask the process to end."""
        self.process.send_signal(signal.SIGTERM)

    def kill(self):
        """End the process at once, as a crash does, and require that it never tried to reach beyond loopback."""
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(WAIT_SECONDS)
        # The code under test may swallow the guard's error, so the log decides.
        refused = [line for line in self.log.read_text().splitlines() if network_guard.MARKER in line]
        assert not refused, refused
