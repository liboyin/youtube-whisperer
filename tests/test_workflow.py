"""Tests for the workflow loop (DESIGN "Workflow of a job"), with scripted services and an injected clock."""

import asyncio
import logging
import sqlite3
from unittest.mock import patch

import pytest

import youtube_whisperer.workflow as testee
from youtube_whisperer import store as stores
from youtube_whisperer.clients import (
    Accepted,
    Downloaded,
    Ended,
    Failed,
    Health,
    HealthState,
    NotFound,
    NotReceived,
    Refused,
    Running,
    Transcribed,
    Unavailable,
    Unclear,
    Unexpected,
    UnknownJob,
)
from youtube_whisperer.config import Transcriber
from youtube_whisperer.store import Captions, JobState, SrtOrigin
from youtube_whisperer.submission import Entry, Language

VIDEO = 'dQw4w9WgXcQ'
MEDIA = f'{VIDEO} - Title.mp4'
SRT = f'{VIDEO} - Title.srt'
UP = Health(HealthState.UP, right_engine=True)
DOWN = Health(HealthState.DOWN, 'ConnectError: refused')
PAUSED = Health(HealthState.PAUSED, 'no marker', right_engine=True)
UNHEALTHY = Health(HealthState.UNHEALTHY, 'The database of the service fails', right_engine=True)
WRONG_ENGINE = Health(HealthState.UNHEALTHY, 'The service runs mlx-whisper instead of azure-speech')
S = JobState
MAC, CUDA, AZURE = Transcriber


class FakeService:
    """A service whose answers a test sets by the name of the call, and which records its calls.

    An answer can also be a function, which runs while the coordinator waits for the answer.
    """

    def __init__(self, **answers):
        """Start healthy."""
        self.answers = {'health': UP, **answers}
        self.calls = []

    def __getattr__(self, name):
        """Return the call of this name."""
        async def call(*args, **kwargs):
            self.calls.append((name, *args, *kwargs.values()))
            answer = self.answers[name]
            answer = answer(*args) if callable(answer) else answer
            if asyncio.iscoroutine(answer):
                answer = await answer
            if isinstance(answer, BaseException):
                raise answer
            return answer
        return call

    def named(self, name):
        """Return the calls of one kind."""
        return [call for call in self.calls if call[0] == name]


class World:
    """The coordinator between scripted services, on a database that survives a restart."""

    def __init__(self, path):
        """Prepare the services and the first process."""
        self.path, self.now = path, 1_000_000.0
        self.collector = FakeService(submit=Accepted('c1'), read=Running(), unfinished=Ended())
        self.transcribers = {
            name: FakeService(submit=Accepted(f't-{name}'), read=Running(), find=NotFound()) for name in Transcriber
        }
        stores.initialize(path)
        self.store = None
        self.restart()

    def restart(self, **options):
        """Open the database again with a new workflow, as a new process does."""
        if self.store is not None:
            self.store.close()
        self.store = stores.Store(self.path, lambda: self.now)
        self.flow = testee.Workflow(self.store, self.collector, self.transcribers, lambda: self.now, **options)

    def submit(self, transcriber=MAC, path=None, video=VIDEO, **fields):
        """Submit a video, or a file if a path is given, and return the job's ID."""
        entry = Entry(Language.ZH_CN, transcriber, video_id=None if path else video, path=path, **fields)
        [job] = self.store.submit([entry])
        assert isinstance(job, stores.Job)
        return job.id

    def job(self, job_id):
        """Return a job."""
        return self.store.get(job_id)

    def state(self, job_id):
        """Return the state of a job."""
        return self.store.get(job_id).state

    def collect(self):
        """Run one round of the collector's lane."""
        asyncio.run(self.flow.collector_round())

    def transcribe(self, name=MAC):
        """Run one round of a transcriber's lane."""
        asyncio.run(self.flow.transcriber_round(name))


@pytest.fixture
def world(tmp_path):
    """Provide the coordinator with scripted services, closed afterwards."""
    made = World(tmp_path / 'coordinator.sqlite3')
    yield made
    made.store.close()


# The ordinary way


def test_a_video_with_captions_needs_no_transcriber(world):
    """The job is done as soon as the collector has the captions."""
    job_id = world.submit(AZURE)
    world.collect()
    assert (world.state(job_id), world.job(job_id).collector_job_id) == (S.DOWNLOADING, 'c1')
    world.collect()
    assert world.state(job_id) is S.DOWNLOADING
    world.collector.answers['read'] = Downloaded(MEDIA, Captions(SrtOrigin.DOWNLOADED, SRT, 'zh-TW', 'manual'))
    world.collect()
    job = world.job(job_id)
    assert (job.state, job.srt_path, job.origin) == (S.DONE, SRT, SrtOrigin.DOWNLOADED)
    assert world.collector.named('submit') == [('submit', VIDEO, Language.ZH_CN, False)]
    world.transcribe(AZURE)
    assert world.transcribers[AZURE].named('submit') == []


@pytest.mark.parametrize('captions', [Captions(), Captions(error='blocked: too many requests')])
def test_a_video_without_captions_goes_to_its_transcriber(world, captions):
    """Missing captions and a failed caption service both lead to exactly one transcription."""
    job_id = world.submit(AZURE)
    world.collect()
    world.collector.answers['read'] = Downloaded(MEDIA, captions)
    world.collect()
    assert world.state(job_id) is S.READY
    for name in Transcriber:
        world.transcribe(name)
    job = world.job(job_id)
    assert (job.state, job.transcriber_job_id, job.captions.error) == (S.TRANSCRIBING, 't-azure', captions.error)
    assert world.transcribers[AZURE].named('submit') == [('submit', MEDIA, Language.ZH_CN, job.submission_id)]
    assert not world.transcribers[MAC].named('submit') and not world.transcribers[CUDA].named('submit')
    world.transcribers[AZURE].answers['read'] = Transcribed(SRT, SrtOrigin.TRANSCRIBED)
    world.transcribe(AZURE)
    assert (world.state(job_id), world.job(job_id).origin) == (S.DONE, SrtOrigin.TRANSCRIBED)


def test_ignoring_captions_reaches_the_collector(world):
    """The option goes with the submission and with every read."""
    world.submit(ignore_captions=True)
    world.collect()
    world.collect()
    assert world.collector.named('submit') == [('submit', VIDEO, Language.ZH_CN, True)]
    assert world.collector.named('read') == [('read', 'c1', VIDEO, True)]


def test_a_file_never_reaches_the_collector(world):
    """A file that is already on the share goes straight to its transcriber."""
    job_id = world.submit(path='a/clip.mp4')
    world.collect()
    world.transcribe()
    assert world.state(job_id) is S.TRANSCRIBING
    assert world.collector.calls == [('health',)]


# One job at a time


def test_a_transcriber_gets_the_next_job_only_after_the_first_has_ended(world):
    """Jobs go in the order of their submission, and the round that ends one sends the next."""
    first, second = world.submit(path='a.mp4'), world.submit(path='b.mp4')
    other = world.submit(CUDA, path='c.mp4')
    for _ in range(3):
        world.transcribe()
    assert (world.state(first), world.state(second)) == (S.TRANSCRIBING, S.READY)
    world.transcribe(CUDA)
    assert world.state(other) is S.TRANSCRIBING
    world.transcribers[MAC].answers['read'] = Transcribed('a.srt', SrtOrigin.TRANSCRIBED)
    world.transcribe()
    assert (world.state(first), world.state(second)) == (S.DONE, S.TRANSCRIBING)
    assert [call[1] for call in world.transcribers[MAC].named('submit')] == ['a.mp4', 'b.mp4']


@pytest.mark.parametrize('health', [DOWN, PAUSED, UNHEALTHY, WRONG_ENGINE])
def test_a_transcriber_that_is_not_up_gets_nothing(world, health):
    """The job stays ready, so the user can cancel it or name another machine."""
    job_id = world.submit(AZURE, path='a.mp4')
    world.transcribers[AZURE].answers['health'] = health
    world.transcribe(AZURE)
    assert world.state(job_id) is S.READY
    assert world.transcribers[AZURE].calls == [('health',)]
    world.transcribers[AZURE].answers['health'] = UP
    world.transcribe(AZURE)
    assert world.state(job_id) is S.TRANSCRIBING


@pytest.mark.parametrize('health', [DOWN, PAUSED, UNHEALTHY])
def test_a_collector_that_is_not_up_gets_nothing(world, health):
    """The job stays queued, so the user can still cancel it at once."""
    job_id = world.submit()
    world.collector.answers['health'] = health
    world.collect()
    assert world.state(job_id) is S.QUEUED
    assert world.collector.named('submit') == []


@pytest.mark.parametrize('health', [PAUSED, UNHEALTHY])
def test_a_job_is_followed_while_its_service_reports_a_problem(world, health):
    """A result that is already there can expire, so the coordinator keeps reading."""
    video, clip = world.submit(), world.submit(path='a.mp4')
    world.collect()
    world.transcribe()
    world.collector.answers |= {'health': health, 'read': Downloaded(MEDIA, Captions(SrtOrigin.EXISTING, SRT))}
    world.transcribers[MAC].answers |= {'health': health, 'read': Transcribed('a.srt', SrtOrigin.EXISTING)}
    world.collect()
    world.transcribe()
    assert (world.state(video), world.state(clip)) == (S.DONE, S.DONE)


def test_a_job_behind_a_wrong_address_waits(world):
    """The other service does not know the job, but that proves nothing."""
    job_id = world.submit(AZURE, path='a.mp4')
    world.transcribe(AZURE)
    world.transcribers[AZURE].answers |= {'health': WRONG_ENGINE, 'read': UnknownJob()}
    world.transcribe(AZURE)
    assert world.state(job_id) is S.TRANSCRIBING


# Failures


@pytest.mark.parametrize(('answer', 'reason'), [
    (Failed('blocked: sign in'), 'The collector failed: blocked: sign in'),
    (UnknownJob(), 'Result unknown'), (Unexpected('no item'), 'Unexpected answer of the collector: no item'),
])
def test_a_download_that_fails(world, answer, reason):
    """The reason reaches the user, and nothing is transcribed."""
    job_id = world.submit(AZURE)
    world.collect()
    world.collector.answers['read'] = answer
    world.collect()
    job = world.job(job_id)
    assert job.state is S.FAILED and job.error.startswith(reason)
    world.transcribe(AZURE)
    assert world.transcribers[AZURE].named('submit') == []


@pytest.mark.parametrize(('answer', 'reason'), [
    (Failed('empty: no speech found'), 'The transcriber mac failed: empty: no speech found'),
    (Failed('missing: gone'), 'The transcriber mac failed: missing: gone'),
    (UnknownJob(), 'Result unknown'), (Unexpected('no SRT'), 'Unexpected answer of the transcriber mac: no SRT'),
])
def test_a_transcription_that_fails(world, answer, reason):
    """An unknown job in particular is never a success, and nothing is sent again."""
    job_id = world.submit(path='a.mp4')
    world.transcribe()
    world.transcribers[MAC].answers['read'] = answer
    world.transcribe()
    world.transcribe()
    job = world.job(job_id)
    assert job.state is S.FAILED and job.error.startswith(reason)
    assert len(world.transcribers[MAC].named('submit')) == 1


@pytest.mark.parametrize('answer', [Refused('bad path'), Unexpected('status 404')])
def test_a_refused_submission_fails_the_job(world, answer):
    """The same request would be refused again."""
    video, clip = world.submit(), world.submit(path='a.mp4')
    world.collector.answers['submit'] = world.transcribers[MAC].answers['submit'] = answer
    world.collect()
    world.transcribe()
    for job_id in (video, clip):
        assert world.state(job_id) is S.FAILED and answer.reason in world.job(job_id).error


def test_a_read_without_an_answer_changes_nothing(world):
    """The service can still finish the job."""
    video, clip = world.submit(), world.submit(path='a.mp4')
    world.collect()
    world.transcribe()
    before = world.store.jobs()
    world.collector.answers['read'] = world.transcribers[MAC].answers['read'] = Unavailable('ReadTimeout')
    world.collect()
    world.transcribe()
    assert world.store.jobs() == before
    assert {job.id for job in before} == {video, clip}


# Sends that did not arrive, or may have arrived


def test_a_send_that_was_not_received_is_tried_again_later(world):
    """Nothing arrived, so the jobs wait as before and can be cancelled at once."""
    video, clip = world.submit(), world.submit(path='a.mp4')
    world.collector.answers['submit'] = world.transcribers[MAC].answers['submit'] = NotReceived('ConnectError')
    world.collect()
    world.transcribe()
    assert (world.state(video), world.state(clip)) == (S.QUEUED, S.READY)
    world.collector.answers['submit'] = Accepted('c1')
    world.transcribers[MAC].answers['submit'] = Accepted('t1')
    world.collect()
    world.transcribe()
    assert (world.state(video), world.state(clip)) == (S.DOWNLOADING, S.TRANSCRIBING)


@pytest.mark.parametrize('restart', [False, True])
def test_a_transcription_with_a_lost_answer_is_found_and_never_sent_again(world, restart):
    """The label leads to the job that runs, so Azure is paid once."""
    azure = world.transcribers[AZURE]
    azure.answers['submit'] = Unclear('ReadTimeout')
    job_id = world.submit(AZURE, path='a.mp4')
    world.transcribe(AZURE)
    label = world.job(job_id).submission_id
    assert (world.state(job_id), world.job(job_id).transcriber_job_id) == (S.TRANSCRIBING, None)
    if restart:
        world.restart()
    azure.answers['find'] = Accepted('t7')
    world.transcribe(AZURE)
    world.transcribe(AZURE)
    assert azure.named('find') == [('find', 'a.mp4', label)]
    assert azure.named('read') == [('read', 't7', 'a.mp4')]
    assert len(azure.named('submit')) == 1


def test_a_process_that_ends_during_a_send_never_sends_again(world):
    """The intent is saved before the request leaves, whatever happens to the process then."""
    job_id = world.submit(AZURE, path='a.mp4')
    azure = world.transcribers[AZURE]
    azure.answers['submit'] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        world.transcribe(AZURE)
    world.restart()
    azure.answers['submit'] = Accepted('second')
    for _ in range(3):
        world.transcribe(AZURE)
    assert world.state(job_id) is S.TRANSCRIBING
    assert len(azure.named('submit')) == 1


def test_a_job_that_two_searches_miss_ends_as_unknown(world):
    """The second search counts only a minute after the first one, also across a restart."""
    world.transcribers[AZURE].answers['submit'] = Unclear('ReadTimeout')
    job_id = world.submit(AZURE, path='a.mp4')
    world.transcribe(AZURE)
    world.transcribe(AZURE)
    world.now += testee.SEARCH_SECONDS - 1
    world.restart()
    world.transcribe(AZURE)
    assert world.state(job_id) is S.TRANSCRIBING
    world.now += 1
    world.transcribe(AZURE)
    job = world.job(job_id)
    assert job.state is S.FAILED and job.error.startswith('Result unknown') and 'share' in job.error
    assert len(world.transcribers[AZURE].named('submit')) == 1


def test_a_slow_search_counts_from_its_start(world):
    """An answer that took long shows an old list, so it must not serve as the second search."""
    azure = world.transcribers[AZURE]
    azure.answers['submit'] = Unclear('ReadTimeout')
    job_id = world.submit(AZURE, path='a.mp4')
    world.transcribe(AZURE)
    world.transcribe(AZURE)
    world.now += testee.SEARCH_SECONDS - 5

    def slow(*_):
        world.now += 6
        return NotFound()

    azure.answers['find'] = slow
    world.transcribe(AZURE)
    assert world.state(job_id) is S.TRANSCRIBING
    azure.answers['find'] = Accepted('t7')
    world.transcribe(AZURE)
    assert world.job(job_id).transcriber_job_id == 't7'


@pytest.mark.parametrize('answers', [{'health': DOWN}, {'health': WRONG_ENGINE}, {'find': Unavailable('ReadTimeout')}])
def test_a_job_never_ends_as_unknown_while_its_transcriber_gives_no_answer(world, answers):
    """A sleeping machine can still hold the job, however long it sleeps."""
    azure = world.transcribers[AZURE]
    azure.answers['submit'] = Unclear('ReadTimeout')
    job_id = world.submit(AZURE, path='a.mp4')
    world.transcribe(AZURE)
    azure.answers |= answers
    for _ in range(3):
        world.now += 30 * 24 * 60 * 60
        world.transcribe(AZURE)
    assert world.state(job_id) is S.TRANSCRIBING


def test_a_search_that_cannot_be_read_fails_the_job(world):
    """The contract of the service is broken, so no later search would help."""
    world.transcribers[MAC].answers |= {'submit': Unclear('cut'), 'find': Unexpected('no list')}
    job_id = world.submit(path='a.mp4')
    world.transcribe()
    world.transcribe()
    assert world.state(job_id) is S.FAILED and 'no list' in world.job(job_id).error


def test_a_download_with_a_lost_answer_is_sent_again_only_when_nothing_runs(world):
    """The collector may work on the video already. A repeat then finds its files."""
    world.collector.answers |= {'submit': Unclear('ReadTimeout'), 'unfinished': Running()}
    job_id = world.submit()
    world.collect()
    assert world.state(job_id) is S.DOWNLOADING
    world.restart()
    world.collect()
    assert len(world.collector.named('submit')) == 1
    world.collector.answers |= {'submit': Accepted('c2'), 'unfinished': Ended()}
    world.collect()
    assert len(world.collector.named('submit')) == 2
    assert world.job(job_id).collector_job_id == 'c2'


def test_a_list_that_cannot_be_read_fails_the_download(world):
    """The contract of the collector is broken, so waiting would reserve the video for ever without a reason."""
    world.collector.answers |= {'submit': Unclear('cut'), 'unfinished': Unexpected('no list')}
    job_id = world.submit()
    world.collect()
    world.collect()
    assert world.state(job_id) is S.FAILED and 'no list' in world.job(job_id).error
    assert len(world.collector.named('submit')) == 1


@pytest.mark.parametrize('answer', [Unexpected('no list'), Unavailable('ReadTimeout')])
def test_a_cancelled_download_keeps_its_video_without_a_readable_list(world, answer):
    """The collector can still publish files for the video. The user can give the job up."""
    world.collector.answers |= {'submit': Unclear('cut'), 'unfinished': answer}
    job_id = world.submit()
    world.collect()
    world.store.cancel(job_id)
    world.collect()
    assert world.state(job_id) is S.CANCELLING


def test_a_failed_repeat_does_not_take_the_first_attempt_back(world):
    """The first request can have arrived, so the job must not look as if nothing was ever sent."""
    world.collector.answers['submit'] = Unclear('ReadTimeout')
    job_id = world.submit()
    world.collect()
    world.collector.answers['submit'] = NotReceived('ConnectError')
    world.collect()
    assert world.state(job_id) is S.DOWNLOADING


def test_a_repeat_waits_for_a_healthy_collector(world):
    """A paused collector takes no new work, also not a repeat."""
    world.collector.answers['submit'] = Unclear('ReadTimeout')
    job_id = world.submit()
    world.collect()
    world.collector.answers['health'] = PAUSED
    world.collect()
    assert len(world.collector.named('submit')) == 1
    assert world.state(job_id) is S.DOWNLOADING


# Cancelling and giving up


@pytest.mark.parametrize('answer', [
    Downloaded(MEDIA, Captions()), Failed('network: late'), UnknownJob(), Unexpected('no item'),
])
def test_a_cancelled_download_ends_with_the_collectors_job(world, answer):
    """The video is free again after the collector is finished with it, and nothing is transcribed."""
    job_id = world.submit(AZURE)
    world.collect()
    world.store.cancel(job_id)
    world.collect()
    assert world.state(job_id) is S.CANCELLING
    world.collector.answers['read'] = answer
    world.collect()
    assert world.state(job_id) is S.CANCELLED
    world.transcribe(AZURE)
    assert world.transcribers[AZURE].named('submit') == []


@pytest.mark.parametrize('health', [UP, PAUSED])
def test_a_cancelled_download_with_a_lost_answer_waits_for_the_video(world, health):
    """The coordinator never learned the job's ID, so it waits until the collector has no job for the video."""
    world.collector.answers |= {'submit': Unclear('ReadTimeout'), 'unfinished': Running()}
    job_id = world.submit()
    world.collect()
    world.store.cancel(job_id)
    world.collector.answers['health'] = health
    world.collect()
    assert world.state(job_id) is S.CANCELLING
    world.collector.answers['unfinished'] = Ended()
    world.collect()
    assert world.state(job_id) is S.CANCELLED
    assert len(world.collector.named('submit')) == 1


@pytest.mark.parametrize(('answer', 'state'), [
    (Accepted('c9'), S.CANCELLING), (NotReceived('ConnectError'), S.CANCELLED), (Unclear('cut'), S.CANCELLING),
    (Refused('no'), S.CANCELLED),
])
def test_a_cancellation_during_the_submission_of_a_download(world, answer, state):
    """The user can act while the coordinator waits for the answer."""
    job_id = world.submit()

    def cancel_meanwhile(*_):
        world.store.cancel(job_id)
        return answer

    world.collector.answers['submit'] = cancel_meanwhile
    world.collect()
    assert world.state(job_id) is state


def test_a_cancellation_during_the_health_check_prevents_the_send(world):
    """The health check takes time, and the store decides at the moment of the send."""
    job_id = world.submit(path='a.mp4')

    def cancel_meanwhile():
        world.store.cancel(job_id)
        return UP

    world.transcribers[MAC].answers['health'] = cancel_meanwhile
    world.transcribe()
    assert world.state(job_id) is S.CANCELLED
    assert world.transcribers[MAC].named('submit') == []


@pytest.mark.parametrize(('state', 'expected'), [('cancelled', S.CANCELLED), ('cleared', None)])
def test_a_job_that_changes_during_a_round_is_not_sent(world, state, expected):
    """An earlier job of the same round can wait long for its answer, and the user can act meanwhile."""
    first, second = world.submit(), world.submit(video='aaaaaaaaaaa')

    def change_meanwhile(video, *_):
        if video == VIDEO:
            world.store.cancel(second)
            if state == 'cleared':
                world.store._connection.execute('DELETE FROM jobs WHERE id = ?', (second,))
        return Accepted('c1')

    world.collector.answers['submit'] = change_meanwhile
    world.collect()
    assert [call[1] for call in world.collector.named('submit')] == [VIDEO]
    assert world.state(first) is S.DOWNLOADING
    assert expected is None or world.state(second) is expected


def test_a_job_that_was_given_up_frees_its_transcriber(world):
    """The next job goes out, and a late answer to the first one changes nothing."""
    first, second = world.submit(path='a.mp4'), world.submit(path='b.mp4')

    def give_up_meanwhile(*_):
        world.store.cancel(first, give_up=True)
        world.transcribers[MAC].answers['submit'] = Accepted('t2')
        return Accepted('t1')

    world.transcribers[MAC].answers['submit'] = give_up_meanwhile
    world.transcribe()
    assert (world.state(first), world.job(first).transcriber_job_id) == (S.FAILED, None)
    world.transcribe()
    assert (world.state(second), world.job(second).transcriber_job_id) == (S.TRANSCRIBING, 't2')


@pytest.mark.parametrize('ended', [False, True])
def test_a_change_during_the_search_for_a_download_counts(world, ended):
    """A repeat must not follow a cancellation, nor an end, that came during the search."""
    world.collector.answers['submit'] = Unclear('ReadTimeout')
    job_id = world.submit()
    world.collect()

    def change_meanwhile(*_):
        world.store.cancel(job_id, give_up=ended)
        return Ended()

    world.collector.answers['unfinished'] = change_meanwhile
    world.collect()
    assert world.state(job_id) is (S.FAILED if ended else S.CANCELLED)
    assert len(world.collector.named('submit')) == 1


# Errors and the lanes


def test_an_error_in_one_job_does_not_stop_the_others(world, caplog):
    """A defect that concerns one job leaves the rest of the round intact."""
    first, second = world.submit(), world.submit(video='aaaaaaaaaaa')

    def broken(video, *_):
        if video == VIDEO:
            raise ValueError('a defect')
        return Accepted('c2')

    world.collector.answers['submit'] = broken
    world.collect()
    assert world.job(second).collector_job_id == 'c2'
    assert world.state(first) is S.DOWNLOADING
    assert first in caplog.text and 'a defect' in caplog.text


async def until(condition):
    """Let the lanes run until a condition holds, and fail after a bound."""
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.001)


async def run_until(flow, condition):
    """Run the workflow until a condition holds, and then stop it as the service does."""
    task = asyncio.create_task(flow.run())
    try:
        await until(condition)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()


def test_run_moves_jobs_from_the_submission_to_the_end(world):
    """All lanes work together, without a further push."""
    world.restart(poll_seconds=0.001)
    world.collector.answers['read'] = Downloaded(MEDIA, Captions())
    for service in world.transcribers.values():
        service.answers['read'] = Transcribed(SRT, SrtOrigin.TRANSCRIBED)
    jobs = [world.submit(CUDA), world.submit(MAC, path='a.mp4'), world.submit(AZURE, path='b.mp4')]
    asyncio.run(run_until(world.flow, lambda: all(world.state(job_id) is S.DONE for job_id in jobs)))


def test_a_silent_transcriber_does_not_delay_the_others(world):
    """CUDA accepts the connection and never answers. Several Mac jobs finish meanwhile."""
    world.restart(poll_seconds=0.001)
    waiting = asyncio.Event()

    async def silent(*_):
        waiting.set()
        await asyncio.Event().wait()

    world.transcribers[CUDA].answers['submit'] = silent
    world.transcribers[MAC].answers['read'] = Transcribed('x.srt', SrtOrigin.TRANSCRIBED)
    stuck = world.submit(CUDA, path='stuck.mp4')
    jobs = [world.submit(MAC, path=f'{number}.mp4') for number in range(3)]
    asyncio.run(run_until(
        world.flow, lambda: waiting.is_set() and all(world.state(job_id) is S.DONE for job_id in jobs),
    ))
    assert world.state(stuck) is S.TRANSCRIBING
    assert len(world.transcribers[CUDA].named('submit')) == 1


def test_stop_ends_the_run_after_the_open_requests(world):
    """The answer that is on its way is saved, and no further job is sent."""
    world.restart(poll_seconds=0.001)
    video, other = world.submit(), world.submit(video='aaaaaaaaaaa')
    first, second = world.submit(path='a.mp4'), world.submit(CUDA, path='b.mp4')
    release = asyncio.Event()

    async def slow(*_):
        await release.wait()
        return Accepted('late')

    async def slow_health(*_):
        await release.wait()
        return UP

    world.collector.answers['submit'] = world.transcribers[MAC].answers['submit'] = slow
    world.transcribers[CUDA].answers['health'] = slow_health

    async def scenario():
        task = asyncio.create_task(world.flow.run())
        await until(lambda: world.state(video) is S.DOWNLOADING and world.state(first) is S.TRANSCRIBING)
        world.flow.stop()
        release.set()
        await asyncio.wait_for(task, 10)

    asyncio.run(scenario())
    assert (world.job(video).collector_job_id, world.job(first).transcriber_job_id) == ('late', 'late')
    assert (world.state(other), world.state(second)) == (S.QUEUED, S.READY)


def test_a_download_is_not_repeated_after_the_request_to_stop(world):
    """The request can come while the coordinator looks for the job. The next start then repeats the download."""
    asked = []
    world.restart(stop_requested=lambda: bool(asked))
    world.collector.answers['submit'] = Unclear('cut')
    job_id = world.submit()
    world.collect()

    def ended(*_):
        asked.append(True)
        return Ended()

    world.collector.answers |= {'unfinished': ended, 'submit': Accepted('c2')}
    world.collect()
    assert (world.state(job_id), len(world.collector.named('submit'))) == (S.DOWNLOADING, 1)
    world.restart()
    world.collector.answers['unfinished'] = Ended()
    world.collect()
    assert world.job(job_id).collector_job_id == 'c2'


def test_a_request_to_stop_during_the_choice_of_the_next_job_prevents_the_send(world):
    """The signal can come while the database is read. The job then stays ready for the next start."""
    asked = []
    world.restart(stop_requested=lambda: bool(asked))
    job_id = world.submit(path='a.mp4')
    read = world.store.jobs

    def jobs(*states):
        found = read(*states)
        if states == (S.READY,):
            asked.append(True)
        return found

    with patch.object(world.store, 'jobs', jobs):
        world.transcribe()
    assert (world.state(job_id), world.transcribers[MAC].named('submit')) == (S.READY, [])


def test_a_wake_up_ends_the_pause(world):
    """A new job starts at once, although the lanes would pause for an hour."""
    world.restart(poll_seconds=3600)

    async def scenario():
        task = asyncio.create_task(world.flow.run())
        try:
            await until(lambda: len(world.flow.observations) == 4)
            job_id = world.submit(path='a.mp4')
            world.flow.wake()
            await until(lambda: world.state(job_id) is S.TRANSCRIBING)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_a_broken_round_is_repeated(world, caplog):
    """A defect outside a single job ends neither the lane nor the process."""
    world.restart(poll_seconds=0.001)
    answers = iter([ValueError('a defect')])
    world.collector.answers['health'] = lambda: next(answers, UP)
    asyncio.run(run_until(world.flow, lambda: testee.COLLECTOR in world.flow.observations))
    assert 'A round for the service collector failed' in caplog.text


@pytest.mark.parametrize('path', [None, 'a.mp4'], ids=['collector-lane', 'transcriber-lane'])
def test_a_database_error_ends_the_workflow(world, monkeypatch, path):
    """Without the database no result can be saved, so the process must end and start again."""
    world.submit(path=path)

    def broken(*_):
        raise sqlite3.OperationalError('disk full')

    monkeypatch.setattr(world.store, 'begin_download', broken)
    monkeypatch.setattr(world.store, 'begin_transcription', broken)
    # A swallowed error would run for ever. A correct run ends at its first round.
    with pytest.raises(ExceptionGroup) as raised:
        asyncio.run(asyncio.wait_for(world.flow.run(), 5))
    assert raised.group_contains(sqlite3.OperationalError, match='disk full')


# What the user sees


def test_observations_hold_the_last_health_and_its_time(world, caplog):
    """The log names each change once."""
    caplog.set_level(logging.INFO)
    world.collect()
    world.now += 5
    world.collector.answers['health'] = DOWN
    world.collect()
    world.collect()
    assert world.flow.observations == {testee.COLLECTOR: testee.Observation(DOWN, world.now)}
    assert caplog.text.count('The service collector is down') == 1


def waiting(world, job_id):
    """Return what a job waits for, as the service and the reason."""
    shown = world.flow.waiting(world.job(job_id))
    return None if shown is None else (shown.service, shown.reason)


def test_waiting_names_the_service_and_the_reason(world):
    """The user can always see why a job does not move."""
    video, first, second = world.submit(), world.submit(path='a.mp4'), world.submit(path='b.mp4')
    assert waiting(world, video) == ('collector', 'The collector has not been checked yet')
    world.collector.answers['health'] = DOWN
    world.collect()
    assert waiting(world, video) == ('collector', 'The collector is down: ConnectError: refused')
    world.collector.answers |= {'health': UP, 'submit': Unclear('cut')}
    world.collect()
    assert waiting(world, video) == ('collector', (
        'The collector has not confirmed the job yet. After a lost answer, the coordinator looks for the job'
    ))
    world.collect()
    world.collector.answers['submit'] = Accepted('c1')
    world.collect()
    assert waiting(world, video) == ('collector', 'The collector works on the job')
    world.transcribe()
    assert waiting(world, first) == ('mac', 'The transcriber mac works on the job')
    assert waiting(world, second) == ('mac', 'The transcriber mac has another job')
    world.store.fail(first, 'broken')
    assert waiting(world, first) is None
    assert waiting(world, second) == ('mac', 'The next round sends the job to the transcriber mac')
    third = world.submit(path='c.mp4')
    assert waiting(world, third) == ('mac', 'An earlier job goes to the transcriber mac first')


def test_a_job_whose_transcriber_lost_its_address_waits(world):
    """The address can come back with the next start, so the job stays as it is."""
    job_id = world.submit(CUDA, path='a.mp4')
    del world.transcribers[CUDA]
    world.restart(poll_seconds=0.001)
    asyncio.run(run_until(world.flow, lambda: len(world.flow.observations) == 3))
    assert world.state(job_id) is S.READY
    assert waiting(world, job_id) == ('cuda', 'The transcriber cuda has no configured address')
