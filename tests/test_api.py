"""Tests for the HTTP API (DESIGN "Coordinator API"), with services that are down unless a test starts one."""

import os
import signal
import sqlite3
import threading
import time
from contextlib import contextmanager
from functools import partial

import pytest
from fastapi.testclient import TestClient

import youtube_whisperer.api as testee
from youtube_whisperer.clients import Health, HealthState
from youtube_whisperer.config import Settings, Transcriber
from youtube_whisperer.store import Captions, JobState, SrtOrigin, Store
from youtube_whisperer.workflow import Observation

VIDEO = 'dQw4w9WgXcQ'
URL = f'https://www.youtube.com/watch?v={VIDEO}'
MEDIA = f'{VIDEO} - Title.mp4'
SRT = f'{VIDEO} - Title.srt'
NOW = 1_800_000_000.0
# Port 1 of loopback: nothing listens there, so every service is down at once and jobs stay where they are.
NOWHERE = 'http://127.0.0.1:1'


class Api:
    """A running application, with a second connection to its database for the steps that services would take."""

    def __init__(self, client, settings):
        """Open the second connection."""
        self.client = client
        self.store = Store(settings.database, lambda: NOW)

    @property
    def coordinator(self):
        """Return the running coordinator."""
        return self.client.app.state.coordinator

    def submit(self, *entries):
        """Submit entries and return the results."""
        response = self.client.post('/jobs', json=list(entries))
        assert response.status_code == 200, response.text
        return response.json()

    def accepted(self, **fields):
        """Submit one entry that must be accepted, and return its job."""
        [result] = self.submit(entry(**fields))
        assert result['accepted'] and result['reason'] is None, result
        return result['job']

    def job(self, job_id):
        """Return one job."""
        response = self.client.get(f'/jobs/{job_id}')
        assert response.status_code == 200
        return response.json()


def entry(**fields):
    """Return a valid entry for a video, or for a file if a path is given."""
    source = {} if 'path' in fields else {'url': URL}
    return {**source, 'language': 'en-US', 'transcriber': 'mac', **fields}


@contextmanager
def running(tmp_path, **options):
    """Run the application with a fixed clock on a database that the test owns."""
    settings = Settings(
        collector_url=NOWHERE, transcriber_urls={Transcriber.MAC: NOWHERE, Transcriber.AZURE: NOWHERE},
        database=tmp_path / 'coordinator.sqlite3',
    )
    coordinate = partial(testee.Coordinator, **{'clock': lambda: NOW, **options})
    with TestClient(testee.create_app(settings, coordinate)) as client:
        api = Api(client, settings)
        try:
            yield api
        finally:
            api.store.close()


@pytest.fixture
def api(tmp_path):
    """Provide a running application."""
    with running(tmp_path) as made:
        yield made


# Submitting


def test_a_submission_answers_each_entry_at_its_position(api):
    """A refused or malformed entry affects no other one, and the status is 200."""
    results = api.submit(
        entry(), entry(url='https://www.youtube.com/playlist?list=PL1'), 'no object', entry(path='a.mp4'),
        entry(transcriber='cuda', url='https://youtu.be/aaaaaaaaaaa'), entry(url=f'https://youtu.be/{VIDEO}'),
        entry(language='fr'), entry(priority=1),
    )
    assert [result['accepted'] for result in results] == [True, False, False, True, False, False, False, False]
    first = results[0]['job']['id']
    reasons = [result['reason'] for result in results]
    assert reasons[0] is None and reasons[3] is None
    for reason, part in zip(reasons[1:3] + reasons[4:], [
        'Playlists', 'entry:', 'cuda has no configured address', first, 'language:', 'priority:',
    ], strict=True):
        assert part in reason
    assert [job['id'] for job in api.client.get('/jobs').json()['jobs']] == [first, results[3]['job']['id']]


@pytest.mark.parametrize('missing', ['language', 'transcriber'])
def test_the_language_and_the_transcriber_have_no_default(api, missing):
    """The user names both for every job."""
    fields = entry()
    del fields[missing]
    [result] = api.submit(fields)
    assert not result['accepted'] and missing in result['reason']


def test_a_submission_can_consist_of_refusals_only(api):
    """The status is still 200, because each entry has its answer."""
    assert [result['accepted'] for result in api.submit(entry(url='x'), entry(path='/abs.mp4'))] == [False, False]


@pytest.mark.parametrize('body', ['[]', '{}', 'null', '"text"', '[', ''])
def test_a_body_without_entries_is_refused_as_a_whole(api, body):
    """There is nothing to answer entry by entry."""
    response = api.client.post('/jobs', content=body, headers={'Content-Type': 'application/json'})
    assert response.status_code == 422
    assert api.client.get('/jobs').json() == {'jobs': []}


# Reading


def test_a_new_job_shows_its_entry_and_what_it_waits_for(api):
    """The answer to the submission and the later reads agree."""
    job = api.accepted(url=f' https://youtu.be/{VIDEO} ', transcriber='azure', language='zh-CN', ignore_captions=True)
    assert (job['state'], job['can'], job['url']) == ('queued', 'cancel', URL)
    assert (job['language'], job['transcriber'], job['ignore_captions']) == ('zh-CN', 'azure', True)
    assert job['waiting_for']['service'] == 'collector'
    assert job['created_at'] == '2027-01-15T08:00:00Z' and job['finished_at'] is None
    shown = api.job(job['id'])
    assert {**shown, 'waiting_for': None} == {**job, 'waiting_for': None}


def test_a_job_shows_its_way_to_the_end(api):
    """The captions, the files and the origin of the SRT appear as the services report them."""
    job_id = api.accepted()['id']
    api.store.begin_download(job_id)
    api.store.download_accepted(job_id, 'c1')
    api.store.finish_download(job_id, MEDIA, Captions(error='blocked: too many requests'))
    job = api.job(job_id)
    assert (job['state'], job['can'], job['media_path'], job['srt_path']) == ('ready', 'cancel', MEDIA, None)
    assert job['captions'] == {'track': None, 'kind': None, 'error': 'blocked: too many requests'}
    assert job['waiting_for']['service'] == 'mac'
    api.store.begin_transcription(job_id)
    assert (api.job(job_id)['state'], api.job(job_id)['can']) == ('transcribing', 'give_up')
    api.store.finish_transcription(job_id, SRT, SrtOrigin.TRANSCRIBED)
    job = api.job(job_id)
    assert (job['state'], job['can'], job['srt_path'], job['srt_origin']) == ('done', None, SRT, 'transcribed')
    assert job['waiting_for'] is None and job['finished_at'] is not None


def test_a_job_with_captions_shows_the_track(api):
    """The user sees whether a person or YouTube made the captions."""
    job_id = api.accepted()['id']
    api.store.begin_download(job_id)
    api.store.finish_download(job_id, MEDIA, Captions(SrtOrigin.DOWNLOADED, SRT, 'en-GB', 'generated'))
    job = api.job(job_id)
    assert job['captions'] == {'track': 'en-GB', 'kind': 'generated', 'error': None}
    assert (job['srt_path'], job['srt_origin']) == (SRT, 'downloaded')


def test_an_unknown_job_is_404(api):
    """Reading, cancelling and giving up agree about it."""
    delete = api.client.delete
    for response in (api.client.get('/jobs/x'), delete('/jobs/x'), delete('/jobs/x?give_up=true')):
        assert (response.status_code, response.json()) == (404, {'detail': 'Unknown job x'})


# Cancelling


def test_a_waiting_job_is_cancelled_at_once(api):
    """No service has it. A second cancellation is a conflict, because the job has ended."""
    job_id = api.accepted(path='a.mp4')['id']
    response = api.client.delete(f'/jobs/{job_id}')
    assert (response.status_code, response.json()['state'], response.json()['can']) == (200, 'cancelled', None)
    assert response.json()['srt_path'] is None  # nobody has reported one
    response = api.client.delete(f'/jobs/{job_id}')
    assert response.status_code == 409 and 'already ended' in response.json()['detail']


def test_a_cancelled_download_shows_the_captions_that_still_came(api):
    """The collector has published the file, so the user may want to know it."""
    job_id = api.accepted()['id']
    api.store.begin_download(job_id)
    api.client.delete(f'/jobs/{job_id}')
    api.store.finish_download(job_id, MEDIA, Captions(SrtOrigin.DOWNLOADED, SRT, 'en', 'manual'))
    assert (api.job(job_id)['state'], api.job(job_id)['srt_path']) == ('cancelled', SRT)


def test_a_download_is_cancelling_until_it_ends(api):
    """The answer says so, and only giving up is possible then."""
    job_id = api.accepted()['id']
    api.store.begin_download(job_id)
    response = api.client.delete(f'/jobs/{job_id}')
    assert (response.status_code, response.json()['state'], response.json()['can']) == (200, 'cancelling', 'give_up')
    response = api.client.delete(f'/jobs/{job_id}')
    assert response.status_code == 409 and 'only be given up' in response.json()['detail']


def test_a_transcription_can_only_be_given_up(api):
    """A plain cancellation changes nothing, and giving up warns of what can still happen."""
    job_id = api.accepted(path='a.mp4', transcriber='azure')['id']
    api.store.begin_transcription(job_id)
    assert api.client.delete(f'/jobs/{job_id}').status_code == 409
    assert api.job(job_id)['state'] == 'transcribing'
    response = api.client.delete(f'/jobs/{job_id}', params={'give_up': True})
    assert (response.status_code, response.json()['state']) == (200, 'failed')
    assert 'Azure can still charge' in response.json()['error']


# Failures


def test_failures_are_listed_and_cleared(api):
    """Clearing returns what was deleted, and never touches a job that has not failed."""
    first, second, active = (api.accepted(path=f'{name}.mp4')['id'] for name in 'abc')
    for job_id in (first, second):
        api.store.fail(job_id, 'broken')
    assert [job['id'] for job in api.client.get('/failures').json()['jobs']] == [first, second]
    for job_id in (active, 'x'):
        response = api.client.delete(f'/failures/{job_id}')
        assert (response.status_code, response.json()) == (404, {'detail': f'Unknown failure {job_id}'})
    cleared = api.client.delete(f'/failures/{first}').json()
    assert (cleared['id'], cleared['error']) == (first, 'broken')
    assert [job['id'] for job in api.client.delete('/failures').json()['jobs']] == [second]
    assert api.client.get('/failures').json() == {'jobs': []}
    assert [job['id'] for job in api.client.get('/jobs').json()['jobs']] == [active]


# Health


def wait_for(condition):
    """Wait for the workflow loop, which runs on the application's own thread, and fail after a bound."""
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, 'timed out'
        time.sleep(0.005)


def test_services_that_are_down_leave_the_coordinator_healthy(api):
    """CUDA is off for weeks and Macs sleep. Only configured services are listed."""
    wait_for(lambda: len(api.coordinator.workflow.observations) == 3)
    response = api.client.get('/health')
    body = response.json()
    assert (response.status_code, body['healthy'], body['loop_running'], body['database']) == (
        200, True, True, {'ok': True, 'error': None})
    assert set(body['services']) == {'collector', 'mac', 'azure'}
    for service in body['services'].values():
        assert service['state'] == 'down' and 'ConnectError' in service['reason']
        assert (service['checked_at'], service['checked_seconds_ago']) == ('2027-01-15T08:00:00Z', 0.0)


def test_health_shows_what_the_loop_last_saw(api):
    """The warnings of the collector and the age of the observation reach the user."""
    wait_for(lambda: len(api.coordinator.workflow.observations) == 3)
    observations = api.coordinator.workflow.observations
    observations['collector'] = Observation(Health(HealthState.UP, warnings=('The login has expired.',)), NOW - 7)
    del observations['mac']
    services = api.client.get('/health').json()['services']
    assert services['collector'] == {
        'state': 'up', 'reason': None, 'warnings': ['The login has expired.'], 'checked_at': '2027-01-15T07:59:53Z',
        'checked_seconds_ago': 7.0,
    }
    assert services['mac'] == {
        'state': 'unknown', 'reason': None, 'warnings': [], 'checked_at': None, 'checked_seconds_ago': None,
    }


def test_a_database_that_fails_is_unhealthy(api, monkeypatch):
    """The body explains the 503."""
    def broken(self):
        raise sqlite3.OperationalError('disk full')

    monkeypatch.setattr(Store, 'check', broken)
    response = api.client.get('/health')
    assert response.status_code == 503
    assert response.json()['database'] == {'ok': False, 'error': 'disk full'} and not response.json()['healthy']


async def fail_a_round(self, name):
    """Stand in for a round that finds the database broken."""
    raise sqlite3.OperationalError('disk full')


def test_a_failed_loop_is_unhealthy_and_ends_the_process(tmp_path, monkeypatch, caplog):
    """Without the loop no job moves, so the container must start again. The API explains the state until then."""
    ended = threading.Event()
    monkeypatch.setattr(testee.Workflow, 'transcriber_round', fail_a_round)
    with running(tmp_path, end_process=ended.set, fatal_pause=0.05) as api:
        assert ended.wait(10)
        response = api.client.get('/health')
        assert (response.status_code, response.json()['loop_running']) == (503, False)
        assert api.client.get('/jobs').status_code == 200
    assert 'The workflow loop failed' in caplog.text and 'disk full' in caplog.text


def test_the_process_ends_through_uvicorns_own_shutdown(monkeypatch):
    """SIGTERM to itself closes everything in order. Docker then starts the container again."""
    sent = []
    monkeypatch.setattr(testee.os, 'kill', lambda *args: sent.append(args))
    testee._end_process()
    assert sent == [(os.getpid(), signal.SIGTERM)]


def test_shutdown_cancels_the_end_of_the_process(tmp_path, monkeypatch):
    """A shutdown during the pause must not be followed by a second one."""
    ended = threading.Event()
    monkeypatch.setattr(testee.Workflow, 'transcriber_round', fail_a_round)
    with running(tmp_path, end_process=ended.set, fatal_pause=0.2) as api:
        wait_for(lambda: not api.coordinator.loop_running)
    time.sleep(0.3)  # only time can show that nothing follows; the pause was 0.2 s
    assert not ended.is_set()


# The API document


def test_the_api_document_describes_an_entry_and_every_field(api):
    """`/docs` is the user interface, so the fields of an entry and of a job explain themselves."""
    document = api.client.get('/openapi.json').json()
    body = document['paths']['/jobs']['post']['requestBody']['content']['application/json']['schema']
    fields = body['items']['properties']
    assert set(fields) == {'url', 'path', 'language', 'transcriber', 'ignore_captions'}
    assert fields['transcriber']['enum'] == ['mac', 'cuda', 'azure']
    assert all(field.get('description') for field in fields.values())
    assert set(document['paths']) == {'/jobs', '/jobs/{job_id}', '/failures', '/failures/{job_id}', '/health'}
    schemas = document['components']['schemas']
    assert schemas['JobState']['enum'] == [state.value for state in JobState]
    undescribed = [
        f'{name}.{field}' for name, schema in schemas.items() if 'ValidationError' not in name  # FastAPI's own
        for field, shape in schema.get('properties', {}).items() if not shape.get('description')
    ]
    assert undescribed == []
    assert api.client.get('/docs').status_code == 200
