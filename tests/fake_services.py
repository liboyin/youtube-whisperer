"""Fakes of the two services over real HTTP, with their state machines and the shape of their answers.

They imitate `youtube-collector` at `ad7a973` and `media-transcriber` at `c1748a4`: the fields of a job, the order
in which files appear, and what each read can show. That transcriber has no Azure engine yet. The engine name, the
locales and the failure categories of Azure follow the draft `10cf011` of T27 there. A job takes one step whenever
it is read, so a test needs no clock. Everything that can cost money or traffic is counted.
"""

import contextlib
import copy
import json
import threading
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler

WAIT_SECONDS = 20.0
NOW = '2026-12-26T12:00:00Z'


class FakeService:
    """What both services share: the job list, the outages and the HTTP layer.

    Attributes:
        away: Whether the service answers nothing.
        paused: Whether it does not see the share, as `/health` reports.
        busy: Whether jobs stay as they are, instead of taking a step when they are read.
        health_gate: Cleared by a test to hold back the answers of `/health`.
        answer_gate: Cleared by a test to hold back the answers to submissions. The job exists by then.
        health_asked: Set once `/health` was asked.
        received: Set once a submission has created a job.
        submissions: Every accepted submission, also after `forget_last`.
    """

    def __init__(self, share):
        """Start idle and healthy, on a share: the set of the files that exist."""
        self.share, self.jobs, self.submissions = share, [], []
        self.away = self.paused = self.busy = False
        self.health_gate, self.answer_gate = threading.Event(), threading.Event()
        self.health_gate.set()
        self.answer_gate.set()
        self.health_asked, self.received = threading.Event(), threading.Event()
        self.lock = threading.Lock()

    def open_gates(self):
        """Let every held answer go, so that no request outlives its test."""
        self.health_gate.set()
        self.answer_gate.set()

    def forget_last(self):
        """Lose the newest job, and keep the earlier ones."""
        with self.lock:
            self.jobs.pop()

    def handler(self):
        """Return the request handler of this service."""
        fake = self

        class Handler(BaseHTTPRequestHandler):
            """Route the requests that the coordinator makes, and answer 404 to the others."""

            def reply(self, status, body):
                raw = json.dumps(body).encode()
                with contextlib.suppress(OSError):  # the coordinator can have been killed meanwhile
                    self.send_response(status)
                    self.send_header('Content-Length', str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            def do_GET(self):
                if fake.away:
                    self.close_connection = True
                elif self.path == '/health':
                    fake.health_asked.set()
                    fake.health_gate.wait(WAIT_SECONDS)
                    body = fake.health()
                    self.reply(200 if body['healthy'] else 503, body)
                elif self.path == '/jobs':
                    self.reply(200, {'jobs': fake.read()})
                else:
                    job_id = self.path.removeprefix('/jobs/')
                    found = fake.read(job_id)
                    self.reply(*((200, found[0]) if found else (404, {'detail': f'Unknown job {job_id}'})))

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if fake.away:
                    self.close_connection = True
                    return
                with fake.lock:
                    job = fake.accept(self.path, body)
                    fake.jobs.append(job)
                    fake.submissions.append(body)
                    answer = copy.deepcopy(job)
                fake.received.set()
                fake.answer_gate.wait(WAIT_SECONDS)
                self.reply(202, answer)

            def log_message(self, format, *args):
                """Keep request logs out of the test's streams."""

        return Handler

    def read(self, job_id=None):
        """Return every job, or the one with an ID, after each of them has taken a step."""
        with self.lock:
            chosen = [job for job in self.jobs if job_id in (None, job['id'])]
            shown = copy.deepcopy(chosen)
            if not self.busy and not self.paused:
                for job in chosen:
                    self.step(job)
            return shown

    def report(self):
        """Return the part of `/health` that both services have."""
        return {
            'healthy': not self.paused, 'database': {'ok': True, 'error': None},
            'staging': {
                'ok': not self.paused, 'marker_present': not self.paused, 'checked_seconds_ago': 0.1,
                'paused': self.paused,
            },
        }


@dataclass
class Video:
    """What YouTube offers for a video, and the step in which the collector fails: `download` or `publication`."""

    title: str = 'Title'
    captions: str = 'unavailable'
    kind: str = 'manual'
    fails: str | None = None


class FakeCollector(FakeService):
    """`youtube-collector`: a job is queued, then running, then finished, with one item for a video."""

    def __init__(self, share):
        """Offer an ordinary video without captions for every ID, until a test sets another one."""
        super().__init__(share)
        self.videos = {}

    def health(self):
        """Return `/health`."""
        return {
            **self.report(), 'activity': {'step': 'idle', 'uses_share': True, 'seconds': 0.1},
            'threads': {'worker': True}, 'yt_dlp_version': '2026.12.20',
        }

    def accept(self, path, body):
        """Create a job for a watch URL."""
        kind, video_id, job_id = path.removeprefix('/jobs/'), body['url'].partition('?v=')[2], uuid.uuid4().hex
        assert kind == ('videos-with-captions' if 'languages' in body else 'videos')
        item = {
            'id': uuid.uuid4().hex, 'job_id': job_id, 'position': 0, 'video_id': video_id, 'title': None,
            'state': 'queued', 'media': {'outcome': None, 'path': None}, 'created_at': NOW, 'updated_at': NOW,
        }
        if 'languages' in body:
            item['captions'] = {'outcome': None, 'path': None, 'track': None}
        return {
            'id': job_id, 'kind': kind, 'url': body['url'], 'target': {'type': 'video', 'id': video_id},
            'languages': body.get('languages'), 'state': 'queued', 'playlist_title': None, 'created_at': NOW,
            'updated_at': NOW, 'items': [item], 'failures': [],
        }

    def step(self, job):
        """Move a job one state further.

        As in the collector (C57), the captions come after the download and before the publication of the MP4. So
        only a failed publication can leave an SRT.
        """
        [item] = job['items']
        if job['state'] == 'queued':
            job['state'] = item['state'] = 'running'
            return
        if job['state'] == 'finished':
            return
        video = self.videos.get(item['video_id'], Video())
        stem = f'{item["video_id"]} - {video.title}'
        job['state'], item['title'] = 'finished', video.title
        if 'captions' in item and video.fails != 'download':
            item['captions'] = self._captions(job, item, video, f'{stem}.srt')
        if video.fails:
            item['state'] = 'failed'
            category, message = {
                'download': ('internal', 'HTTP Error 403: Forbidden'),
                'publication': ('filesystem', 'No space left on device'),
            }[video.fails]
            self._fail(job, item, 'media', category, message)
            item['media'] = {'outcome': 'failed', 'path': None}
        else:
            item['state'] = 'done'
            media = f'{stem}.mp4'
            item['media'] = {'outcome': 'existing' if media in self.share else 'downloaded', 'path': media}
            self.share.add(media)

    def _captions(self, job, item, video, path):
        """Return the captions of an item, published or not."""
        if path in self.share:
            return {'outcome': 'existing', 'path': path, 'track': None}
        if video.captions != 'downloaded':
            if video.captions == 'error':
                self._fail(job, item, 'captions', 'blocked', 'HTTP Error 429: Too Many Requests')
            return {'outcome': video.captions, 'path': None, 'track': None}
        self.share.add(path)
        return {'outcome': 'downloaded', 'path': path, 'track': {'code': job['languages'][-1], 'kind': video.kind}}

    def _fail(self, job, item, phase, category, message):
        """Record a failure of an item."""
        job['failures'].append({
            'id': uuid.uuid4().hex, 'created_at': NOW, 'job_id': job['id'], 'job_kind': job['kind'],
            'item_id': item['id'], 'url': job['url'], 'video_id': item['video_id'], 'playlist_id': None,
            'playlist_title': None, 'phase': phase, 'category': category, 'message': message,
        })


@dataclass
class Failure:
    """How a transcription fails. The user of the transcriber can have cleared its record since."""

    category: str = 'service'
    message: str = 'EngineServiceError: Azure Speech ended the recognition with ServiceTimeout'
    cleared: bool = False


class FakeTranscriber(FakeService):
    """`media-transcriber` with one engine: a job is queued, then running, then done or failed.

    Attributes:
        failures: How the transcription of a path fails.
        most_unfinished: The most jobs that were unfinished at the same time.
        runs: The path of each run of the engine, which is what Azure bills.
    """

    def __init__(self, share, engine):
        """Transcribe everything, until a test sets a failure."""
        super().__init__(share)
        self.engine, self.failures, self.most_unfinished, self.runs = engine, {}, 0, []

    def health(self):
        """Return `/health`."""
        report = self.report()
        report['staging']['stale'] = False
        return {
            **report,
            'worker': {
                'alive': True, 'activity': 'idle', 'job_id': None, 'touches_share': True, 'activity_seconds': 0.1,
                'progress_seconds_ago': 0.1, 'resident_profile': None,
            },
            'platform': 'linux', 'profiles': ['p'], 'default_profile': 'p',
            'engines': [{'name': self.engine, 'version': '1.0', 'accelerator_available': True}],
        }

    def accept(self, path, body):
        """Create a job. A repeated label creates a second one, because it is only a label (M37)."""
        assert path == '/jobs' and set(body) == {'path', 'language', 'submission_id'}
        unfinished = sum(job['state'] in ('queued', 'running') for job in self.jobs)
        self.most_unfinished = max(self.most_unfinished, unfinished + 1)
        return {
            'id': uuid.uuid4().hex, 'submission_id': str(uuid.UUID(body['submission_id'])), 'path': body['path'],
            'language': body['language'], 'engine_language': body['language'], 'profile': 'p', 'state': 'queued',
            'phase': None, 'outcome': None, 'srt_path': None,
            'durations': dict.fromkeys(('queue_wait', 'model_load', 'decoding', 'transcription', 'publication')),
            'created_at': NOW, 'started_at': None, 'finished_at': None, 'updated_at': NOW, 'failure': None,
        }

    def step(self, job):
        """Move a job one state further. An existing SRT or a missing file ends it before the engine runs."""
        srt = f'{job["path"].rpartition(".")[0]}.srt'
        if job['state'] == 'queued':
            job.update(state='running', phase='staging', started_at=NOW)
            if srt in self.share:
                job.update(state='done', outcome='existing', srt_path=srt, finished_at=NOW)
            elif job['path'] not in self.share:
                self._fail(job, Failure('missing', 'MediaNotFoundError: The media file does not exist'))
            else:
                job['phase'] = 'transcription'
                self.runs.append(job['path'])
        elif job['state'] == 'running':
            if job['path'] in self.failures:
                self._fail(job, self.failures[job['path']])
            else:
                self.share.add(srt)
                job.update(state='done', phase='publication', outcome='transcribed', srt_path=srt, finished_at=NOW)

    def _fail(self, job, failure):
        """End a job with a failure, whose record can be gone."""
        job.update(state='failed', finished_at=NOW, failure=None if failure.cleared else {
            'id': uuid.uuid4().hex, 'created_at': NOW, 'job_id': job['id'], 'path': job['path'], 'profile': 'p',
            'phase': job['phase'], 'category': failure.category, 'message': failure.message,
        })
