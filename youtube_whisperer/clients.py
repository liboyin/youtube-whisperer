"""Call the collector and the transcribers, and turn their answers into typed results (DESIGN "Workflow of a job").

The workflow never sees HTTP. It gets one of the results below, and each result says what is known:

- ``NotReceived``: the connection failed before the request left, so the service has nothing.
- ``Unclear``: the service may have received a submission, but gave no readable answer.
- ``Unavailable``: a read failed. What was known before stays valid.
- ``Unexpected``: the service answered in a way that breaks its contract.

The contracts are those of ``youtube-collector`` at ``ad7a973`` and of ``media-transcriber`` at ``c1748a4``.
Unknown fields are ignored, so that a service can add some. A missing or a wrong field that is used here
gives ``Unexpected``.
"""

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Self

import httpx2
from pydantic import BaseModel, Field, ValidationError

from youtube_whisperer.config import Transcriber
from youtube_whisperer.store import Captions, SrtOrigin
from youtube_whisperer.submission import EntryRefusedError, Language, media_path, srt_path, video_id_in_name

__all__ = [
    'Accepted', 'CollectorClient', 'Downloaded', 'Ended', 'Failed', 'Health', 'HealthState', 'NotFound', 'NotReceived',
    'Read', 'Refused', 'Running', 'Submitted', 'Transcribed', 'TranscriberClient', 'Unavailable', 'Unclear',
    'Unexpected', 'UnknownJob',
]

CAPTION_CANDIDATES: Mapping[Language, tuple[str, ...]] = {
    Language.EN_US: ('en-US', 'en'),
    Language.ZH_CN: ('zh-CN', 'zh-Hans', 'zh'),
}
"""What to ask the collector for. It has no fallback to a shorter tag, so the list holds the broader ones."""

ENGINES: Mapping[Transcriber, str] = {
    Transcriber.MAC: 'mlx-whisper',
    Transcriber.CUDA: 'faster-whisper',
    Transcriber.AZURE: 'azure-speech',
}
"""The one engine that each transcriber must run, so that a wrong address cannot start a paid job."""

CONNECT_SECONDS = 5.0
READ_SECONDS = 15.0
DEADLINE_SECONDS = 30.0
"""The whole request. A read timeout alone never ends an answer that arrives byte by byte."""

_MAX_REASON = 1000
_JOB_ID = re.compile(r'^[A-Za-z0-9_-]{1,100}\z')


@dataclass(frozen=True)
class Accepted:
    """The service has the job under this ID. The job can have ended already."""

    job_id: str


@dataclass(frozen=True)
class NotReceived:
    """The request certainly never reached the service."""

    reason: str


@dataclass(frozen=True)
class Unclear:
    """The service may have the job, but its answer was lost or cannot be read."""

    reason: str


@dataclass(frozen=True)
class Refused:
    """The service refused the request as invalid, for this reason."""

    reason: str


@dataclass(frozen=True)
class Unavailable:
    """The service did not answer a read. The job can still be there."""

    reason: str


@dataclass(frozen=True)
class Unexpected:
    """The answer breaks the contract of the service."""

    reason: str


@dataclass(frozen=True)
class UnknownJob:
    """The service says that it has no job with this ID."""


@dataclass(frozen=True)
class NotFound:
    """The transcriber lists no job with the submission ID."""


@dataclass(frozen=True)
class Running:
    """The job has not ended."""


@dataclass(frozen=True)
class Ended:
    """The collector lists no unfinished job for the video."""


@dataclass(frozen=True)
class Failed:
    """The job failed at the service, for this reason."""

    reason: str


@dataclass(frozen=True)
class Downloaded:
    """The media is on the share, and the captions are as reported."""

    media_path: str
    captions: Captions


@dataclass(frozen=True)
class Transcribed:
    """The SRT is on the share."""

    srt_path: str
    origin: SrtOrigin


type Submitted = Accepted | NotReceived | Unclear | Refused | Unexpected
"""What a submission can give."""

type Read = Running | Failed | UnknownJob | Unavailable | Unexpected
"""What reading a job can give, beside its success."""


class HealthState(StrEnum):
    """The state of a service (DESIGN "Coordinator API")."""

    UP = 'up'
    PAUSED = 'paused'
    UNHEALTHY = 'unhealthy'
    DOWN = 'down'


@dataclass(frozen=True)
class Health:
    """What a service reports about itself.

    Attributes:
        state: Whether new work can go there.
        reason: Why not, for every state but ``up``.
        warnings: Sentences for the user, such as those of the collector about cookies.
        right_engine: Whether a transcriber runs exactly the engine that its name promises. False also if the
            service gave no readable answer.
    """

    state: HealthState
    reason: str | None = None
    warnings: tuple[str, ...] = ()
    right_engine: bool = False


# The parts of the answers that the coordinator uses.


class _Failure(BaseModel):
    category: str
    message: str


class _Target(BaseModel):
    type: str
    id: str


class _Media(BaseModel):
    outcome: Literal['downloaded', 'existing', 'failed'] | None
    path: str | None


class _Track(BaseModel):
    code: str
    kind: str


class _Captions(BaseModel):
    outcome: Literal['downloaded', 'existing', 'unavailable', 'error', 'failed'] | None
    path: str | None
    track: _Track | None


class _Item(BaseModel):
    video_id: str
    state: Literal['queued', 'running', 'done', 'failed']
    media: _Media | None = None
    captions: _Captions | None = None


class _Download(BaseModel):
    id: str = Field(pattern=_JOB_ID)
    kind: str
    target: _Target
    state: Literal['queued', 'expanding', 'running', 'finished']
    items: list[_Item]
    failures: list[_Failure]


class _DownloadList(BaseModel):
    jobs: list[_Download]


class _Transcription(BaseModel):
    id: str = Field(pattern=_JOB_ID)
    submission_id: str | None
    path: str
    state: Literal['queued', 'running', 'done', 'failed']
    outcome: Literal['transcribed', 'existing'] | None
    srt_path: str | None
    failure: _Failure | None


class _TranscriptionList(BaseModel):
    jobs: list[_Transcription]


class _Error(BaseModel):
    detail: str


class _DatabaseReport(BaseModel):
    ok: bool


class _StagingReport(BaseModel):
    ok: bool
    paused: bool


class _EngineReport(BaseModel):
    name: str


class _HealthReport(BaseModel):
    healthy: bool
    database: _DatabaseReport
    staging: _StagingReport
    warnings: list[str] = []


class _TranscriberReport(_HealthReport):
    engines: list[_EngineReport]


class _Service:
    """One service at one address, with the rules that both kinds share."""

    def __init__(self, base_url: str, *, deadline: float = DEADLINE_SECONDS) -> None:
        """Prepare the client. It opens no connection before the first request."""
        self._deadline = deadline
        self._http = httpx2.AsyncClient(
            base_url=base_url,
            timeout=httpx2.Timeout(READ_SECONDS, connect=CONNECT_SECONDS),
            # A new connection for each request. An idle one can die unnoticed, and the next request
            # would then look unclear although it never left.
            limits=httpx2.Limits(max_keepalive_connections=0),
            follow_redirects=False,
            trust_env=False,  # no proxy between services of one LAN
        )

    async def aclose(self) -> None:
        """Close the client."""
        await self._http.aclose()

    async def __aenter__(self) -> Self:
        """Return the client, which closes on exit."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Close the client."""
        await self.aclose()

    async def _submit(
        self, path: str, body: Mapping[str, object],
    ) -> httpx2.Response | NotReceived | Unclear | Refused | Unexpected:
        """Send a submission. A response is returned only with a 2xx status."""
        try:
            async with asyncio.timeout(self._deadline):
                response = await self._http.post(path, json=body)
        except (httpx2.ConnectError, httpx2.ConnectTimeout) as error:
            return NotReceived(_describe(error))
        except (httpx2.HTTPError, TimeoutError) as error:
            return Unclear(_describe(error))
        if response.is_success:
            return response
        if response.status_code == 422:
            return Refused(_refusal(response))
        if response.is_server_error:
            return Unclear(f'The service answered with status {response.status_code}')
        return Unexpected(f'The service answered a submission with status {response.status_code}')

    async def _get_job[M: BaseModel](self, job_id: str, model: type[M]) -> M | Unavailable | Unexpected | UnknownJob:
        """Read one job. Only the service's own 404 counts as an unknown job."""
        unknown = _Error(detail=f'Unknown job {job_id}')
        return await self._get(f'/jobs/{job_id}', model, missing=unknown) or UnknownJob()

    async def _get_list[M: BaseModel](self, model: type[M]) -> M | Unavailable | Unexpected:
        """Read the list of jobs."""
        listed = await self._get('/jobs', model)
        assert listed is not None  # only a job can be missing
        return listed

    async def _get[M: BaseModel](
        self, path: str, model: type[M], *, missing: _Error | None = None,
    ) -> M | Unavailable | Unexpected | None:
        """Read one resource, or return None for a 404 with exactly the body ``missing``."""
        try:
            async with asyncio.timeout(self._deadline):
                response = await self._http.get(path)
        except (httpx2.HTTPError, TimeoutError) as error:
            return Unavailable(_describe(error))
        if response.is_server_error:
            return Unavailable(f'The service answered with status {response.status_code}')
        try:
            if response.status_code == 404 and _Error.model_validate_json(response.content) == missing:
                return None
            if response.status_code == 200:
                return model.model_validate_json(response.content)
        except ValidationError as error:
            return Unexpected(_unreadable(error))
        return Unexpected(f'The service answered a read with status {response.status_code}')

    async def _report[M: _HealthReport](self, model: type[M]) -> M | Health:
        """Read ``/health``, whose body is the same with status 200 and 503."""
        try:
            async with asyncio.timeout(self._deadline):
                response = await self._http.get('/health')
        except (httpx2.HTTPError, TimeoutError) as error:
            return Health(HealthState.DOWN, _describe(error))
        if response.status_code not in (200, 503):
            return Health(HealthState.UNHEALTHY, f'The health check answered with status {response.status_code}')
        try:
            report = model.model_validate_json(response.content)
        except ValidationError as error:
            return Health(HealthState.UNHEALTHY, _unreadable(error))
        if report.healthy != (response.status_code == 200):
            return Health(HealthState.UNHEALTHY, 'The status and the body of the health check contradict each other')
        return report


class CollectorClient(_Service):
    """The client of ``youtube-collector``."""

    async def submit(self, video_id: str, language: Language, *, ignore_captions: bool) -> Submitted:
        """Submit one video, with its captions unless they are to be ignored."""
        body: dict[str, object] = {'url': f'https://www.youtube.com/watch?v={video_id}'}
        if not ignore_captions:
            body['languages'] = CAPTION_CANDIDATES[language]
        response = await self._submit(f'/jobs/{_kind(ignore_captions)}', body)
        if not isinstance(response, httpx2.Response):
            return response
        try:
            job = _Download.model_validate_json(response.content)
        except ValidationError as error:
            return Unclear(_unreadable(error))
        return _mismatch(job, video_id, ignore_captions) or Accepted(job.id)

    async def read(self, job_id: str, video_id: str, *, ignore_captions: bool) -> Downloaded | Read:
        """Read a job. The state of its one item decides first, and the captions only after that."""
        job = await self._get_job(job_id, _Download)
        if not isinstance(job, _Download):
            return job
        mismatch = Unexpected('The answer is about another job') if job.id != job_id else (
            _mismatch(job, video_id, ignore_captions))
        if mismatch is not None or job.state != 'finished':
            return mismatch or Running()
        if len(job.items) != 1 or job.items[0].video_id != video_id:
            return Unexpected('The finished job does not hold exactly the one video')
        [item] = job.items
        reasons = _short('; '.join(f'{failure.category}: {failure.message}' for failure in job.failures))
        if item.state == 'failed':
            return Failed(reasons or 'The collector reports a failure. Its details are no longer available')
        if item.state != 'done' or item.media is None or item.media.outcome not in ('downloaded', 'existing'):
            return Unexpected('The finished job holds an item without a result')
        media = _checked_media(item.media.path, video_id)
        captions = _checked_captions(item.captions, video_id, ignore_captions, reasons)
        if media is None or captions is None:
            return Unexpected('The finished job names no usable file')
        return Downloaded(media, captions)

    async def unfinished(self, video_id: str) -> Running | Ended | Unavailable | Unexpected:
        """Ask whether any job for a video still runs, for a job whose ID the coordinator never learned."""
        listed = await self._get_list(_DownloadList)
        if not isinstance(listed, _DownloadList):
            return listed
        running = any(
            job.state != 'finished' and job.target.type == 'video' and job.target.id == video_id for job in listed.jobs
        )
        return Running() if running else Ended()

    async def health(self) -> Health:
        """Read the state of the collector and its warnings."""
        report = await self._report(_HealthReport)
        return report if isinstance(report, Health) else _health(report, None)


class TranscriberClient(_Service):
    """The client of one deployment of ``media-transcriber``.

    Args:
        name: The transcriber that the address belongs to. It decides which engine must run there.
        base_url: The address.
        deadline: The longest time of one request, in seconds.
    """

    def __init__(self, name: Transcriber, base_url: str, *, deadline: float = DEADLINE_SECONDS) -> None:
        """Prepare the client. It opens no connection before the first request."""
        super().__init__(base_url, deadline=deadline)
        self._engine = ENGINES[name]

    async def submit(self, path: str, language: Language, submission_id: str) -> Submitted:
        """Submit one media file under a label. The deployment's default profile applies.

        Never call it twice for one label. The transcriber would run, and could bill, a second job.
        """
        response = await self._submit('/jobs', {'path': path, 'language': language, 'submission_id': submission_id})
        if not isinstance(response, httpx2.Response):
            return response
        try:
            job = _Transcription.model_validate_json(response.content)
        except ValidationError as error:
            return Unclear(_unreadable(error))
        if job.submission_id != submission_id:
            return Unclear('The answer shows another submission ID')
        return Accepted(job.id) if job.path == path else Unexpected('The answer is about another file')

    async def find(self, path: str, submission_id: str) -> Accepted | NotFound | Unavailable | Unexpected:
        """Search the job list for a label, after an answer was lost. This starts nothing."""
        listed = await self._get_list(_TranscriptionList)
        if not isinstance(listed, _TranscriptionList):
            return listed
        for job in listed.jobs:
            if job.submission_id == submission_id:
                return Accepted(job.id) if job.path == path else Unexpected('The job found is about another file')
        return NotFound()

    async def read(self, job_id: str, path: str) -> Transcribed | Read:
        """Read a job."""
        job = await self._get_job(job_id, _Transcription)
        if not isinstance(job, _Transcription):
            return job
        if job.id != job_id or job.path != path:
            return Unexpected('The answer is about another job')
        if job.state in ('queued', 'running'):
            return Running()
        if job.state == 'failed':
            if job.failure is None:
                return Failed('The transcriber reports a failure. Its details are no longer available')
            return Failed(_short(f'{job.failure.category}: {job.failure.message}'))
        if job.outcome is None or job.srt_path != srt_path(path):
            return Unexpected('The finished job does not name the SRT of its file')
        return Transcribed(job.srt_path, SrtOrigin(job.outcome))

    async def health(self) -> Health:
        """Read the state of the transcriber, and check that exactly the right engine runs there."""
        report = await self._report(_TranscriberReport)
        if isinstance(report, Health):
            return report
        engines = [engine.name for engine in report.engines]
        if engines != [self._engine]:
            return Health(HealthState.UNHEALTHY, _short(
                f'The service runs {", ".join(engines) or "no engine"} instead of {self._engine}',
            ))
        return _health(report, self._engine)


def _kind(ignore_captions: bool) -> str:
    """Return the collector's kind of job, which is also the name of its endpoint."""
    return 'videos' if ignore_captions else 'videos-with-captions'


def _mismatch(job: _Download, video_id: str, ignore_captions: bool) -> Unexpected | None:
    """Check that a job of the collector is the one that was asked for."""
    if (job.target.type, job.target.id, job.kind) == ('video', video_id, _kind(ignore_captions)):
        return None
    return Unexpected('The answer is about another video or another kind of job')


def _published(path: str | None, video_id: str, suffix: str) -> str | None:
    """Return a path that can be the collector's file of this video, or None.

    The collector publishes a single video at the staging root as ``<video ID> - <title>``. The title can
    differ between the MP4 and an older SRT, so it is not compared.
    """
    return path if path and video_id_in_name(path) == video_id and path.endswith(suffix) else None


def _checked_media(path: str | None, video_id: str) -> str | None:
    """Return the MP4 of this video if the transcriber will accept its path as it is, or None."""
    published = _published(path, video_id, '.mp4')
    try:
        return published if published is not None and media_path(published) == published else None
    except EntryRefusedError:
        return None


def _checked_captions(captions: _Captions | None, video_id: str, ignored: bool, reasons: str) -> Captions | None:
    """Turn the captions of a successful item into the store's form, or return None if they break the contract."""
    if ignored:
        return Captions()
    match captions:
        case _Captions(outcome='downloaded' | 'existing' as outcome, path=path, track=track) if (
                _published(path, video_id, '.srt')):
            return Captions(
                origin=SrtOrigin(outcome), path=path, track=None if track is None else track.code,
                kind=None if track is None else track.kind,
            )
        case _Captions(outcome='unavailable'):
            return Captions()
        case _Captions(outcome='error'):
            return Captions(error=reasons or 'The caption service failed. The details are no longer available')
    return None


def _health(report: _HealthReport, engine: str | None) -> Health:
    """Turn a readable report into a state."""
    warnings, right = tuple(report.warnings), engine is not None
    if report.healthy:
        return Health(HealthState.UP, warnings=warnings, right_engine=right)
    if report.staging.paused:
        return Health(HealthState.PAUSED, 'The service does not see its staging marker', warnings, right)
    if not report.database.ok:
        reason = 'The database of the service fails'
    elif not report.staging.ok:
        reason = 'The service has not checked the staging share recently'
    else:
        reason = 'The service reports a problem with its worker or its engine'
    return Health(HealthState.UNHEALTHY, reason, warnings, right)


def _describe(error: Exception) -> str:
    """Name a transport error. Some of them have no text."""
    return _short(f'{type(error).__name__}: {error}'.rstrip(': '))


def _unreadable(error: ValidationError) -> str:
    """Name the first field that breaks the contract, without repeating the answer."""
    first = error.errors(include_url=False, include_input=False)[0]
    return _short(f'The answer cannot be read: {".".join(map(str, first["loc"])) or "body"}: {first["msg"]}')


def _refusal(response: httpx2.Response) -> str:
    """Return the reasons in a 422 answer, which FastAPI gives as a text or as a list of errors."""
    try:
        detail = response.json()['detail']
        text = detail if isinstance(detail, str) else '; '.join(str(error['msg']) for error in detail)
    except (ValueError, KeyError, TypeError):
        text = ''
    return _short(text or 'The service refused the request without a reason')


def _short(text: str) -> str:
    """Bound a text that a service supplied, because it is stored and shown."""
    return text if len(text) <= _MAX_REASON else text[:_MAX_REASON - 1] + '…'
