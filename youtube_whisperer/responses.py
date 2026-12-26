"""The models of the HTTP API, which describe every field on ``/docs`` (DESIGN "Coordinator API")."""

from datetime import UTC, datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field

from youtube_whisperer.store import Job, JobState, SrtOrigin
from youtube_whisperer.workflow import Waiting

__all__ = ['DatabaseHealth', 'EntryRequest', 'EntryResult', 'HealthResponse', 'JobList', 'JobResponse', 'ServiceHealth']


class EntryRequest(BaseModel):
    """One video or one file to work on."""

    # The literals repeat the enumerations, so that the schema of an entry needs no reference to another one.
    model_config = ConfigDict(extra='forbid')

    url: str | None = Field(default=None, description='The URL of a single YouTube video. Give either this or `path`.')
    path: str | None = Field(default=None, description=(
        'A media file that is already on the share, relative to the staging root and spelled as the share spells it.'
    ))
    language: Literal['en-US', 'zh-CN'] = Field(description='The language that is spoken.')
    transcriber: Literal['mac', 'cuda', 'azure'] = Field(description=(
        'The machine that transcribes, if a transcription is needed. The job never moves to another one. '
        '`azure` costs money.'
    ))
    ignore_captions: bool = Field(default=False, description=(
        'Do not fetch captions from YouTube, for a URL only. An SRT that is already on the share still wins.'
    ))


class _Response(BaseModel):
    """A response whose fields are exactly those declared."""

    model_config = ConfigDict(extra='forbid')


class WaitingResponse(_Response):
    """What an active job waits for."""

    service: str = Field(description='`collector`, or the name of the transcriber.')
    reason: str = Field(description='The reason in words.')


class CaptionsResponse(_Response):
    """What the collector reported about the captions of the video."""

    track: str | None = Field(description="YouTube's language code of the captions that were downloaded.")
    kind: str | None = Field(description='Whether a person made them (`manual`) or YouTube did (`generated`).')
    error: str | None = Field(description='Why they could not be fetched. The video then goes to its transcriber.')


class JobResponse(_Response):
    """One job. Paths are relative to the staging root, and repeat what the services reported."""

    id: str = Field(description="The job's ID, for the other endpoints.")
    state: JobState = Field(description=(
        '`queued`: waits for the collector. `downloading`: at the collector. `ready`: waits for its transcriber. '
        '`transcribing`: at the transcriber. `cancelling`: cancelled, while the collector still finishes. '
        '`done`, `failed` and `cancelled` are final.'
    ))
    waiting_for: WaitingResponse | None = Field(description='What an active job waits for. Null for a final state.')
    can: Literal['cancel', 'give_up'] | None = Field(description=(
        'What `DELETE /jobs/{id}` can do. `give_up` needs `?give_up=true`, and the service can still finish the job.'
    ))
    url: str | None = Field(description='The video, for a job that started with a URL.')
    language: str = Field(description='The language that is spoken.')
    transcriber: str = Field(description='The machine that the job names.')
    ignore_captions: bool = Field(description='Whether captions of YouTube are skipped.')
    media_path: str | None = Field(description='The media file, once it is known.')
    srt_path: str | None = Field(description='The SRT, once a service has reported it.')
    srt_origin: SrtOrigin | None = Field(description=(
        'Where the SRT of a `done` job came from. An `existing` one was there before, in an unknown language.'
    ))
    captions: CaptionsResponse = Field(description=(
        'What the collector reported about captions. All null without a report.'
    ))
    error: str | None = Field(description='Why a `failed` job failed.')
    created_at: datetime = Field(description='When the job was submitted, in UTC.')
    updated_at: datetime = Field(description='When the job last changed.')
    finished_at: datetime | None = Field(description='When the job ended.')

    @classmethod
    def of(cls, job: Job, waiting: Waiting | None) -> Self:
        """Show a job of the store."""
        if job.state in (JobState.QUEUED, JobState.DOWNLOADING, JobState.READY):
            can: Literal['cancel', 'give_up'] | None = 'cancel'
        else:
            can = 'give_up' if job.state in (JobState.CANCELLING, JobState.TRANSCRIBING) else None
        # Before that, the store holds only the path that the job has reserved.
        reported = job.state in (JobState.DONE, JobState.CANCELLED)
        return cls(
            id=job.id, state=job.state, can=can,
            waiting_for=None if waiting is None else WaitingResponse(service=waiting.service, reason=waiting.reason),
            url=None if job.video_id is None else f'https://www.youtube.com/watch?v={job.video_id}',
            language=job.language, transcriber=job.transcriber, ignore_captions=job.ignore_captions,
            media_path=job.media_path, srt_path=job.srt_path if reported else None, srt_origin=job.origin,
            captions=CaptionsResponse(track=job.captions.track, kind=job.captions.kind, error=job.captions.error),
            error=job.error, created_at=_time(job.created_at), updated_at=_time(job.updated_at),
            finished_at=None if job.finished_at is None else _time(job.finished_at),
        )


class EntryResult(_Response):
    """The answer to one entry, at the position of the entry."""

    accepted: bool = Field(description='Whether a job was created.')
    job: JobResponse | None = Field(description='The new job, if the entry was accepted.')
    reason: str | None = Field(description='Why the entry was refused.')


class JobList(_Response):
    """Jobs in the order of their submission."""

    jobs: list[JobResponse] = Field(description='The jobs.')


class DatabaseHealth(_Response):
    """Whether the job records can be read and written."""

    ok: bool = Field(description='Whether the database works.')
    error: str | None = Field(description='The error of the database, if it does not.')


class ServiceHealth(_Response):
    """What the coordinator last saw of one service."""

    state: Literal['up', 'paused', 'unhealthy', 'down', 'unknown'] = Field(description=(
        '`paused`: it does not see the share. `unhealthy`: it answers, but reports a problem or runs the wrong engine. '
        '`down`: it does not answer. `unknown`: not checked since the start.'
    ))
    reason: str | None = Field(description='Why the service is not up.')
    warnings: list[str] = Field(description='Warnings of the service, such as those about expired YouTube cookies.')
    checked_at: datetime | None = Field(description='When the coordinator last checked the service, in UTC.')
    checked_seconds_ago: float | None = Field(description='How old that observation is.')


class HealthResponse(_Response):
    """The coordinator's own health, and that of each configured service. 200 and 503 carry the same body."""

    healthy: bool = Field(description='Whether the coordinator itself works. A problem of a service does not count.')
    database: DatabaseHealth = Field(description='The job records.')
    loop_running: bool = Field(description='Whether the loop runs that moves the jobs.')
    services: dict[str, ServiceHealth] = Field(description='The collector, and each transcriber that has an address.')


def _time(seconds: float) -> datetime:
    """Convert epoch seconds to a time in UTC."""
    return datetime.fromtimestamp(seconds, UTC)
