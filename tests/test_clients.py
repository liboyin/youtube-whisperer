"""Tests for the service clients, against loopback servers that answer as the services do.

Only a real connection shows what a lost answer looks like, so no test patches the HTTP library.
"""

import asyncio
import contextlib
import json
import socket
import struct
import time
from http.server import BaseHTTPRequestHandler

import pytest

import youtube_whisperer.clients as testee
from youtube_whisperer.config import Transcriber
from youtube_whisperer.store import Captions, SrtOrigin
from youtube_whisperer.submission import Language

VIDEO = 'dQw4w9WgXcQ'
MEDIA = f'{VIDEO} - Title.mp4'
SRT = f'{VIDEO} - Title.srt'
LABEL = '0c0f7b1e-6d0a-4f53-9a51-3f2f8f6c9d27'
DEADLINE = 10.0
"""Far above what a loopback answer needs, so that a busy machine does not fail an ordinary test."""

SHORT = 0.3
"""The deadline of the tests in which the service never answers, which therefore last this long."""


class Service:
    """A scripted service: one answer for every request, and a record of the requests."""

    def __init__(self):
        """Answer with an empty object until a test sets something else."""
        self.status, self.body, self.headers, self.behave = 200, {}, {}, None
        self.requests = []

    def answer(self, body, status=200, **headers):
        """Set the answer. A string is sent as it is, and anything else as JSON."""
        self.body, self.status, self.headers = body, status, headers


@pytest.fixture
def service(loopback_server):
    """Provide a scripted service with its address in ``url``."""
    scripted = Service()

    class Handler(BaseHTTPRequestHandler):
        """Record each request, and then answer or misbehave as scripted."""

        def handle_any(self):
            length = int(self.headers.get('Content-Length') or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            scripted.requests.append((self.command, self.path, body))
            if scripted.behave is not None:
                scripted.behave(self)
                return
            raw = (scripted.body if isinstance(scripted.body, str) else json.dumps(scripted.body)).encode()
            self.send_response(scripted.status)
            for name, value in scripted.headers.items():
                self.send_header(name, value)
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = handle_any

        def log_message(self, format, *args):
            """Keep request logs out of the test's streams."""

    scripted.url = loopback_server(Handler)
    return scripted


def drop(handler):
    """Close the connection without an answer, after the request has arrived."""
    handler.close_connection = True


def reset(handler):
    """Reset the connection after the request has arrived."""
    handler.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
    handler.connection.close()
    handler.close_connection = True


def cut(handler):
    """Accept the job, and lose the end of the answer."""
    handler.wfile.write(b'HTTP/1.1 202 Accepted\r\nContent-Length: 500\r\n\r\n{"id": "j1"')
    handler.close_connection = True


def stall(handler):
    """Never answer, and return only when the client has gone."""
    with contextlib.suppress(OSError):
        handler.connection.recv(1)
    handler.close_connection = True


def trickle(handler):
    """Send an endless answer byte by byte, so that no read timeout ever ends it."""
    with contextlib.suppress(OSError):  # the client goes at its deadline
        handler.wfile.write(b'HTTP/1.1 202 Accepted\r\nContent-Length: 5000\r\n\r\n')
        for _ in range(5000):
            handler.wfile.write(b' ')
            time.sleep(SHORT / 20)
    handler.close_connection = True


LOST = [drop, reset, cut, stall, trickle]


def deadline_for(target):
    """Return the deadline that fits a target, which is a service or an address."""
    return SHORT if getattr(target, 'behave', None) in (stall, trickle) else DEADLINE


def collect(service_or_url, call, *args, **kwargs):
    """Call one method of a collector client and close the client."""
    async def run():
        url = getattr(service_or_url, 'url', service_or_url)
        async with testee.CollectorClient(url, deadline=deadline_for(service_or_url)) as client:
            return await getattr(client, call)(*args, **kwargs)
    return asyncio.run(run())


def transcribe(service_or_url, call, *args, name=Transcriber.AZURE):
    """Call one method of a transcriber client and close the client."""
    async def run():
        url = getattr(service_or_url, 'url', service_or_url)
        async with testee.TranscriberClient(name, url, deadline=deadline_for(service_or_url)) as client:
            return await getattr(client, call)(*args)
    return asyncio.run(run())


def closed_port():
    """Return an address of this machine where nothing listens."""
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return f'http://127.0.0.1:{sock.getsockname()[1]}'


def item(state='done', media=('downloaded', MEDIA), captions=('downloaded', SRT, {'code': 'en', 'kind': 'manual'})):
    """Return an item as the collector shows it."""
    shown = {'id': 'i1', 'video_id': VIDEO, 'state': state, 'title': 'Title',
             'media': {'outcome': media[0], 'path': media[1]}}
    if captions is not None:
        shown['captions'] = {'outcome': captions[0], 'path': captions[1], 'track': captions[2]}
    return shown


def download(items=None, state='finished', failures=(), kind='videos-with-captions', **fields):
    """Return a job as the collector shows it."""
    return {
        'id': 'c1', 'kind': kind, 'target': {'type': 'video', 'id': VIDEO}, 'state': state, 'languages': ['en'],
        'items': [item()] if items is None else items,
        'failures': [{'category': category, 'message': message, 'phase': 'media'} for category, message in failures],
        **fields,
    }


def transcription(state='queued', **fields):
    """Return a job as the transcriber shows it."""
    return {'id': 't1', 'submission_id': LABEL, 'path': MEDIA, 'state': state, 'outcome': None, 'srt_path': None,
            'failure': None, **fields}


def submit_download(service):
    """Submit the usual video."""
    return collect(service, 'submit', VIDEO, Language.EN_US, ignore_captions=False)


def submit_transcription(service):
    """Submit the usual media file."""
    return transcribe(service, 'submit', MEDIA, Language.ZH_CN, LABEL)


SUBMISSIONS = pytest.mark.parametrize(
    'submit', [submit_download, submit_transcription], ids=['collector', 'transcriber'],
)


# Submissions


@SUBMISSIONS
def test_a_failed_connection_is_the_only_proof_that_nothing_arrived(submit):
    """Nothing listens at the address, so the job can still be cancelled or sent later."""
    result = submit(closed_port())
    assert isinstance(result, testee.NotReceived) and 'ConnectError' in result.reason


@SUBMISSIONS
@pytest.mark.parametrize('behave', LOST)
def test_a_lost_answer_is_unclear(service, submit, behave):
    """The request has arrived, so the service can have the job. It must never look as if it were not received."""
    service.behave = behave
    started = time.monotonic()
    result = submit(service)
    assert isinstance(result, testee.Unclear) and result.reason
    assert len(service.requests) == 1  # the client itself never repeats a submission
    # Only the deadline can end the endless answer. The bound is far below the 15 s of the read timeout.
    assert time.monotonic() - started < 5


@SUBMISSIONS
def test_a_read_timeout_of_the_library_is_unclear_too(service, submit, monkeypatch):
    """In normal use, the read timeout ends the wait for a silent service, long before the deadline does."""
    monkeypatch.setattr(testee, 'READ_SECONDS', SHORT)
    monkeypatch.setitem(globals(), 'SHORT', DEADLINE)  # so that the deadline cannot be what ends the request
    service.behave = stall
    result = submit(service)
    assert isinstance(result, testee.Unclear) and 'ReadTimeout' in result.reason


@SUBMISSIONS
@pytest.mark.parametrize(('status', 'body', 'expected'), [
    (500, '', testee.Unclear), (503, '{"detail": "busy"}', testee.Unclear), (202, 'not json', testee.Unclear),
    (202, '{}', testee.Unclear), (202, '[]', testee.Unclear), (200, '', testee.Unclear),
    (404, '{"detail": "Not Found"}', testee.Unexpected), (409, '{}', testee.Unexpected), (400, '', testee.Unexpected),
])
def test_other_answers_to_a_submission(service, submit, status, body, expected):
    """A server error can follow a saved job, and so can a success that nobody can read."""
    service.answer(body, status)
    assert isinstance(submit(service), expected)


@SUBMISSIONS
def test_a_redirect_is_not_followed(service, submit):
    """A service never redirects, so the request must not reach another address."""
    service.answer('', 307, Location=f'{service.url}/elsewhere')
    assert isinstance(submit(service), testee.Unexpected)
    assert len(service.requests) == 1


@SUBMISSIONS
def test_a_proxy_of_the_environment_is_not_used(service, submit, monkeypatch):
    """The services are on the LAN, and a proxy would see or lose the requests."""
    monkeypatch.setenv('HTTP_PROXY', closed_port())
    monkeypatch.setenv('ALL_PROXY', closed_port())
    service.answer('{"detail": "no"}', 422)
    assert submit(service) == testee.Refused('no')


@SUBMISSIONS
@pytest.mark.parametrize(('body', 'reason'), [
    ('{"detail": "Unknown profile"}', 'Unknown profile'),
    ('{"detail": [{"msg": "bad path", "loc": ["body", "path"]}, {"msg": "bad tag"}]}', 'bad path; bad tag'),
    ('{"detail": []}', 'without a reason'), ('{"detail": 5}', 'without a reason'), ('oops', 'without a reason'),
])
def test_a_refusal_keeps_its_reason(service, submit, body, reason):
    """The user sees why the service does not take the job."""
    service.answer(body, 422)
    result = submit(service)
    assert isinstance(result, testee.Refused) and reason in result.reason


def test_a_long_reason_is_cut(service):
    """The reason is stored and shown, so its length has a bound."""
    service.answer({'detail': 'x' * 5000}, 422)
    assert len(submit_download(service).reason) == 1000


@pytest.mark.parametrize(('language', 'ignore', 'path', 'languages'), [
    (Language.EN_US, False, '/jobs/videos-with-captions', ['en-US', 'en']),
    (Language.ZH_CN, False, '/jobs/videos-with-captions', ['zh-CN', 'zh-Hans', 'zh']),
    (Language.ZH_CN, True, '/jobs/videos', None),
])
def test_the_collector_gets_the_video_and_the_caption_candidates(service, language, ignore, path, languages):
    """Ignoring captions uses the endpoint that never fetches them."""
    service.answer(download(state='queued', items=[item('queued', (None, None), None)],
                            kind=path.rsplit('/', 1)[-1]), 202)
    assert collect(service, 'submit', VIDEO, language, ignore_captions=ignore) == testee.Accepted('c1')
    expected = {'url': f'https://www.youtube.com/watch?v={VIDEO}'}
    if languages is not None:
        expected['languages'] = languages
    assert service.requests == [('POST', path, expected)]


def test_the_transcriber_gets_the_label_and_no_profile(service):
    """The deployment's default profile applies, and the label finds the job again."""
    service.answer(transcription(), 202)
    assert submit_transcription(service) == testee.Accepted('t1')
    assert service.requests == [
        ('POST', '/jobs', {'path': MEDIA, 'language': 'zh-CN', 'submission_id': LABEL}),
    ]


@pytest.mark.parametrize(('fields', 'expected'), [
    ({'submission_id': None}, testee.Unclear), ({'submission_id': 'other'}, testee.Unclear),
    ({'path': 'other.mp4'}, testee.Unexpected), ({'id': '../jobs'}, testee.Unclear), ({'id': ''}, testee.Unclear),
])
def test_a_transcriber_that_accepts_something_else(service, fields, expected):
    """Without the right label nobody knows which job runs, so the coordinator must search."""
    service.answer(transcription(**fields), 202)
    assert isinstance(submit_transcription(service), expected)


@pytest.mark.parametrize('fields', [
    {'target': {'type': 'video', 'id': 'aaaaaaaaaaa'}}, {'target': {'type': 'playlist', 'id': VIDEO}},
    {'kind': 'videos'},
])
def test_a_collector_that_accepts_something_else(service, fields):
    """A job for another video, or of another kind, is not the one that was asked for."""
    service.answer(download(**fields), 202)
    assert isinstance(submit_download(service), testee.Unexpected)


# Reads


def read_download(service, ignore=False):
    """Read the usual job of the collector."""
    return collect(service, 'read', 'c1', VIDEO, ignore_captions=ignore)


def read_transcription(service):
    """Read the usual job of the transcriber."""
    return transcribe(service, 'read', 't1', MEDIA)


READS = pytest.mark.parametrize('read', [
    read_download, read_transcription, lambda service: collect(service, 'unfinished', VIDEO),
    lambda service: transcribe(service, 'find', MEDIA, LABEL),
], ids=['collector', 'transcriber', 'collector-list', 'transcriber-list'])


@READS
@pytest.mark.parametrize('behave', LOST)
def test_a_read_without_an_answer_says_nothing_about_the_job(service, read, behave):
    """The job can still run, so the coordinator keeps what it knows."""
    service.behave = behave
    assert isinstance(read(service), testee.Unavailable)


@READS
def test_an_unreachable_service_and_a_server_error_are_unavailable(service, read):
    """Neither proves that a job is gone."""
    assert isinstance(read(closed_port()), testee.Unavailable)
    service.answer('', 500)
    assert isinstance(read(service), testee.Unavailable)


@READS
@pytest.mark.parametrize(('status', 'body'), [
    (200, '{}'), (200, 'not json'), (200, 'null'), (404, '{"detail": "Not Found"}'), (404, 'gone'), (302, ''),
    (401, '{}'),
])
def test_an_answer_that_breaks_the_contract_is_unexpected(service, read, status, body):
    """A 404 of a wrong address in particular never looks like an unknown job, nor like an empty list."""
    service.answer(body, status)
    assert isinstance(read(service), testee.Unexpected)


@pytest.mark.parametrize(('read', 'job_id'), [(read_download, 'c1'), (read_transcription, 't1')])
def test_only_the_services_own_404_is_an_unknown_job(service, read, job_id):
    """The text names the job that was asked for."""
    service.answer({'detail': f'Unknown job {job_id}'}, 404)
    assert read(service) == testee.UnknownJob()
    service.answer({'detail': 'Unknown job other'}, 404)
    assert isinstance(read(service), testee.Unexpected)


@pytest.mark.parametrize('state', ['queued', 'expanding', 'running'])
def test_an_unfinished_download_is_running(service, state):
    """The outcomes of an unfinished job are not known yet."""
    service.answer(download([item('running', (None, None), (None, None, None))], state))
    assert read_download(service) == testee.Running()


@pytest.mark.parametrize(('captions', 'failures', 'expected'), [
    (('downloaded', SRT, {'code': 'en-GB', 'kind': 'generated'}), (),
     Captions(SrtOrigin.DOWNLOADED, SRT, 'en-GB', 'generated')),
    (('existing', f'{VIDEO} - Old title.srt', None), (), Captions(SrtOrigin.EXISTING, f'{VIDEO} - Old title.srt')),
    (('unavailable', None, None), (), Captions()),
    (('error', None, None), [('blocked', 'too many requests')], Captions(error='blocked: too many requests')),
    (('error', None, None), (), Captions(error='The caption service failed. The details are no longer available')),
])
def test_a_successful_download_reports_its_captions(service, captions, failures, expected):
    """Captions that failed at YouTube keep their reason, and the video goes on to a transcriber."""
    service.answer(download([item(captions=captions)], failures=failures))
    assert read_download(service) == testee.Downloaded(MEDIA, expected)


def test_a_download_that_ignores_captions(service):
    """The collector shows no captions for this kind of job."""
    service.answer(download([item(media=('existing', MEDIA), captions=None)], kind='videos'))
    assert read_download(service, ignore=True) == testee.Downloaded(MEDIA, Captions())


@pytest.mark.parametrize(('media', 'captions'), [
    (('failed', None), ('downloaded', SRT, None)), (('failed', None), ('existing', SRT, None)),
    (('downloaded', MEDIA), ('failed', None, None)), ((None, None), (None, None, None)),
])
def test_a_failed_item_fails_whatever_its_files(service, media, captions):
    """The collector publishes the SRT before the MP4, so a failed item can have good captions."""
    service.answer(download([item('failed', media, captions)], failures=[('filesystem', 'disk'), ('network', 'late')]))
    assert read_download(service) == testee.Failed('filesystem: disk; network: late')


def test_a_failure_without_its_record_still_has_a_reason(service):
    """Someone can clear the failure at the service before the coordinator reads the job."""
    service.answer(download([item('failed', ('failed', None), (None, None, None))]))
    assert 'no longer available' in read_download(service).reason
    service.answer(transcription('failed'))
    assert 'no longer available' in read_transcription(service).reason


@pytest.mark.parametrize('job', [
    download([]), download([item(), item()]), download([{**item(), 'video_id': 'aaaaaaaaaaa'}]),
    download([item('running')]), download([item(media=(None, None))]), download([item(media=('failed', None))]),
    download([item(media=('downloaded', None))]), download([item(media=('downloaded', '../x.mp4'))]),
    download([item(media=('downloaded', SRT))]), download([item(media=('downloaded', 'aaaaaaaaaaa - Title.mp4'))]),
    download([item(captions=('downloaded', 'aaaaaaaaaaa - Title.srt', None))]),
    download([item(captions=('existing', MEDIA, None))]),
    download([item(media=('existing', f'{VIDEO} - a\\b.mp4'))]),
    download([item(captions=None)]),
    download([item(captions=('downloaded', None, None))]), download([item(captions=(None, None, None))]),
    download([item(captions=('failed', None, None))]), download(id='c2'), download(kind='videos'),
], ids=['no-item', 'two-items', 'other-video', 'unfinished-item', 'no-media-outcome', 'failed-media', 'no-media-path',
        'path-outside', 'srt-as-media', 'media-of-another-video', 'srt-of-another-video', 'media-as-srt', 'backslash',
        'no-captions', 'no-srt-path', 'no-caption-outcome', 'failed-captions',
        'other-job', 'other-kind'])
def test_a_finished_download_that_makes_no_sense_is_unexpected(service, job):
    """The coordinator reports no success that it cannot explain."""
    service.answer(job)
    assert isinstance(read_download(service), testee.Unexpected)


@pytest.mark.parametrize(('job', 'expected'), [
    (transcription('queued'), testee.Running()), (transcription('running'), testee.Running()),
    (transcription('done', outcome='transcribed', srt_path=SRT), testee.Transcribed(SRT, SrtOrigin.TRANSCRIBED)),
    (transcription('done', outcome='existing', srt_path=SRT), testee.Transcribed(SRT, SrtOrigin.EXISTING)),
    (transcription('failed', failure={'category': 'empty', 'message': 'no speech found', 'phase': 'transcription'}),
     testee.Failed('empty: no speech found')),
])
def test_reading_a_transcription(service, job, expected):
    """Each state of the transcriber has its own result."""
    service.answer(job)
    assert read_transcription(service) == expected


@pytest.mark.parametrize('job', [
    transcription('done', outcome='transcribed'), transcription('done', srt_path=SRT),
    transcription('done', outcome='transcribed', srt_path='unrelated.srt'), transcription(path='other.mp4'),
    transcription(id='t2'), transcription('lost'),
], ids=['no-srt', 'no-outcome', 'other-srt', 'other-file', 'other-job', 'unknown-state'])
def test_a_transcription_that_makes_no_sense_is_unexpected(service, job):
    """A finished job without its SRT is no success."""
    service.answer(job)
    assert isinstance(read_transcription(service), testee.Unexpected)


# Lists


def test_find_returns_the_job_with_the_label(service):
    """Other jobs for the same file do not count, because the user can have sent them directly."""
    def find():
        return transcribe(service, 'find', MEDIA, LABEL)

    others = [transcription(id='t7', submission_id=None), transcription(id='t8', submission_id='other')]
    service.answer({'jobs': others})
    assert find() == testee.NotFound()
    service.answer({'jobs': []})
    assert find() == testee.NotFound()
    service.answer({'jobs': [*others, transcription('failed')]})
    assert find() == testee.Accepted('t1')
    service.answer({'jobs': [transcription(path='other.mp4')]})
    assert isinstance(find(), testee.Unexpected)
    assert {request[:2] for request in service.requests} == {('GET', '/jobs')}


@pytest.mark.parametrize(('job', 'expected'), [
    (download(state='queued'), testee.Running()), (download(state='running', kind='videos'), testee.Running()),
    (download(), testee.Ended()),
    (download(state='running', target={'type': 'video', 'id': 'aaaaaaaaaaa'}), testee.Ended()),
    (download(state='running', target={'type': 'playlist', 'id': VIDEO}), testee.Ended()),
])
def test_unfinished_looks_for_any_job_of_the_video(service, job, expected):
    """Any kind of job for the video can still publish a file."""
    service.answer({'jobs': [download(id='c0'), job]})
    assert collect(service, 'unfinished', VIDEO) == expected


# Health


def report(healthy=True, paused=False, database=True, staging=True, **fields):
    """Return the parts of a health report that both services share."""
    return {
        'healthy': healthy, 'database': {'ok': database, 'error': None}, 'staging': {'ok': staging, 'paused': paused},
        **fields,
    }


@pytest.mark.parametrize(('body', 'status', 'state', 'reason'), [
    (report(), 200, 'up', None),
    (report(False, paused=True, staging=False), 503, 'paused', 'marker'),
    (report(False, database=False), 503, 'unhealthy', 'database'),
    (report(False, staging=False), 503, 'unhealthy', 'staging share'),
    (report(False), 503, 'unhealthy', 'worker or its engine'),
    (report(), 503, 'unhealthy', 'contradict'), (report(False), 200, 'unhealthy', 'contradict'),
    ({}, 200, 'unhealthy', 'cannot be read'), ('', 503, 'unhealthy', 'cannot be read'),
    ({}, 404, 'unhealthy', 'status 404'),
])
def test_health_names_the_state_and_the_reason(service, body, status, state, reason):
    """A service that answers is never `down`, and its 503 explains the problem."""
    service.answer(body, status)
    health = collect(service, 'health')
    assert health.state == state
    assert health.reason is None if reason is None else reason in health.reason


def test_health_of_a_silent_service_is_down(service):
    """The transport error is the reason."""
    assert collect(closed_port(), 'health').state is testee.HealthState.DOWN
    service.behave = stall
    health = transcribe(service, 'health')
    assert (health.state, health.right_engine) == (testee.HealthState.DOWN, False)


def test_health_passes_the_warnings_of_the_collector_on(service):
    """The field is optional, because the collector does not send it yet."""
    service.answer(report(warnings=['The login has expired.']))
    assert collect(service, 'health').warnings == ('The login has expired.',)
    service.answer(report())
    assert collect(service, 'health').warnings == ()


@pytest.mark.parametrize(('name', 'engine'), [
    (Transcriber.MAC, 'mlx-whisper'), (Transcriber.CUDA, 'faster-whisper'), (Transcriber.AZURE, 'azure-speech'),
])
def test_a_transcriber_is_up_only_with_its_own_engine(service, name, engine):
    """A wrong address would otherwise start a paid job, or none."""
    service.answer(report(engines=[{'name': engine, 'version': '1', 'accelerator_available': True}]))
    health = transcribe(service, 'health', name=name)
    assert (health.state, health.right_engine) == (testee.HealthState.UP, True)
    for other in set(testee.ENGINES) - {name}:
        health = transcribe(service, 'health', name=other)
        assert (health.state, health.right_engine) == (testee.HealthState.UNHEALTHY, False)
        assert engine in health.reason


@pytest.mark.parametrize('engines', [[], ['azure-speech', 'mlx-whisper']])
def test_no_engine_and_a_second_engine_are_wrong(service, engines):
    """The default profile could belong to the other engine."""
    service.answer(report(engines=[{'name': engine} for engine in engines]))
    assert transcribe(service, 'health').state is testee.HealthState.UNHEALTHY


def test_a_paused_transcriber_still_shows_the_right_engine(service):
    """A search for a lost job needs the right service, but not a healthy one."""
    service.answer(report(False, paused=True, engines=[{'name': 'azure-speech'}]), 503)
    health = transcribe(service, 'health')
    assert (health.state, health.right_engine) == (testee.HealthState.PAUSED, True)


def test_the_connect_timeout_is_shorter_than_the_deadline():
    """A machine that is asleep must end in the connect timeout, which proves that nothing arrived."""
    assert testee.CONNECT_SECONDS < testee.DEADLINE_SECONDS
