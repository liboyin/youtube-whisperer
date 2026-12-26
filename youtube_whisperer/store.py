"""Keep the coordinator's jobs in SQLite (DESIGN "State and recovery").

One row holds one job. The state also records what a service may know about it, so a restart needs no
recovery step:

- ``queued`` and ``ready``: no service has the current step. A cancellation is final at once.
- ``downloading``, ``cancelling`` and ``transcribing``: a service has the step, or may have it. The state
  is written before the request leaves. A missing job ID of the service means that no answer was saved.

Every change names the states that it expects. A late answer therefore changes nothing after the user
has cancelled the job, given it up or cleared its failure, and the method then returns False. Each
thread uses its own ``Store``, and each method is one short transaction.
"""

import logging
import sqlite3
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Self

from youtube_whisperer.config import Transcriber
from youtube_whisperer.submission import Entry, Language, srt_path, video_id_in_name

__all__ = [
    'RETENTION_SECONDS', 'SCHEMA_VERSION', 'Captions', 'Conflict', 'Job', 'JobState', 'NotPossibleError', 'SrtOrigin',
    'Store', 'initialize',
]

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
RETENTION_SECONDS = 30 * 24 * 60 * 60
"""How long a ``done`` or ``cancelled`` job stays at least. Submissions delete older ones."""

_BUSY_TIMEOUT_SECONDS = 30.0


class JobState(StrEnum):
    """A job's state (DESIGN "Workflow of a job")."""

    QUEUED = 'queued'
    DOWNLOADING = 'downloading'
    CANCELLING = 'cancelling'
    READY = 'ready'
    TRANSCRIBING = 'transcribing'
    DONE = 'done'
    FAILED = 'failed'
    CANCELLED = 'cancelled'


_ENDED = (JobState.DONE, JobState.FAILED, JobState.CANCELLED)


class SrtOrigin(StrEnum):
    """Where the SRT of a ``done`` job came from. The language of an ``existing`` one is unknown."""

    DOWNLOADED = 'downloaded'
    TRANSCRIBED = 'transcribed'
    EXISTING = 'existing'


class NotPossibleError(Exception):
    """A cancellation that the job's state does not allow; the message is the reason that the user sees."""


@dataclass(frozen=True)
class Captions:
    """What the collector reported about the captions of a video.

    Attributes:
        origin: Where the SRT came from, or None if there is none, so that the video needs a transcription.
        path: The SRT's path relative to the staging root, if there is one.
        track: YouTube's language code of the track that was downloaded.
        kind: Whether that track is manual or generated, in the collector's words.
        error: Why the captions could not be fetched, if the caption service failed.
    """

    origin: SrtOrigin | None = None
    path: str | None = None
    track: str | None = None
    kind: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class Conflict:
    """An entry that was not accepted, because another job has reserved its video or its SRT.

    Attributes:
        job_id: The job that holds the reservation.
    """

    job_id: str


@dataclass(frozen=True)
class Job:
    """One job, as it was when it was read. Times are epoch seconds, and paths are relative to the staging root.

    Attributes:
        id: The job's ID.
        state: The job's state.
        language: The source language.
        transcriber: The transcriber that the job names.
        video_id: The video, for a job that started with a URL.
        ignore_captions: Whether the collector must not fetch captions.
        media_path: The media file, once it is known.
        srt_path: The SRT that the job reserves, or that a ``done`` job reports.
        collector_job_id: The job at the collector, once its answer is saved.
        submission_id: The label that finds the job at the transcriber (decision D76).
        transcriber_job_id: The job at the transcriber, once it is known.
        search_missed_at: When a search at the transcriber first found no job with the label.
        captions: What the collector reported about the captions.
        origin: Where the SRT of a ``done`` job came from.
        error: Why a ``failed`` job failed.
        created_at: When the job was submitted.
        updated_at: When the job last changed.
        finished_at: When the job ended.
    """

    id: str
    state: JobState
    language: Language
    transcriber: Transcriber
    video_id: str | None
    ignore_captions: bool
    media_path: str | None
    srt_path: str | None
    collector_job_id: str | None
    submission_id: str | None
    transcriber_job_id: str | None
    search_missed_at: float | None
    captions: Captions = field(default_factory=Captions)
    origin: SrtOrigin | None = None
    error: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    finished_at: float | None = None


# The partial indexes repeat the rules of the code below, so that no defect there can start a second
# job for one output or send two jobs to one transcriber.
_ACTIVE = "state IN ('queued', 'downloading', 'cancelling', 'ready', 'transcribing')"
_SCHEMA = f"""
CREATE TABLE jobs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL,
    language TEXT NOT NULL,
    transcriber TEXT NOT NULL,
    video_id TEXT,
    ignore_captions INTEGER NOT NULL,
    media_path TEXT,
    srt_path TEXT,
    collector_job_id TEXT,
    submission_id TEXT,
    transcriber_job_id TEXT,
    search_missed_at REAL,
    caption_track TEXT,
    caption_kind TEXT,
    caption_error TEXT,
    origin TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    finished_at REAL
) STRICT;
CREATE UNIQUE INDEX one_active_job_per_video ON jobs (video_id) WHERE {_ACTIVE};
CREATE UNIQUE INDEX one_active_job_per_srt ON jobs (srt_path) WHERE {_ACTIVE};
CREATE UNIQUE INDEX one_job_per_transcriber ON jobs (transcriber) WHERE state = 'transcribing';
"""


def initialize(path: Path) -> None:
    """Create the database at ``path`` if needed, enable WAL mode and check the schema version.

    Call it once at startup, before any thread opens a ``Store``.

    Raises:
        RuntimeError: If the file holds a schema version that this code does not know.
        sqlite3.Error: If the database cannot be opened or written.
    """
    connection = sqlite3.connect(path, timeout=_BUSY_TIMEOUT_SECONDS, autocommit=True)
    try:
        connection.execute('PRAGMA journal_mode = WAL')
        connection.execute('BEGIN IMMEDIATE')
        try:
            version = connection.execute('PRAGMA user_version').fetchone()[0]
            if version == 0:
                connection.executescript(_SCHEMA)
                connection.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
            elif version != SCHEMA_VERSION:
                raise RuntimeError(f'Unknown database schema version {version} in {path}')
        except BaseException:
            connection.execute('ROLLBACK')
            raise
        connection.execute('COMMIT')
    finally:
        connection.close()


class Store:
    """One thread's connection to the database, with every read and write that the coordinator needs.

    Args:
        path: The database file, already set up by ``initialize``.
        clock: Returns the current time as epoch seconds. Injected so that tests control it.
    """

    def __init__(self, path: Path, clock: Callable[[], float]) -> None:
        """Open the connection.

        Raises:
            RuntimeError: If the file holds a different schema version.
            sqlite3.Error: If the database cannot be opened or read.
        """
        self._clock = clock
        self._connection = sqlite3.connect(path, timeout=_BUSY_TIMEOUT_SECONDS, autocommit=True)
        try:
            self._connection.row_factory = sqlite3.Row
            version = self._connection.execute('PRAGMA user_version').fetchone()[0]
            if version != SCHEMA_VERSION:
                raise RuntimeError(f'Database {path} has schema version {version}, expected {SCHEMA_VERSION}')
        except BaseException:
            self._connection.close()
            raise

    def close(self) -> None:
        """Close the connection."""
        self._connection.close()

    def __enter__(self) -> Self:
        """Return the store, which closes on exit."""
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None,
    ) -> None:
        """Close the connection."""
        self.close()

    @contextmanager
    def _transaction(self, begin: str) -> Iterator[sqlite3.Connection]:
        """Run the body as one transaction that commits, or that leaves nothing behind.

        The caller sees the error that ended the transaction, also if ``COMMIT`` raised it.
        """
        connection = self._connection
        connection.execute(begin)
        try:
            yield connection
            connection.execute('COMMIT')
        except BaseException:
            # SQLite rolls back by itself after some errors. A failure to roll back must not hide the cause.
            try:
                if connection.in_transaction:
                    connection.execute('ROLLBACK')
            except sqlite3.Error:
                logger.exception('Rolling back a failed transaction failed')
            raise

    def _write(self) -> AbstractContextManager[sqlite3.Connection]:
        """Run the body as one immediate write transaction."""
        return self._transaction('BEGIN IMMEDIATE')

    def check(self) -> None:
        """Check that the database can be read and locked for writing, for ``/health``.

        Raises:
            sqlite3.Error: If it cannot.
        """
        with self._write() as connection:
            connection.execute('SELECT 1 FROM jobs LIMIT 1').fetchone()

    # Submission

    def submit(self, entries: Sequence[Entry]) -> list[Job | Conflict]:
        """Create a job for each entry that conflicts with no active job, in order and in one transaction.

        An earlier entry of the same call counts too. Expired jobs are deleted first. Only submissions
        add jobs, so this bounds the table without a background task.

        Returns:
            The new job or the conflict for each entry, in the order of the entries.
        """
        with self._write() as connection:
            now = self._clock()
            connection.execute(
                'DELETE FROM jobs WHERE state IN (?, ?) AND finished_at <= ?',
                (JobState.DONE, JobState.CANCELLED, now - RETENTION_SECONDS),
            )
            return [self._submit_one(connection, entry, now) for entry in entries]

    def _submit_one(self, connection: sqlite3.Connection, entry: Entry, now: float) -> Job | Conflict:
        """Create one job, or return the conflict that prevents it."""
        output = None if entry.path is None else srt_path(entry.path)
        holder = _reserved_by(connection, entry.video_id, entry.path, output)
        if holder is not None:
            return Conflict(holder)
        job_id = uuid.uuid4().hex
        connection.execute(
            'INSERT INTO jobs (id, state, language, transcriber, video_id, ignore_captions, media_path, srt_path,'
            ' created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (job_id, JobState.QUEUED if entry.path is None else JobState.READY, entry.language, entry.transcriber,
             entry.video_id, entry.ignore_captions, entry.path, output, now, now),
        )
        return _load(connection, job_id)

    # Reads

    def get(self, job_id: str) -> Job | None:
        """Return one job, or None if there is none with this ID."""
        row = self._connection.execute('SELECT * FROM jobs WHERE id = ?', (job_id,)).fetchone()
        return None if row is None else _job(row)

    def jobs(self, *states: JobState) -> list[Job]:
        """Return the jobs in the given states, or every job without one, in the order of their submission."""
        condition = f'WHERE state IN ({", ".join("?" * len(states))})' if states else ''
        rows = self._connection.execute(f'SELECT * FROM jobs {condition} ORDER BY seq', states)
        return [_job(row) for row in rows]

    # The download

    def begin_download(self, job_id: str) -> bool:
        """Record that a request to the collector is about to leave. Send it only if this returns True."""
        return self._change(job_id, [JobState.QUEUED], state=JobState.DOWNLOADING)

    def download_not_received(self, job_id: str) -> bool:
        """Take back ``begin_download``, because the request certainly never reached the collector.

        A job that the user cancelled meanwhile ends at once. Never call it after an earlier attempt
        with an unclear answer, because that attempt can have reached the collector.
        """
        with self._write() as connection:
            job = _find(connection, job_id)
            if job is None or job.collector_job_id is not None:
                return False
            if job.state is JobState.CANCELLING:
                return self._update(connection, job, state=JobState.CANCELLED)
            return job.state is JobState.DOWNLOADING and self._update(connection, job, state=JobState.QUEUED)

    def download_accepted(self, job_id: str, collector_job_id: str) -> bool:
        """Save the ID of the job at the collector, also for a job that is being cancelled."""
        return self._change(
            job_id, [JobState.DOWNLOADING, JobState.CANCELLING], collector_job_id=collector_job_id,
        )

    def finish_download(self, job_id: str, media_path: str, captions: Captions) -> bool:
        """End a successful download: ``done`` with an SRT, and otherwise ``ready`` for the transcriber.

        A job that is being cancelled ends ``cancelled`` instead. If another job has reserved the SRT
        path meanwhile, this job fails. That is a normal end, not an error of the database.
        """
        output = srt_path(media_path)
        with self._write() as connection:
            job = _find(connection, job_id)
            if job is None or job.state not in (JobState.DOWNLOADING, JobState.CANCELLING):
                return False
            reported: dict[str, object] = {
                'media_path': media_path, 'caption_track': captions.track, 'caption_kind': captions.kind,
                'caption_error': captions.error,
            }
            if job.state is JobState.CANCELLING:
                return self._update(connection, job, state=JobState.CANCELLED, srt_path=captions.path, **reported)
            holder = _reserved_by(connection, None, None, output, except_id=job_id)
            if holder is not None:
                return self._update(
                    connection, job, state=JobState.FAILED, error=f'Job {holder} has already reserved {output}',
                    srt_path=output, **reported,  # the path lets the success of the other job clear this failure
                )
            if captions.origin is None:
                return self._update(connection, job, state=JobState.READY, srt_path=output, **reported)
            return self._update(
                connection, job, state=JobState.DONE, origin=captions.origin, srt_path=captions.path or output,
                **reported,
            )

    # The transcription

    def begin_transcription(self, job_id: str) -> str | None:
        """Record that the job is about to go to its transcriber, and return its submission ID.

        Returns:
            The ID to send, or None if the job must not be sent. Then the user has cancelled it, or its
            transcriber still has another job.
        """
        with self._write() as connection:
            job = _find(connection, job_id)
            if job is None or job.state is not JobState.READY:
                return None
            busy = connection.execute(
                'SELECT 1 FROM jobs WHERE transcriber = ? AND state = ?', (job.transcriber, JobState.TRANSCRIBING),
            ).fetchone()
            if busy is not None:
                return None
            submission_id = str(uuid.uuid4())
            self._update(connection, job, state=JobState.TRANSCRIBING, submission_id=submission_id)
            return submission_id

    def transcription_not_received(self, job_id: str) -> bool:
        """Take back ``begin_transcription``, because the request certainly never reached the transcriber.

        Never call it after an unclear answer: the job could then be sent, and paid for, a second time.
        """
        with self._write() as connection:
            job = _find(connection, job_id)
            if job is None or job.state is not JobState.TRANSCRIBING or job.transcriber_job_id is not None:
                return False
            return self._update(connection, job, state=JobState.READY, submission_id=None)

    def transcription_accepted(self, job_id: str, transcriber_job_id: str) -> bool:
        """Save the ID of the job at the transcriber, from its answer or from a search."""
        return self._change(job_id, [JobState.TRANSCRIBING], transcriber_job_id=transcriber_job_id)

    def search_missed(self, job_id: str) -> float | None:
        """Record that the transcriber lists no job with the submission ID.

        Returns:
            When a search first missed, which can be now, or None if the job no longer needs a search.
        """
        with self._write() as connection:
            job = _find(connection, job_id)
            if job is None or job.state is not JobState.TRANSCRIBING or job.transcriber_job_id is not None:
                return None
            if job.search_missed_at is None:
                self._update(connection, job, search_missed_at=self._clock())
                job = _load(connection, job_id)
            return job.search_missed_at

    def finish_transcription(self, job_id: str, srt: str, origin: SrtOrigin) -> bool:
        """End a job whose SRT the transcriber has published or found."""
        return self._change(job_id, [JobState.TRANSCRIBING], state=JobState.DONE, srt_path=srt, origin=origin)

    # Other ends

    def fail(self, job_id: str, error: str) -> bool:
        """End an active job as failed. A job that is being cancelled ends ``cancelled`` instead."""
        with self._write() as connection:
            job = _find(connection, job_id)
            if job is None or job.state in _ENDED:
                return False
            if job.state is JobState.CANCELLING:
                return self._update(connection, job, state=JobState.CANCELLED)
            return self._update(connection, job, state=JobState.FAILED, error=error)

    def cancel(self, job_id: str, *, give_up: bool = False) -> Job | None:
        """Cancel a job, or give up one that a service has or may have (decisions D77 and D78).

        Returns:
            The changed job, or None if there is no job with this ID.

        Raises:
            NotPossibleError: If the job has ended, or if it can only be given up.
        """
        with self._write() as connection:
            job = _find(connection, job_id)
            if job is None:
                return None
            if job.state in _ENDED:
                raise NotPossibleError(f'The job has already ended as {job.state}')
            if job.state in (JobState.QUEUED, JobState.READY):
                # No service has reported an SRT, so the path was only a reservation.
                self._update(connection, job, state=JobState.CANCELLED, srt_path=None)
            elif give_up:
                service = 'transcriber' if job.state is JobState.TRANSCRIBING else 'collector'
                self._update(connection, job, state=JobState.FAILED, error=(
                    f'Given up by the user. The {service} can still finish the job'
                    + (', and Azure can still charge for it' if job.transcriber is Transcriber.AZURE
                       and service == 'transcriber' else '')
                ))
            elif job.state is JobState.DOWNLOADING:
                self._update(connection, job, state=JobState.CANCELLING)
            else:
                raise NotPossibleError(f'The job is {job.state}, so it can only be given up')
            return _load(connection, job_id)

    # Failures

    def clear_failures(self, job_id: str | None = None) -> list[Job]:
        """Delete one failed job, or every failed job, and return what was deleted."""
        with self._write() as connection:
            failed = [
                job for job in map(_job, connection.execute(
                    'SELECT * FROM jobs WHERE state = ? ORDER BY seq', (JobState.FAILED,),
                )) if job_id in (None, job.id)
            ]
            connection.executemany('DELETE FROM jobs WHERE id = ?', [(job.id,) for job in failed])
            return failed

    # Row helpers

    def _change(self, job_id: str, expected: Sequence[JobState], **values: object) -> bool:
        """Change a job in one transaction if it is in an expected state, and return whether it was."""
        with self._write() as connection:
            job = _find(connection, job_id)
            return job is not None and job.state in expected and self._update(connection, job, **values)

    def _update(self, connection: sqlite3.Connection, job: Job, **values: object) -> bool:
        """Set columns of a job that the same transaction has read, and return True.

        An end sets the finish time. A ``done`` job deletes the earlier failures that it settles.
        """
        now = self._clock()
        if values.get('state') in _ENDED:
            values['finished_at'] = now
        assignments = ', '.join(f'{name} = ?' for name in values)
        connection.execute(
            f'UPDATE jobs SET {assignments}, updated_at = ? WHERE id = ?', (*values.values(), now, job.id),
        )
        if values.get('state') is JobState.DONE:
            connection.execute(
                'DELETE FROM jobs WHERE state = ? AND (video_id = ? OR srt_path = ?)',
                (JobState.FAILED, job.video_id, values['srt_path']),
            )
        return True


def _reserved_by(
    connection: sqlite3.Connection, video: str | None, path: str | None, output: str | None, *,
    except_id: str | None = None,
) -> str | None:
    """Return the active job that holds a video, or an SRT path, that another job needs.

    A video also conflicts with an active file job whose name is that of the video's published file, and
    the other way round. Two such files with different SRT paths do not conflict with each other.
    """
    file_of = None if path is None else video_id_in_name(path)
    for row in connection.execute(f'SELECT * FROM jobs WHERE {_ACTIVE} ORDER BY seq'):
        job = _job(row)
        if job.id == except_id:
            continue
        name_of = None if job.video_id is not None or job.media_path is None else video_id_in_name(job.media_path)
        if (
            (video is not None and video in (job.video_id, name_of))
            or (file_of is not None and file_of == job.video_id)
            or (output is not None and output == job.srt_path)
        ):
            return job.id
    return None


def _find(connection: sqlite3.Connection, job_id: str) -> Job | None:
    """Read a job inside a transaction, or return None."""
    row = connection.execute('SELECT * FROM jobs WHERE id = ?', (job_id,)).fetchone()
    return None if row is None else _job(row)


def _load(connection: sqlite3.Connection, job_id: str) -> Job:
    """Read a job that the same transaction has written."""
    job = _find(connection, job_id)
    assert job is not None
    return job


def _job(row: sqlite3.Row) -> Job:
    """Build a job from its row."""
    origin = None if row['origin'] is None else SrtOrigin(row['origin'])
    return Job(
        id=row['id'], state=JobState(row['state']), language=Language(row['language']),
        transcriber=Transcriber(row['transcriber']), video_id=row['video_id'],
        ignore_captions=bool(row['ignore_captions']), media_path=row['media_path'], srt_path=row['srt_path'],
        collector_job_id=row['collector_job_id'], submission_id=row['submission_id'],
        transcriber_job_id=row['transcriber_job_id'], search_missed_at=row['search_missed_at'],
        captions=Captions(track=row['caption_track'], kind=row['caption_kind'], error=row['caption_error']),
        origin=origin, error=row['error'], created_at=row['created_at'], updated_at=row['updated_at'],
        finished_at=row['finished_at'],
    )
