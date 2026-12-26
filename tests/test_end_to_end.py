"""End-to-end tests: the coordinator's real process between fakes of the services, over real HTTP.

Each scenario starts at the API, as the user does, and ends with what the user can read there. The fakes count what
costs money, and each test ends with the rules that hold in every scenario.
"""

from pathlib import Path
from unittest.mock import patch

import pytest
from coordinator_process import QUICK, CoordinatorProcess, wait_until
from fake_services import Failure, FakeCollector, FakeTranscriber, Video

VIDEO = 'dQw4w9WgXcQ'
URL = f'https://youtu.be/{VIDEO}'
MEDIA, SRT = f'{VIDEO} - Title.mp4', f'{VIDEO} - Title.srt'
ENGINES = {'mac': 'mlx-whisper', 'cuda': 'faster-whisper', 'azure': 'azure-speech'}


class World:
    """The coordinator, the services and the share."""

    def __init__(self, directory, serve):
        """Start the fakes. The coordinator starts with `coordinator.start`."""
        self.share = set()
        self.collector = FakeCollector(self.share)
        self.transcribers = {name: FakeTranscriber(self.share, engine) for name, engine in ENGINES.items()}
        self.coordinator = CoordinatorProcess(
            directory, [QUICK], COORDINATOR_COLLECTOR_URL=serve(self.collector.handler()),
            **{f'COORDINATOR_{name.upper()}_URL': serve(fake.handler()) for name, fake in self.transcribers.items()},
        )
        self.given_up = False

    def video(self, transcriber='mac', **fields):
        """Return an entry for the video."""
        return {'url': URL, 'language': 'zh-CN', 'transcriber': transcriber, **fields}

    def file(self, path, transcriber='mac'):
        """Put a media file on the share, and return an entry for it."""
        self.share.add(path)
        return {'path': path, 'language': 'en-US', 'transcriber': transcriber}

    def rounds(self, service, count=3):
        """Wait until a service was checked several times more, so that anything due has happened."""
        for _ in range(count):
            service.health_asked.clear()
            assert service.health_asked.wait(20), 'the coordinator stopped checking the service'

    def check_rules(self):
        """Require what must hold in every scenario."""
        for name, fake in self.transcribers.items():
            labels = [body['submission_id'] for body in fake.submissions]
            assert len(set(labels)) == len(labels), f'{name} got a transcription twice'
            assert self.given_up or fake.most_unfinished <= 1, f'{name} had two unfinished jobs'


@pytest.fixture
def world(tmp_path, loopback_server):
    """Provide running services and a running coordinator. Teardown kills it, and then checks the rules."""
    made = World(tmp_path, loopback_server)
    try:
        made.coordinator.start()
        yield made
    finally:
        for fake in (made.collector, *made.transcribers.values()):
            fake.open_gates()
        made.coordinator.kill()
    made.check_rules()


# The ordinary way


@pytest.mark.parametrize('kind', ['manual', 'generated'])
def test_a_video_with_captions_costs_no_transcription(world, kind):
    """Both kinds of captions count. The user sees which track was used."""
    world.collector.videos[VIDEO] = Video(captions='downloaded', kind=kind)
    [job_id] = world.coordinator.submit(world.video('azure'))
    job = world.coordinator.wait_for(job_id, 'done')
    assert (job['media_path'], job['srt_path'], job['srt_origin']) == (MEDIA, SRT, 'downloaded')
    assert job['captions'] == {'track': 'zh', 'kind': kind, 'error': None}
    assert [body['languages'] for body in world.collector.submissions] == [['zh-CN', 'zh-Hans', 'zh']]
    assert not any(fake.submissions for fake in world.transcribers.values())


@pytest.mark.parametrize(('captions', 'error'), [('unavailable', None), ('error', 'Too Many Requests')])
def test_a_video_without_captions_goes_to_the_transcriber_that_it_names(world, captions, error):
    """No other transcriber gets it. An error of the caption service stays visible, because Azure costs money."""
    world.collector.videos[VIDEO] = Video(captions=captions)
    [job_id] = world.coordinator.submit(world.video('azure'))
    job = world.coordinator.wait_for(job_id, 'done')
    assert (job['srt_path'], job['srt_origin']) == (SRT, 'transcribed')
    assert (error is None and job['captions']['error'] is None) or error in job['captions']['error']
    assert world.transcribers['azure'].runs == [MEDIA]
    assert [body['language'] for body in world.transcribers['azure'].submissions] == ['zh-CN']
    assert not world.transcribers['mac'].submissions and not world.transcribers['cuda'].submissions


def test_ignoring_the_captions_transcribes_a_video_that_has_them(world):
    """The collector is not asked for captions at all."""
    world.collector.videos[VIDEO] = Video(captions='downloaded')
    [job_id] = world.coordinator.submit(world.video(ignore_captions=True))
    assert world.coordinator.wait_for(job_id, 'done')['srt_origin'] == 'transcribed'
    assert 'languages' not in world.collector.submissions[0]


def test_a_file_is_transcribed_without_the_collector(world):
    """An SRT that is there already ends the job without a run of the engine."""
    world.share.add('old.srt')
    new, old = world.coordinator.submit(world.file('new.mp4'), world.file('old.mp4'))
    assert world.coordinator.wait_for(new, 'done')['srt_origin'] == 'transcribed'
    assert world.coordinator.wait_for(old, 'done')['srt_origin'] == 'existing'
    assert world.transcribers['mac'].runs == ['new.mp4']
    assert world.collector.submissions == []


# Outages


def test_a_job_waits_for_a_transcriber_that_is_away(world):
    """The other machine goes on, and the job is never moved to it. The user sees what the job waits for."""
    world.transcribers['cuda'].away = True
    waiting, other = world.coordinator.submit(world.file('a.mp4', 'cuda'), world.file('b.mp4', 'mac'))
    world.coordinator.wait_for(other, 'done')
    job = world.coordinator.job(waiting)
    assert (job['state'], job['waiting_for']['service']) == ('ready', 'cuda') and 'down' in job['waiting_for']['reason']
    world.transcribers['cuda'].away = False
    world.coordinator.wait_for(waiting, 'done')
    assert (world.transcribers['cuda'].runs, world.transcribers['mac'].runs) == (['a.mp4'], ['b.mp4'])


def test_a_transcriber_that_goes_away_during_a_job_keeps_it(world):
    """The coordinator waits for the machine and sends nothing again. The next job waits too."""
    mac = world.transcribers['mac']
    mac.busy = True
    first, second = world.coordinator.submit(world.file('a.mp4'), world.file('b.mp4'))
    assert mac.received.wait(20)
    mac.away = True
    wait_until(lambda: world.coordinator.request('GET', '/health')['services']['mac']['state'] == 'down', 'the outage')
    assert [world.coordinator.job(job_id)['state'] for job_id in (first, second)] == ['transcribing', 'ready']
    mac.away = mac.busy = False
    world.coordinator.wait_for(first, 'done')
    world.coordinator.wait_for(second, 'done')
    assert mac.runs == ['a.mp4', 'b.mp4']


@pytest.mark.parametrize('service', ['collector', 'mac'])
def test_a_paused_service_gets_no_new_job(world, service):
    """The service answers, but does not see the share."""
    fake = world.collector if service == 'collector' else world.transcribers['mac']
    fake.paused = True
    [job_id] = world.coordinator.submit(world.video() if service == 'collector' else world.file('a.mp4'))
    world.rounds(fake)
    assert fake.submissions == []
    assert 'paused' in world.coordinator.job(job_id)['waiting_for']['reason']
    fake.paused = False
    world.coordinator.wait_for(job_id, 'done')


def test_a_wrong_address_gets_no_job(world):
    """Another engine answers at the address, which could be the one that costs money."""
    mac = world.transcribers['mac']
    mac.engine = 'azure-speech'
    [job_id] = world.coordinator.submit(world.file('a.mp4'))
    world.rounds(mac)
    assert (mac.submissions, world.coordinator.job(job_id)['state']) == ([], 'ready')


# Failures


@pytest.mark.parametrize(('step', 'reason'), [('download', '403'), ('publication', 'No space left')])
def test_a_failed_download_is_not_transcribed(world, step, reason):
    """The SRT is published before the MP4. If only the MP4 fails, the captions alone would look like a success."""
    world.collector.videos[VIDEO] = Video(captions='downloaded', fails=step)
    [job_id] = world.coordinator.submit(world.video())
    job = world.coordinator.wait_for(job_id, 'failed')
    assert reason in job['error'] and (SRT in world.share) is (step == 'publication')
    assert (job['srt_path'], job['media_path']) == (None, None)
    assert not any(fake.submissions for fake in world.transcribers.values())


@pytest.mark.parametrize(('failure', 'reason'), [
    (Failure(), 'ServiceTimeout'), (Failure(cleared=True), 'no longer available'),
])
def test_a_failed_transcription_is_reported_and_never_repeated(world, failure, reason):
    """Also without its record, a failed job is no success. A new submission clears the failure when it succeeds."""
    azure = world.transcribers['azure']
    azure.failures['a.mp4'] = failure
    entry = world.file('a.mp4', 'azure')
    [job_id] = world.coordinator.submit(entry)
    assert reason in world.coordinator.wait_for(job_id, 'failed')['error']
    world.rounds(azure)
    assert azure.runs == ['a.mp4']
    azure.failures.clear()
    [again] = world.coordinator.submit(entry)
    world.coordinator.wait_for(again, 'done')
    assert world.coordinator.request('GET', '/failures')['jobs'] == []


# Cancelling


def test_a_cancelled_job_is_never_sent(world):
    """It waited for a machine that comes back later."""
    mac = world.transcribers['mac']
    mac.away = True
    [job_id] = world.coordinator.submit(world.file('a.mp4'))
    assert world.coordinator.request('DELETE', f'/jobs/{job_id}')['state'] == 'cancelled'
    mac.away = False
    world.rounds(mac)
    assert mac.submissions == []


def test_a_cancelled_download_ends_without_a_transcription(world):
    """The collector finishes its job first, and keeps the video reserved until then."""
    world.collector.busy = True
    [job_id] = world.coordinator.submit(world.video())
    world.coordinator.wait_for(job_id, 'downloading')
    assert world.coordinator.request('DELETE', f'/jobs/{job_id}')['state'] == 'cancelling'
    [refused] = world.coordinator.request('POST', '/jobs', [world.video()])
    assert not refused['accepted'] and job_id in refused['reason']
    world.collector.busy = False
    world.coordinator.wait_for(job_id, 'cancelled')
    world.rounds(world.transcribers['mac'])
    assert world.transcribers['mac'].submissions == []


def test_giving_up_a_job_frees_its_transcriber(world):
    """The first job fails at once. The next one is sent, although the transcriber still has the first."""
    mac, world.given_up = world.transcribers['mac'], True
    mac.busy = True
    first, second = world.coordinator.submit(world.file('a.mp4'), world.file('b.mp4'))
    world.coordinator.wait_for(first, 'transcribing')
    assert 'only be given up' in world.coordinator.request('DELETE', f'/jobs/{first}')['detail']
    assert world.coordinator.request('DELETE', f'/jobs/{first}?give_up=true')['state'] == 'failed'
    world.coordinator.wait_for(second, 'transcribing')
    mac.busy = False
    world.coordinator.wait_for(second, 'done')
    assert world.coordinator.job(first)['state'] == 'failed'


# A killed coordinator


@pytest.mark.parametrize('lost', [False, True], ids=['found', 'lost'])
def test_a_killed_coordinator_never_pays_twice(world, lost):
    """It dies after the transcriber has the job, and before it has saved the job's ID.

    The next process finds the job by its label, although an earlier job for the same file is in the list too. If the
    transcriber has lost the job, the result is unknown, and nothing is sent again.
    """
    azure, entry = world.transcribers['azure'], world.file('a.mp4', 'azure')
    azure.failures['a.mp4'] = Failure()
    [earlier] = world.coordinator.submit(entry)
    world.coordinator.wait_for(earlier, 'failed')
    azure.failures.clear()
    azure.received.clear()
    azure.answer_gate.clear()
    [job_id] = world.coordinator.submit(entry)
    assert azure.received.wait(20)
    world.coordinator.kill()
    azure.answer_gate.set()
    if lost:
        azure.forget_last()
    world.coordinator.start()
    job = world.coordinator.wait_for(job_id, 'failed' if lost else 'done')
    world.rounds(azure)
    assert len(azure.submissions) == 2
    if lost:
        assert 'Result unknown' in job['error'] and azure.runs == ['a.mp4']
    else:
        assert (job['srt_origin'], azure.runs) == ('transcribed', ['a.mp4', 'a.mp4'])


def test_a_killed_coordinator_continues_its_download(world):
    """The collector may have the job. The coordinator waits until it has ended, and a repeat finds the files."""
    world.collector.answer_gate.clear()
    [job_id] = world.coordinator.submit(world.video())
    assert world.collector.received.wait(20)
    world.coordinator.kill()
    world.collector.answer_gate.set()
    world.collector.read()  # the job runs now
    world.collector.busy = True
    world.coordinator.start()
    world.rounds(world.collector)
    assert [job['state'] for job in world.collector.jobs] == ['running']  # and there is no repeat beside it
    world.collector.busy = False
    assert world.coordinator.wait_for(job_id, 'done')['srt_origin'] == 'transcribed'
    first, repeat = (job['items'][0]['media']['outcome'] for job in world.collector.jobs)
    assert (first, repeat) == ('downloaded', 'existing')
    assert world.transcribers['mac'].runs == [MEDIA]


# The check of the process


def test_a_refused_connection_of_the_process_fails_its_test(tmp_path):
    """The code under test can swallow the guard's error. This process does, and then ends."""
    code = (
        'import contextlib, socket, sys\n'
        f'sys.path.insert(0, {str(Path(__file__).parent)!r})\n'
        'import network_guard\n'
        'network_guard.guard_process()\n'
        'with contextlib.suppress(OSError):\n'
        "    socket.create_connection(('192.0.2.1', 9), timeout=1)\n"
    )
    made = CoordinatorProcess(tmp_path, ['-c', code])
    with patch.object(made, 'request', return_value={'healthy': True}):  # it serves nothing
        made.start()
    with pytest.raises(AssertionError, match='192.0.2.1'):
        try:
            made.process.wait(20)
        finally:
            made.kill()
