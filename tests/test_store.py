"""Tests for the job store (DESIGN "State and recovery")."""

import functools
import sqlite3
import threading
from contextlib import closing

import pytest

import youtube_whisperer.store as testee
from youtube_whisperer.config import Transcriber
from youtube_whisperer.submission import Entry, Language

VIDEO = 'dQw4w9WgXcQ'
OTHER = 'aaaaaaaaaaa'
MEDIA = f'{VIDEO} - Title.mp4'
SRT = f'{VIDEO} - Title.srt'
S = testee.JobState


class Clock:
    """A wall clock that a test moves."""

    def __init__(self):
        """Start at a fixed time."""
        self.now = 1_000_000.0

    def __call__(self):
        """Return the current time."""
        return self.now


@pytest.fixture
def clock():
    """Provide a test-owned clock."""
    return Clock()


@pytest.fixture
def db_path(tmp_path):
    """Provide an initialized database that the test owns."""
    path = tmp_path / 'coordinator.sqlite3'
    testee.initialize(path)
    return path


@pytest.fixture
def store(db_path, clock):
    """Provide a store on the test's database, closed afterwards."""
    with testee.Store(db_path, clock) as opened:
        yield opened


def video(name=VIDEO, transcriber=Transcriber.MAC, **fields):
    """Return an entry for a video."""
    return Entry(language=Language.EN_US, transcriber=transcriber, video_id=name, **fields)


def file(path, transcriber=Transcriber.MAC):
    """Return an entry for a file on the share."""
    return Entry(language=Language.ZH_CN, transcriber=transcriber, path=path)


def submit(store, entry):
    """Submit one entry that must be accepted, and return its job."""
    [job] = store.submit([entry])
    assert isinstance(job, testee.Job), job
    return job


def bring_to(store, state, entry=None):
    """Return the ID of a new job that has reached a state on the ordinary way."""
    job_id = submit(store, entry or video()).id
    steps = {
        S.QUEUED: [],
        S.DOWNLOADING: [lambda: store.begin_download(job_id), lambda: store.download_accepted(job_id, 'c1')],
        S.READY: [lambda: store.finish_download(job_id, MEDIA, testee.Captions())],
        S.TRANSCRIBING: [
            lambda: store.begin_transcription(job_id), lambda: store.transcription_accepted(job_id, 't1'),
        ],
        S.DONE: [lambda: store.finish_transcription(job_id, SRT, testee.SrtOrigin.TRANSCRIBED)],
    }
    if state in (S.CANCELLING, S.CANCELLED, S.FAILED):
        order = [S.DOWNLOADING] if state is S.CANCELLING else []
        last = {
            S.CANCELLING: lambda: store.cancel(job_id), S.CANCELLED: lambda: store.cancel(job_id),
            S.FAILED: lambda: store.fail(job_id, 'broken'),
        }[state]
    else:
        order, last = list(steps)[:list(steps).index(state) + 1], None
    for name in order:
        for step in steps[name]:
            assert step()
    if last is not None:
        assert last()
    assert store.get(job_id).state is state
    return job_id


ACTIVE = [S.QUEUED, S.DOWNLOADING, S.CANCELLING, S.READY, S.TRANSCRIBING]
ENDED = [S.DONE, S.FAILED, S.CANCELLED]


# The database


def test_initialize_keeps_an_existing_database(db_path, store):
    """A second start changes nothing."""
    job = submit(store, video())
    testee.initialize(db_path)
    assert store.get(job.id) == job


def test_another_schema_version_is_refused(db_path):
    """A database of another version is refused at startup and by every store, and stays as it is."""
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute('PRAGMA user_version = 99')
    with pytest.raises(RuntimeError, match='version 99'):
        testee.initialize(db_path)
    with pytest.raises(RuntimeError, match='version 99'):
        testee.Store(db_path, lambda: 0.0)


def test_check_needs_the_write_lock(store, db_path, monkeypatch):
    """The health check fails while the database cannot be written."""
    store.check()
    monkeypatch.setattr(testee, '_BUSY_TIMEOUT_SECONDS', 0.0)
    with testee.Store(db_path, lambda: 0.0) as impatient, closing(sqlite3.connect(db_path)) as other:
        other.execute('BEGIN IMMEDIATE')
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            impatient.check()
        other.rollback()


def test_a_failed_transaction_leaves_nothing_behind(store, monkeypatch):
    """An error in the middle of a submission creates none of its jobs, and the store stays usable."""
    calls = []

    def broken(*args, **kwargs):
        if calls:
            raise sqlite3.OperationalError('disk full')
        calls.append(args)

    with monkeypatch.context() as patch:
        patch.setattr(testee, '_reserved_by', broken)
        with pytest.raises(sqlite3.OperationalError, match='disk full'):
            store.submit([video(), video(OTHER)])
    assert store.jobs() == []
    submit(store, video())


def test_a_failed_rollback_does_not_hide_the_cause(store, caplog):
    """The caller sees the first error, and the log holds the second."""
    with pytest.raises(sqlite3.ProgrammingError, match='closed'), store._write() as connection:
        connection.close()
    assert 'Rolling back a failed transaction failed' in caplog.text


# Submission


def test_a_new_job_holds_its_entry(store, clock):
    """A video starts at the collector, and a file is ready for its transcriber."""
    first, second = store.submit([video(ignore_captions=True), file('a/clip.mp4', Transcriber.AZURE)])
    assert (first.state, first.video_id, first.ignore_captions, first.media_path, first.srt_path) == (
        S.QUEUED, VIDEO, True, None, None)
    assert (second.state, second.video_id, second.media_path, second.srt_path) == (
        S.READY, None, 'a/clip.mp4', 'a/clip.srt')
    assert (first.language, first.transcriber) == (Language.EN_US, Transcriber.MAC)
    assert (second.language, second.transcriber) == (Language.ZH_CN, Transcriber.AZURE)
    assert (first.created_at, first.finished_at) == (clock.now, None)
    assert store.jobs() == [first, second]
    assert store.jobs(S.READY) == [second]
    assert store.get('unknown') is None


@pytest.mark.parametrize(('first', 'second'), [
    (video(), video(transcriber=Transcriber.AZURE)),
    (file('clip.mp4'), file('clip.wav', Transcriber.AZURE)),
    (video(), file(MEDIA)),
    (file(MEDIA), video()),
], ids=['same-video', 'same-srt', 'video-then-its-file', 'file-then-its-video'])
def test_one_output_has_one_active_job(store, first, second):
    """The second entry is refused and names the first job, within one submission and across two."""
    [job, conflict] = store.submit([first, second])
    assert conflict == testee.Conflict(job.id)
    assert store.submit([second]) == [testee.Conflict(job.id)]
    assert store.jobs() == [job]


def test_files_whose_names_look_like_one_video_do_not_conflict(store):
    """`MyRecording` has the form of a video ID, but two such files have two outputs."""
    results = store.submit([file('MyRecording - Part 1.mp4'), file('MyRecording - Part 2.mp4'), file(f'list/{MEDIA}'),
                            video()])
    assert all(isinstance(result, testee.Job) for result in results)


@pytest.mark.parametrize('state', ACTIVE)
def test_every_active_state_keeps_the_reservation(store, state):
    """A video stays reserved until its job has ended, also while it is being cancelled."""
    job_id = bring_to(store, state)
    assert store.submit([video(transcriber=Transcriber.AZURE)]) == [testee.Conflict(job_id)]


@pytest.mark.parametrize('state', ENDED)
def test_an_ended_job_frees_its_reservation(store, state):
    """The user can submit the video again, for another transcriber too."""
    bring_to(store, state)
    submit(store, video(transcriber=Transcriber.AZURE))


def test_the_database_itself_refuses_a_second_active_job(store):
    """The indexes hold even if the check in the code is wrong."""
    first, second = submit(store, file('a.mp4')), submit(store, file('b.mp4'))
    with pytest.raises(sqlite3.IntegrityError), store._write() as connection:
        connection.execute('UPDATE jobs SET srt_path = ? WHERE id = ?', (first.srt_path, second.id))
    videos = submit(store, video()), submit(store, video(OTHER))
    with pytest.raises(sqlite3.IntegrityError), store._write() as connection:
        connection.execute('UPDATE jobs SET video_id = ? WHERE id = ?', (VIDEO, videos[1].id))
    with pytest.raises(sqlite3.IntegrityError), store._write() as connection:
        connection.execute("UPDATE jobs SET state = 'transcribing'")


def test_retention_deletes_only_old_done_and_cancelled_jobs(store, clock):
    """A submission deletes what ended 30 days ago. Unfinished and failed jobs stay, however old they are."""
    kept = {
        bring_to(store, S.QUEUED, video('bbbbbbbbbbb')), bring_to(store, S.CANCELLING, video('ccccccccccc')),
        bring_to(store, S.FAILED, video('ddddddddddd')), submit(store, file('ready.mp4')).id,
    }
    old = {bring_to(store, S.CANCELLED), bring_to(store, S.DONE)}
    clock.now += testee.RETENTION_SECONDS - 1
    young = bring_to(store, S.CANCELLED, video(OTHER))
    assert {job.id for job in store.jobs()} == kept | old | {young}
    clock.now += 1
    new = submit(store, file('new.mp4')).id
    assert {job.id for job in store.jobs()} == kept | {young, new}


# The download


def test_a_download_that_was_not_received_waits_again(store):
    """The job is `queued` again, so it can be sent later and cancelled at once."""
    job_id = submit(store, video()).id
    assert store.begin_download(job_id)
    assert not store.begin_download(job_id)
    assert store.download_not_received(job_id)
    assert store.get(job_id).state is S.QUEUED
    assert not store.download_not_received(job_id)


def test_a_download_that_the_collector_has_cannot_be_taken_back(store):
    """A saved job ID proves that the collector received the request."""
    job_id = bring_to(store, S.DOWNLOADING)
    assert not store.download_not_received(job_id)
    job = store.get(job_id)
    assert (job.state, job.collector_job_id) == (S.DOWNLOADING, 'c1')


def test_a_cancelled_request_that_was_not_received_ends_at_once(store):
    """Nothing runs at the collector, so there is nothing to wait for."""
    job_id = submit(store, video()).id
    store.begin_download(job_id)
    store.cancel(job_id)
    assert store.download_not_received(job_id)
    assert store.get(job_id).state is S.CANCELLED


def test_a_download_with_captions_is_done(store, clock):
    """The job reports the files and the track, and needs no transcriber."""
    job_id = bring_to(store, S.DOWNLOADING)
    clock.now += 5
    captions = testee.Captions(testee.SrtOrigin.DOWNLOADED, 'other name.srt', 'en-US', 'manual')
    assert store.finish_download(job_id, MEDIA, captions)
    job = store.get(job_id)
    assert (job.state, job.media_path, job.srt_path, job.origin) == (
        S.DONE, MEDIA, 'other name.srt', testee.SrtOrigin.DOWNLOADED)
    assert (job.captions.track, job.captions.kind, job.finished_at) == ('en-US', 'manual', clock.now)


def test_a_download_without_captions_is_ready_and_reserves_its_srt(store):
    """The caption error stays visible, because the transcription that follows can cost money."""
    job_id = bring_to(store, S.DOWNLOADING)
    assert store.finish_download(job_id, MEDIA, testee.Captions(error='blocked'))
    job = store.get(job_id)
    assert (job.state, job.srt_path, job.captions.error, job.finished_at) == (S.READY, SRT, 'blocked', None)


@pytest.mark.parametrize('captions', [
    testee.Captions(), testee.Captions(testee.SrtOrigin.EXISTING, 'clip.srt'),
], ids=['without-captions', 'with-captions'])
def test_a_late_conflict_fails_only_the_video(store, captions):
    """The collector can report a name that no rule foresaw. That is no error of the database."""
    holder = submit(store, file('clip.wav'))
    job_id = bring_to(store, S.DOWNLOADING)
    assert store.finish_download(job_id, 'clip.mp4', captions)
    job = store.get(job_id)
    assert (job.state, job.media_path) == (S.FAILED, 'clip.mp4')
    assert holder.id in job.error and 'clip.srt' in job.error
    assert store.get(holder.id) == holder
    # The other job then settles the failure, because the SRT exists.
    store.begin_transcription(holder.id)
    store.finish_transcription(holder.id, 'clip.srt', testee.SrtOrigin.TRANSCRIBED)
    assert store.get(job_id) is None


@pytest.mark.parametrize('end', [
    lambda store, job_id: store.finish_download(job_id, MEDIA, testee.Captions()),
    lambda store, job_id: store.finish_download(job_id, MEDIA, testee.Captions(testee.SrtOrigin.DOWNLOADED, SRT)),
    lambda store, job_id: store.fail(job_id, 'the collector failed'),
], ids=['downloaded', 'with-captions', 'failed'])
def test_a_job_that_is_being_cancelled_ends_cancelled(store, end):
    """Whatever the collector reports, nothing is transcribed and the user sees no failure."""
    job_id = bring_to(store, S.CANCELLING)
    assert end(store, job_id)
    job = store.get(job_id)
    assert (job.state, job.error) == (S.CANCELLED, None)
    assert store.begin_transcription(job_id) is None


def test_a_job_id_that_arrives_after_the_cancellation_is_saved(store):
    """The coordinator must follow the collector's job to know when the video is free again."""
    job_id = submit(store, video()).id
    store.begin_download(job_id)
    store.cancel(job_id)
    assert store.download_accepted(job_id, 'c9')
    job = store.get(job_id)
    assert (job.state, job.collector_job_id) == (S.CANCELLING, 'c9')


# The transcription


def test_a_job_goes_to_its_transcriber_once(store):
    """The state is written before the send, together with the label that finds the job again."""
    job_id = submit(store, file('a.mp4')).id
    label = store.begin_transcription(job_id)
    job = store.get(job_id)
    assert (job.state, job.submission_id, job.transcriber_job_id) == (S.TRANSCRIBING, label, None)
    assert label and store.begin_transcription(job_id) is None
    assert store.transcription_accepted(job_id, 't1')
    assert store.get(job_id).transcriber_job_id == 't1'


def test_a_transcriber_gets_one_job_at_a_time(store):
    """A second job waits, also if the first one has no answer yet. Another transcriber is free."""
    first, second = submit(store, file('a.mp4')).id, submit(store, file('b.mp4')).id
    azure = submit(store, file('c.mp4', Transcriber.AZURE)).id
    assert store.begin_transcription(first)
    assert store.begin_transcription(second) is None
    assert store.get(second).state is S.READY
    assert store.begin_transcription(azure)
    store.finish_transcription(first, 'a.srt', testee.SrtOrigin.EXISTING)
    assert store.begin_transcription(second)


def test_only_a_transcription_without_an_answer_can_be_taken_back(store):
    """A request that certainly never left makes the job `ready`, and a later send gets a new label."""
    job_id = submit(store, file('a.mp4')).id
    label = store.begin_transcription(job_id)
    assert store.transcription_not_received(job_id)
    job = store.get(job_id)
    assert (job.state, job.submission_id) == (S.READY, None)
    assert store.begin_transcription(job_id) not in (None, label)
    store.transcription_accepted(job_id, 't1')
    assert not store.transcription_not_received(job_id)
    assert store.get(job_id).state is S.TRANSCRIBING


def test_a_missed_search_keeps_its_first_time(store, clock):
    """The second search is measured from the first one, also after a restart."""
    job_id = submit(store, file('a.mp4')).id
    assert store.search_missed(job_id) is None
    store.begin_transcription(job_id)
    first = clock.now
    assert store.search_missed(job_id) == first
    clock.now += 90
    assert store.search_missed(job_id) == first
    store.transcription_accepted(job_id, 't1')
    assert store.search_missed(job_id) is None


def test_a_transcribed_job_is_done(store):
    """The job reports the SRT that the transcriber named, and where it came from."""
    job_id = bring_to(store, S.TRANSCRIBING)
    assert store.finish_transcription(job_id, SRT, testee.SrtOrigin.TRANSCRIBED)
    job = store.get(job_id)
    assert (job.state, job.srt_path, job.origin) == (S.DONE, SRT, testee.SrtOrigin.TRANSCRIBED)


# Cancelling, giving up and late answers


@pytest.mark.parametrize(('state', 'after'), [
    (S.QUEUED, S.CANCELLED), (S.READY, S.CANCELLED), (S.DOWNLOADING, S.CANCELLING),
])
def test_cancel_ends_what_no_service_has(store, state, after):
    """A job without a request ends at once, and a download goes on until the collector is finished."""
    job_id = bring_to(store, state)
    job = store.cancel(job_id)
    assert (job.state, job.srt_path) == (after, None)


@pytest.mark.parametrize(('state', 'after'), [
    (S.QUEUED, S.CANCELLED), (S.READY, S.CANCELLED), (S.DOWNLOADING, S.FAILED), (S.CANCELLING, S.FAILED),
    (S.TRANSCRIBING, S.FAILED),
])
def test_give_up_ends_every_active_job(store, state, after):
    """Nothing can block a video or a transcriber forever."""
    job_id = bring_to(store, state)
    job = store.cancel(job_id, give_up=True)
    assert job.state is after
    assert (job.error is None) == (after is S.CANCELLED)
    submit(store, video())


@pytest.mark.parametrize(('transcriber', 'charge'), [(Transcriber.AZURE, True), (Transcriber.MAC, False)])
def test_giving_up_a_transcription_warns_of_what_can_still_happen(store, transcriber, charge):
    """The machine is free for the next job, and only Azure can still cost money."""
    job_id = bring_to(store, S.TRANSCRIBING, video(transcriber=transcriber))
    error = store.cancel(job_id, give_up=True).error
    assert 'transcriber can still finish' in error
    assert ('Azure can still charge' in error) == charge
    assert store.begin_transcription(submit(store, file('next.mp4', transcriber)).id)


def test_giving_up_a_download_names_the_collector(store):
    """No transcription has started, so there is no charge to warn of."""
    job_id = bring_to(store, S.DOWNLOADING, video(transcriber=Transcriber.AZURE))
    error = store.cancel(job_id, give_up=True).error
    assert 'collector can still finish' in error and 'charge' not in error


@pytest.mark.parametrize(('state', 'reason'), [
    (S.TRANSCRIBING, 'only be given up'), (S.CANCELLING, 'only be given up'), (S.DONE, 'already ended'),
    (S.FAILED, 'already ended'), (S.CANCELLED, 'already ended'),
])
def test_cancel_refuses_what_it_cannot_do(store, state, reason):
    """The job stays as it is, and the user learns why."""
    job = store.get(bring_to(store, state))
    with pytest.raises(testee.NotPossibleError, match=reason):
        store.cancel(job.id)
    assert store.get(job.id) == job


def test_cancel_of_an_unknown_job_finds_nothing(store):
    """An unknown job is no conflict with its state."""
    assert store.cancel('unknown') is None


LATE_ANSWERS = [
    lambda store, job_id: store.download_not_received(job_id),
    lambda store, job_id: store.download_accepted(job_id, 'late'),
    lambda store, job_id: store.finish_download(job_id, MEDIA, testee.Captions()),
    lambda store, job_id: store.transcription_not_received(job_id),
    lambda store, job_id: store.transcription_accepted(job_id, 'late'),
    lambda store, job_id: store.search_missed(job_id),
    lambda store, job_id: store.finish_transcription(job_id, SRT, testee.SrtOrigin.TRANSCRIBED),
    lambda store, job_id: store.fail(job_id, 'late'),
    lambda store, job_id: store.begin_download(job_id),
    lambda store, job_id: store.begin_transcription(job_id),
]


@pytest.mark.parametrize('state', ENDED)
def test_a_late_answer_never_changes_an_ended_job(store, state):
    """No answer revives a job that the user has cancelled or given up, or that has another end."""
    job = store.get(bring_to(store, state))
    for answer in LATE_ANSWERS:
        assert not answer(store, job.id)
    assert store.get(job.id) == job


def test_a_late_answer_for_a_cleared_job_is_ignored(store):
    """The user can give a job up and clear it while its request is still open."""
    job_id = bring_to(store, S.TRANSCRIBING)
    store.cancel(job_id, give_up=True)
    store.clear_failures(job_id)
    for answer in LATE_ANSWERS:
        assert not answer(store, job_id)


def run_together(owned_threads, *targets):
    """Run each target in its own thread, started at one moment, and wait until all have ended."""
    start = threading.Barrier(len(targets))

    def at_once(target):
        start.wait(10)
        target()

    threads = [
        owned_threads.start(functools.partial(at_once, target), stop=start.abort) for target in targets
    ]
    for thread in threads:
        thread.join(30)
    assert not any(thread.is_alive() for thread in threads)


def test_exactly_one_of_a_cancellation_and_a_send_wins(db_path, clock, owned_threads):
    """Two threads with their own connections race for one ready job, many times."""
    outcome = {}

    def send(job_id):
        with testee.Store(db_path, clock) as own:
            outcome['sent'] = own.begin_transcription(job_id) is not None

    def cancel(job_id):
        with testee.Store(db_path, clock) as own:
            try:
                outcome['cancelled'] = own.cancel(job_id) is not None
            except testee.NotPossibleError:
                outcome['cancelled'] = False

    with testee.Store(db_path, clock) as store:
        for number in range(40):
            job_id = submit(store, file(f'{number}.mp4')).id
            outcome.clear()
            run_together(owned_threads, functools.partial(send, job_id), functools.partial(cancel, job_id))
            assert sorted(outcome.values()) == [False, True], outcome
            assert store.get(job_id).state is (S.TRANSCRIBING if outcome['sent'] else S.CANCELLED)
            if outcome['sent']:
                store.cancel(job_id, give_up=True)


def test_two_simultaneous_submissions_create_one_job(db_path, clock, owned_threads):
    """The check and the insertion are one transaction."""
    results = []

    def run():
        with testee.Store(db_path, clock) as own:
            results.extend(own.submit([video()]))

    run_together(owned_threads, run, run)
    assert sorted(type(result).__name__ for result in results) == ['Conflict', 'Job']


def restart(db_path, clock):
    """Open the database as a new process does."""
    testee.initialize(db_path)
    return testee.Store(db_path, clock)


def test_a_restart_never_makes_an_unanswered_transcription_ready(db_path, clock):
    """The process can end right after the intent. The request can have left, so only a search may follow."""
    with testee.Store(db_path, clock) as store:
        job_id = submit(store, file('a.mp4')).id
        label = store.begin_transcription(job_id)
    with restart(db_path, clock) as store:
        job = store.get(job_id)
        assert (job.state, job.submission_id, job.transcriber_job_id) == (S.TRANSCRIBING, label, None)
        assert store.begin_transcription(job_id) is None
        first = store.search_missed(job_id)
    clock.now += 90
    with restart(db_path, clock) as store:
        assert store.search_missed(job_id) == first
        assert store.begin_transcription(job_id) is None
        with pytest.raises(testee.NotPossibleError):
            store.cancel(job_id)
        assert store.get(job_id).submission_id == label


@pytest.mark.parametrize('cancelled', [False, True])
def test_a_restart_keeps_an_unanswered_download(db_path, clock, cancelled):
    """The collector can have the job, so the video stays reserved and a cancellation stays one."""
    with testee.Store(db_path, clock) as store:
        job_id = submit(store, video()).id
        store.begin_download(job_id)
        if cancelled:
            store.cancel(job_id)
    with restart(db_path, clock) as store:
        job = store.get(job_id)
        assert (job.state, job.collector_job_id) == (S.CANCELLING if cancelled else S.DOWNLOADING, None)
        assert store.submit([video()]) == [testee.Conflict(job_id)]


@pytest.mark.parametrize('state', [*ACTIVE, *ENDED])
def test_every_state_survives_a_restart(db_path, clock, state):
    """A new process finds each job exactly as the last write left it."""
    with testee.Store(db_path, clock) as store:
        job = store.get(bring_to(store, state))
    with restart(db_path, clock) as reopened:
        assert reopened.jobs() == [job]


# Failures


def test_a_success_clears_the_earlier_failures_of_its_output(store):
    """A failure of the same video or the same SRT is settled, and any other one stays."""
    same_video = bring_to(store, S.FAILED)
    same_srt = submit(store, file(MEDIA)).id
    store.fail(same_srt, 'broken')
    other_video = bring_to(store, S.FAILED, video(OTHER))
    other_file = submit(store, file('other.mp4')).id
    store.fail(other_file, 'broken')
    cancelled = bring_to(store, S.CANCELLED)
    done = bring_to(store, S.DONE)
    assert {job.id for job in store.jobs()} == {other_video, other_file, cancelled, done}
    assert store.get(same_video) is None and store.get(same_srt) is None


def test_a_new_failure_keeps_the_earlier_one(store):
    """Only a success settles a failure."""
    first, second = bring_to(store, S.FAILED), bring_to(store, S.FAILED)
    assert [job.id for job in store.jobs(S.FAILED)] == [first, second]
    assert store.get(first).error == 'broken'


def test_clear_failures_deletes_only_failed_jobs(store):
    """One failure can be cleared, or all of them. A job in another state is never deleted."""
    first, second = bring_to(store, S.FAILED), bring_to(store, S.FAILED)
    active = submit(store, video()).id
    assert store.clear_failures(active) == [] and store.clear_failures('unknown') == []
    assert [job.id for job in store.clear_failures(first)] == [first]
    assert [job.id for job in store.clear_failures()] == [second]
    assert [job.id for job in store.jobs()] == [active]
