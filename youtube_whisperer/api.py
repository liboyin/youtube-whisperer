"""The coordinator's HTTP API, and the process that it runs in (DESIGN "Coordinator API").

The endpoints and the workflow loop share one event loop and one ``Store``. Each call of the store is one
short local transaction, so a cancellation comes either before or after the loop's intent to send a job. No
endpoint calls a service. ``/health`` shows what the loop last saw, so a silent service cannot delay it.
"""

import asyncio
import logging
import os
import signal
import sqlite3
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import Field, ValidationError, WithJsonSchema

from youtube_whisperer.clients import CollectorClient, TranscriberClient
from youtube_whisperer.config import Settings, Transcriber
from youtube_whisperer.responses import (
    DatabaseHealth,
    EntryRequest,
    EntryResult,
    HealthResponse,
    JobList,
    JobResponse,
    ServiceHealth,
)
from youtube_whisperer.store import Conflict, Job, JobState, NotPossibleError, Store, initialize
from youtube_whisperer.submission import Entry, EntryRefusedError, accept
from youtube_whisperer.workflow import COLLECTOR, Workflow

__all__ = ['FATAL_PAUSE_SECONDS', 'STOP_SECONDS', 'Coordinator', 'create_app']

logger = logging.getLogger(__name__)

STOP_SECONDS = 5.0
"""How long shutdown lets the open requests to the services finish. An interrupted send would need a search."""

FATAL_PAUSE_SECONDS = 60.0
"""How long the process stays after the loop has failed. This bounds a restart loop while the database is broken."""

_DESCRIPTION = """
Submit YouTube videos, or media files that are already on the share, and get an SRT beside each of them.

- `POST /jobs` starts the work, and `GET /jobs` shows it.
- When the MP4 and its SRT are both on the share, the work is complete and you can move the files.
- To retry a failed job, submit it again. The failure disappears when the new job succeeds.
- Do not replace a media file while its job runs.
"""


def _end_process() -> None:
    """Ask uvicorn to shut down. Docker then starts the container again."""
    os.kill(os.getpid(), signal.SIGTERM)


class Coordinator:
    """Everything that runs between the start and the end of the service.

    Args:
        settings: The settings of the service.
        clock: Returns the current time as epoch seconds.
        end_process: Ends the process after the loop has failed.
        fatal_pause: How long to wait before that, in seconds.
        stop_requested: Whether the process has been told to end, which it learns before ``stop`` is called.
    """

    def __init__(
        self, settings: Settings, *, clock: Callable[[], float] = time.time,
        end_process: Callable[[], None] = _end_process, fatal_pause: float = FATAL_PAUSE_SECONDS,
        stop_requested: Callable[[], bool] = lambda: False,
    ) -> None:
        """Open the database and prepare the clients. Call it on the event loop, whose thread owns the store."""
        initialize(settings.database)
        self.clock = clock
        self.store = Store(settings.database, clock)
        self.available = frozenset(settings.transcriber_urls)
        self._collector = CollectorClient(settings.collector_url)
        self._transcribers: Mapping[Transcriber, TranscriberClient] = {
            name: TranscriberClient(name, url) for name, url in settings.transcriber_urls.items()
        }
        self.workflow = Workflow(
            self.store, self._collector, self._transcribers, clock, stop_requested=stop_requested,
        )
        self._end_process = end_process
        self._fatal_pause = fatal_pause
        self._loop: asyncio.Task[None] | None = None
        self._ending: asyncio.TimerHandle | None = None

    def start(self) -> None:
        """Start the workflow loop."""
        self._loop = asyncio.create_task(self.workflow.run())
        self._loop.add_done_callback(self._loop_ended)

    def _loop_ended(self, loop: asyncio.Task[None]) -> None:
        """End the process some time after the loop has failed, because no job can move without it."""
        if loop.cancelled() or loop.exception() is None:
            return
        logger.critical(
            'The workflow loop failed; ending the process in %s seconds', self._fatal_pause, exc_info=loop.exception(),
        )
        self._ending = asyncio.get_running_loop().call_later(self._fatal_pause, self._end_process)

    @property
    def loop_running(self) -> bool:
        """Whether the loop runs."""
        return self._loop is not None and not self._loop.done()

    async def stop(self) -> None:
        """Let the open requests finish for a while, and then close everything.

        A request that takes longer is abandoned. The store holds its intent, so the next start continues.
        """
        if self._ending is not None:
            self._ending.cancel()
        if self._loop is not None:
            self.workflow.stop()
            await asyncio.wait([self._loop], timeout=STOP_SECONDS)
            self._loop.cancel()
            await asyncio.gather(self._loop, return_exceptions=True)
        for client in (self._collector, *self._transcribers.values()):
            await client.aclose()
        self.store.close()

    def show(self, job: Job) -> JobResponse:
        """Show a job with what it waits for."""
        return JobResponse.of(job, self.workflow.waiting(job))

    def submit(self, elements: list[object]) -> list[EntryResult]:
        """Accept or refuse each element of a submission on its own."""
        results: list[EntryResult | None] = []
        entries: list[Entry] = []
        for element in elements:
            try:
                entries.append(self._entry(element))
                results.append(None)  # filled below, when the store has decided
            except EntryRefusedError as refusal:
                results.append(EntryResult(accepted=False, job=None, reason=str(refusal)))
        decided = iter(self.store.submit(entries))
        self.workflow.wake()
        return [self._decided(next(decided)) if result is None else result for result in results]

    def _entry(self, element: object) -> Entry:
        """Validate one element.

        Raises:
            EntryRefusedError: If the element is malformed or not acceptable.
        """
        try:
            request = EntryRequest.model_validate(element)
        except ValidationError as error:
            raise EntryRefusedError('; '.join(
                f'{".".join(map(str, problem["loc"])) or "entry"}: {problem["msg"]}' for problem in error.errors()
            )) from None
        return accept(**request.model_dump(), available=self.available)

    def _decided(self, result: Job | Conflict) -> EntryResult:
        """Show what the store decided about one entry."""
        if isinstance(result, Conflict):
            return EntryResult(accepted=False, job=None, reason=(
                f'The job {result.job_id} already works on this video, or on a file with the same SRT'
            ))
        return EntryResult(accepted=True, job=self.show(result), reason=None)

    def health(self) -> HealthResponse:
        """Report the coordinator's own state, and what the loop last saw of each service."""
        try:
            self.store.check()
            database = DatabaseHealth(ok=True, error=None)
        except sqlite3.Error as error:
            database = DatabaseHealth(ok=False, error=str(error))
        return HealthResponse(
            healthy=database.ok and self.loop_running, database=database, loop_running=self.loop_running,
            services={name: self._service(name) for name in (COLLECTOR, *self._transcribers)},
        )

    def _service(self, name: str) -> ServiceHealth:
        """Show the last observation of one service."""
        seen = self.workflow.observations.get(name)
        if seen is None:
            return ServiceHealth(state='unknown', reason=None, warnings=[], checked_at=None, checked_seconds_ago=None)
        return ServiceHealth.model_validate({
            'state': seen.health.state, 'reason': seen.health.reason, 'warnings': seen.health.warnings,
            'checked_at': seen.at, 'checked_seconds_ago': round(self.clock() - seen.at, 1),
        })


def _coordinator(request: Request) -> Coordinator:
    """Return the running coordinator."""
    running: Coordinator = request.app.state.coordinator
    return running


type Running = Annotated[Coordinator, Depends(_coordinator)]

# Each element is validated on its own, so the type accepts anything, and the schema shows what is expected.
type Elements = Annotated[
    list[Annotated[Any, WithJsonSchema(EntryRequest.model_json_schema())]],
    Field(min_length=1),
    Body(examples=[[{'url': 'https://youtu.be/dQw4w9WgXcQ', 'language': 'en-US', 'transcriber': 'mac'}]]),
]
type GiveUp = Annotated[bool, Query(description=(
    'Give up a job that a service has. The service can still finish it, and Azure can still charge for it.'
))]

_UNKNOWN: dict[int | str, dict[str, Any]] = {404: {'description': 'There is no such job.'}}


def create_app(settings: Settings, coordinate: Callable[[Settings], Coordinator] = Coordinator) -> FastAPI:
    """Build the application.

    Args:
        settings: The settings of the service.
        coordinate: Builds the coordinator at startup. Tests replace it to control the clock and the end of
            the process.
    """
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Run the coordinator while the application serves."""
        running = app.state.coordinator = coordinate(settings)
        running.start()
        try:
            yield
        finally:
            await running.stop()

    app = FastAPI(
        title='youtube-whisperer', summary='Coordinate video downloads and transcriptions', description=_DESCRIPTION,
        lifespan=lifespan,
    )
    app.state.settings = settings

    @app.post('/jobs', summary='Submit videos and files')
    async def submit(elements: Elements, running: Running) -> list[EntryResult]:
        """Submit one or more entries. Each one is accepted or refused on its own.

        The answer holds one result for each entry, in the same order, and has status 200 also if every entry
        is refused. Only one job at a time can work on a video, or on files with the same SRT.
        """
        return running.submit(elements)

    @app.get('/jobs', summary='Every job')
    async def list_jobs(running: Running) -> JobList:
        """Every job, in the order of submission. Done and cancelled jobs disappear after about 30 days."""
        return JobList(jobs=[running.show(job) for job in running.store.jobs()])

    @app.get('/jobs/{job_id}', summary='One job', responses=_UNKNOWN)
    async def get_job(job_id: str, running: Running) -> JobResponse:
        """One job, with what it waits for."""
        job = running.store.get(job_id)
        if job is None:
            raise _unknown(job_id)
        return running.show(job)

    @app.delete('/jobs/{job_id}', summary='Cancel or give up a job', responses={
        **_UNKNOWN, 409: {'description': 'The job has ended, or it can only be given up.'},
    })
    async def cancel_job(job_id: str, running: Running, give_up: GiveUp = False) -> JobResponse:
        """Cancel a job that no transcriber has.

        A download that runs still finishes, and the job is `cancelling` until then. With `give_up`, a job that
        a service has ends at once as failed, which frees its video and its transcriber.
        """
        try:
            job = running.store.cancel(job_id, give_up=give_up)
        except NotPossibleError as refusal:
            raise HTTPException(status.HTTP_409_CONFLICT, str(refusal)) from None
        if job is None:
            raise _unknown(job_id)
        running.workflow.wake()
        return running.show(job)

    @app.get('/failures', summary='Failed jobs')
    async def list_failures(running: Running) -> JobList:
        """The failed jobs that you have not cleared and that no later success has settled."""
        return JobList(jobs=[running.show(job) for job in running.store.jobs(JobState.FAILED)])

    @app.delete('/failures', summary='Clear every failure')
    async def clear_failures(running: Running) -> JobList:
        """Delete every failed job, and return what was deleted. The services keep their own records."""
        return JobList(jobs=[running.show(job) for job in running.store.clear_failures()])

    @app.delete('/failures/{job_id}', summary='Clear one failure', responses={
        404: {'description': 'There is no failed job with this ID.'},
    })
    async def clear_failure(job_id: str, running: Running) -> JobResponse:
        """Delete one failed job, and return it."""
        cleared = running.store.clear_failures(job_id)
        if not cleared:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f'Unknown failure {job_id}')
        return running.show(cleared[0])

    @app.get('/health', summary='Health of the coordinator and its services', response_model=HealthResponse, responses={
        503: {'model': HealthResponse, 'description': "The coordinator's own database or loop has failed."},
    })
    async def health(running: Running) -> JSONResponse:
        """The coordinator's own health, and what it last saw of each service. A service that is down gives 200."""
        report = running.health()
        return JSONResponse(
            report.model_dump(mode='json'),
            status_code=status.HTTP_200_OK if report.healthy else status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    return app


def _unknown(job_id: str) -> HTTPException:
    """Return the answer for a job that does not exist."""
    return HTTPException(status.HTTP_404_NOT_FOUND, f'Unknown job {job_id}')
