"""Move every job forward, across restarts and outages (DESIGN "Workflow of a job").

There is one lane for the collector and one for each transcriber that has an address. A lane makes one
request at a time, so no job ever has two requests in flight, and a silent service delays only its own
lane. All lanes run on one event loop and share one ``Store``. Its calls are short and synchronous, so
no other step can run between reading a job and changing it, except where the code awaits a service.

The order of the writes makes a restart safe. The store holds the intent before a request leaves. If the
answer is missing afterwards, the job at a transcriber is searched and never sent again, because a second
transcription could cost money (decision D76).
"""

import asyncio
import contextlib
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from functools import partial

from youtube_whisperer.clients import (
    Accepted,
    CollectorClient,
    Downloaded,
    Ended,
    Failed,
    Health,
    HealthState,
    NotFound,
    NotReceived,
    Read,
    Refused,
    Submitted,
    Transcribed,
    TranscriberClient,
    Unexpected,
    UnknownJob,
)
from youtube_whisperer.config import Transcriber
from youtube_whisperer.store import Job, JobState, Store

__all__ = ['COLLECTOR', 'POLL_SECONDS', 'SEARCH_SECONDS', 'Observation', 'Waiting', 'Workflow']

logger = logging.getLogger(__name__)

COLLECTOR = 'collector'
"""The name of the collector among the services. The transcribers have the names that jobs use."""

POLL_SECONDS = 5.0
"""How long a lane waits between two rounds. A submission or a cancellation wakes it earlier."""

SEARCH_SECONDS = 60.0
"""The least time between the end of the first search that finds nothing and the start of the one that ends the job."""


@dataclass(frozen=True)
class Observation:
    """What a lane last saw of its service.

    Attributes:
        health: The answer to the last health check.
        at: When it came, in epoch seconds.
    """

    health: Health
    at: float


@dataclass(frozen=True)
class Waiting:
    """What an active job waits for.

    Attributes:
        service: The name of the service.
        reason: The reason in words, for the user.
    """

    service: str
    reason: str


class Workflow:
    """The lanes of all services, and what they last saw.

    Args:
        store: The jobs. Only the thread of the event loop may use it.
        collector: The client of the collector.
        transcribers: The clients of the transcribers that have an address.
        clock: Returns the current time as epoch seconds.
        poll_seconds: How long a lane waits between two rounds.
        stop_requested: Whether the process has been told to end. No job is sent from then on, also before ``stop``.
    """

    def __init__(
        self, store: Store, collector: CollectorClient, transcribers: Mapping[Transcriber, TranscriberClient],
        clock: Callable[[], float], *, poll_seconds: float = POLL_SECONDS,
        stop_requested: Callable[[], bool] = lambda: False,
    ) -> None:
        """Prepare the lanes. Nothing runs until ``run``."""
        self._store = store
        self._collector = collector
        self._transcribers = dict(transcribers)
        self._clock = clock
        self._poll_seconds = poll_seconds
        self._wakes = {name: asyncio.Event() for name in (COLLECTOR, *self._transcribers)}
        self._stopped = False
        self._stop_requested = stop_requested
        self.observations: dict[str, Observation] = {}

    @property
    def _stopping(self) -> bool:
        """Whether no further job may be sent."""
        return self._stopped or self._stop_requested()

    def wake(self) -> None:
        """Start the next round of every lane at once, because a job has changed."""
        for event in self._wakes.values():
            event.set()

    def stop(self) -> None:
        """Let ``run`` end after the requests that are open now. No further job is sent."""
        self._stopped = True
        self.wake()

    async def run(self) -> None:
        """Run every lane until ``stop``, or until the task is cancelled.

        Raises:
            ExceptionGroup: If the database fails. The caller then ends the process, because the state of
                the jobs can no longer be saved. No other error ends a lane.
        """
        async with asyncio.TaskGroup() as lanes:
            lanes.create_task(self._lane(COLLECTOR, self.collector_round))
            for name in self._transcribers:
                lanes.create_task(self._lane(name, partial(self.transcriber_round, name)))

    async def _lane(self, name: str, round_: Callable[[], Awaitable[None]]) -> None:
        """Repeat the rounds of one service, with a pause that a wake-up ends."""
        wake = self._wakes[name]
        while not self._stopping:
            wake.clear()
            try:
                await round_()
            except sqlite3.Error:
                raise
            except Exception:
                logger.exception('A round for the service %s failed', name)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(self._poll_seconds):
                    await wake.wait()

    def _observe(self, name: str, health: Health) -> None:
        """Keep what a lane saw, and log each change of the state."""
        before = self.observations.get(name)
        if before is None or before.health.state is not health.state:
            logger.info('The service %s is %s%s', name, health.state, f': {health.reason}' if health.reason else '')
        self.observations[name] = Observation(health, self._clock())

    # The lane of the collector

    async def collector_round(self) -> None:
        """Check the collector, and then take each of its jobs one step further."""
        health = await self._collector.health()
        self._observe(COLLECTOR, health)
        if health.state is HealthState.DOWN:
            return
        # A job can change while an earlier one waits for its answer. The store then refuses the step.
        for job in self._store.jobs(JobState.QUEUED, JobState.DOWNLOADING, JobState.CANCELLING):
            if self._stopping:
                return
            try:
                await self._advance_download(job, accepts_work=health.state is HealthState.UP)
            except sqlite3.Error:
                raise
            except Exception:
                logger.exception('A step of job %s failed', job.id)

    async def _advance_download(self, job: Job, *, accepts_work: bool) -> None:
        """Send, repeat or read the download of one job."""
        assert job.video_id is not None  # only a job for a video has these states
        if job.state is JobState.QUEUED:
            if accepts_work and self._store.begin_download(job.id):
                await self._send_download(job, job.video_id, repeated=False)
        elif job.collector_job_id is not None:
            self._settle_download(job, await self._collector.read(
                job.collector_job_id, job.video_id, ignore_captions=job.ignore_captions,
            ))
        elif job.state is JobState.DOWNLOADING and not accepts_work:
            return
        else:
            await self._recover_download(job, job.video_id)

    async def _recover_download(self, job: Job, video_id: str) -> None:
        """Continue a download whose submission had no answer. The collector can have the job.

        Wait until the collector has no job for the video. A repeat then finds the files that exist
        (decision C46 of the collector). A job that is being cancelled ends then.
        """
        answer = await self._collector.unfinished(video_id)
        current = self._store.get(job.id)  # the user can have acted meanwhile
        if current is None:
            return
        if current.state is JobState.CANCELLING:
            # Without a readable answer the collector can still work on the video, so it stays reserved.
            if isinstance(answer, Ended):
                self._store.fail(job.id, 'Cancelled')
        elif current.state is JobState.DOWNLOADING:
            if isinstance(answer, Ended):
                if not self._stopping:
                    await self._send_download(job, video_id, repeated=True)
            else:
                self._end(job, answer, COLLECTOR)

    async def _send_download(self, job: Job, video_id: str, *, repeated: bool) -> None:
        """Submit a download whose intent is already saved.

        A failed connection takes the intent back only after the first attempt. An earlier one can have
        reached the collector.
        """
        match await self._collector.submit(video_id, job.language, ignore_captions=job.ignore_captions):
            case Accepted(job_id):
                self._store.download_accepted(job.id, job_id)
            case NotReceived() if not repeated:
                self._store.download_not_received(job.id)
            case (Refused() | Unexpected()) as answer:
                self._end(job, answer, COLLECTOR)

    def _settle_download(self, job: Job, answer: Downloaded | Read) -> None:
        """Save what the collector says about a job that it has."""
        if isinstance(answer, Downloaded):
            if self._store.finish_download(job.id, answer.media_path, answer.captions):
                self._log_end(job.id)
                self.wake()  # a transcriber may be free for it
        else:
            self._end(job, answer, COLLECTOR)

    # The lanes of the transcribers

    async def transcriber_round(self, name: Transcriber) -> None:
        """Check a transcriber, follow the job that it has, and otherwise send it the next one."""
        client = self._transcribers[name]
        health = await client.health()
        self._observe(name, health)
        # Behind a wrong address, every answer would be about another service: an unknown job would be no proof.
        if health.state is HealthState.DOWN or not health.right_engine:
            return
        for job in self._store.jobs(JobState.TRANSCRIBING):
            if job.transcriber is name:
                await self._advance_transcription(client, job)
                break
        if health.state is not HealthState.UP:
            return
        for job in self._store.jobs(JobState.READY):
            if job.transcriber is name:
                if not self._stopping:  # directly before the intent, because a signal can come during the query
                    await self._send_transcription(client, job)
                return

    async def _send_transcription(self, client: TranscriberClient, job: Job) -> None:
        """Send a job once. The store refuses it if the user has cancelled it, or if another one still runs."""
        assert job.media_path is not None  # a ready job always has its file
        label = self._store.begin_transcription(job.id)
        if label is None:
            return
        logger.info('Sending job %s to %s', job.id, job.transcriber)
        answer: Submitted = await client.submit(job.media_path, job.language, label)
        match answer:
            case Accepted(job_id):
                self._store.transcription_accepted(job.id, job_id)
            case NotReceived():
                self._store.transcription_not_received(job.id)
            case Refused() | Unexpected():
                self._end(job, answer, job.transcriber)
            case _:
                logger.warning('It is unclear whether %s has job %s: %s', job.transcriber, job.id, answer.reason)

    async def _advance_transcription(self, client: TranscriberClient, job: Job) -> None:
        """Read a job at its transcriber, or search it if its answer was lost."""
        assert job.media_path is not None and job.submission_id is not None  # both are set before the send
        if job.transcriber_job_id is not None:
            answer = await client.read(job.transcriber_job_id, job.media_path)
            if isinstance(answer, Transcribed):
                if self._store.finish_transcription(job.id, answer.srt_path, answer.origin):
                    self._log_end(job.id)
            else:
                self._end(job, answer, job.transcriber)
            return
        # An answer can take long, and it shows the list as it was when the search began.
        asked_at = self._clock()
        match await client.find(job.media_path, job.submission_id):
            case Accepted(job_id):
                self._store.transcription_accepted(job.id, job_id)
            case NotFound():
                missed_at = self._store.search_missed(job.id)
                if missed_at is not None and asked_at - missed_at >= SEARCH_SECONDS:
                    self._end(job, UnknownJob(), job.transcriber)
            case Unexpected() as found:
                self._end(job, found, job.transcriber)

    # Ends

    def _end(self, job: Job, answer: Read | Refused, service: str) -> None:
        """Fail a job if an answer ends it. A job that still runs, or a read without an answer, changes nothing."""
        match answer:
            case Failed(reason):
                error = f'The {_noun(service)} failed: {reason}'
            case Refused(reason):
                error = f'The {_noun(service)} refused the job: {reason}'
            case Unexpected(reason):
                error = f'Unexpected answer of the {_noun(service)}: {reason}'
            case UnknownJob():
                error = (
                    f'Result unknown: the {_noun(service)} does not know the job. It can have finished or never have '
                    'started. Check the files on the share before you submit it again'
                )
            case _:
                return
        if self._store.fail(job.id, error):
            self._log_end(job.id)

    def _log_end(self, job_id: str) -> None:
        """Log the new state of a job."""
        job = self._store.get(job_id)
        if job is not None:
            logger.info('Job %s is %s%s', job.id, job.state, f': {job.error}' if job.error else '')

    # What a job waits for

    def waiting(self, job: Job) -> Waiting | None:
        """Say what an active job waits for, or return None for a job that has ended."""
        match job.state:
            case JobState.QUEUED | JobState.DOWNLOADING | JobState.CANCELLING:
                service: str = COLLECTOR
                sent, known = job.state is not JobState.QUEUED, job.collector_job_id is not None
            case JobState.READY | JobState.TRANSCRIBING:
                service = job.transcriber
                sent, known = job.state is JobState.TRANSCRIBING, job.transcriber_job_id is not None
            case _:
                return None
        return Waiting(service, self._reason(job, service, sent=sent, known=known))

    def _reason(self, job: Job, service: str, *, sent: bool, known: bool) -> str:
        """Put the reason into words, with a problem of the service first."""
        noun = _noun(service)
        if service not in self._wakes:
            return f'The {noun} has no configured address'
        seen = self.observations.get(service)
        if seen is None:
            return f'The {noun} has not been checked yet'
        if seen.health.state is not HealthState.UP:
            return f'The {noun} is {seen.health.state}: {seen.health.reason}'
        if sent and not known:
            return f'The {noun} has not confirmed the job yet. After a lost answer, the coordinator looks for the job'
        if sent:
            return f'The {noun} works on the job'
        if service != COLLECTOR and any(
            other.transcriber is job.transcriber for other in self._store.jobs(JobState.TRANSCRIBING)
        ):
            return f'The {noun} has another job'
        if service != COLLECTOR and next(
            other.id for other in self._store.jobs(JobState.READY) if other.transcriber is job.transcriber
        ) != job.id:
            return f'An earlier job goes to the {noun} first'
        return f'The next round sends the job to the {noun}'


def _noun(service: str) -> str:
    """Name a service in a sentence."""
    return COLLECTOR if service == COLLECTOR else f'transcriber {service}'
