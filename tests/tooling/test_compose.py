"""Render the Compose files with the standalone Compose CLI, which needs no Docker daemon.

Each rendering runs in a test-owned copy beside a synthetic ``.env`` that also holds settings of the
old system. The tests show that none of these reaches a container (DESIGN "Switch-over").
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PRODUCTION = 'docker-compose.yaml'
DEV = '.devcontainer/docker-compose.devcontainer.yaml'
RENDER_TIMEOUT_SECONDS = 30
# Values that only the old system uses. The marker makes a leak visible anywhere in the output.
OLD_ENV = ''.join(f'{name}=/leak-marker\n' for name in (
    'AZURE_SPEECH_API_KEY', 'AZURE_SERVICE_REGION', 'ASSETS_DIR', 'FIREFOX_PROFILE_DIR', 'WHISPER_MODELS_VOLUME',
    'REDIS_HOST',
))
NEW_ENV = (
    'COORDINATOR_COLLECTOR_URL=http://192.0.2.1:8000\n'
    'COORDINATOR_AZURE_URL=http://192.0.2.1:8003\n'
    'COORDINATOR_HOST_PORT=9002\n'
)


@pytest.fixture
def render(tmp_path):
    """Provide a function that renders the named Compose files and returns the raw text and the parsed result."""
    compose = shutil.which('docker-compose')
    assert compose is not None, 'docker-compose must be on PATH; the Dockerfile dev stage installs it'
    # The old system's Compose project is named after its folder, so the copy has that name too.
    project = tmp_path / 'youtube-whisperer'
    (project / '.devcontainer').mkdir(parents=True)
    for name in (PRODUCTION, DEV):
        shutil.copy2(ROOT / name, project / name)

    def run(*files, env=''):
        (project / '.env').write_text(env, encoding='utf-8')
        done = subprocess.run(
            [compose, *(argument for name in files for argument in ('-f', name)), 'config', '--format', 'json'],
            cwd=project, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
            timeout=RENDER_TIMEOUT_SECONDS,
            env={'PATH': os.environ['PATH'], 'HOME': str(tmp_path), 'TMPDIR': str(tmp_path), 'LC_ALL': 'C.UTF-8'},
        )
        assert done.returncode == 0, done.stderr
        return done.stdout, json.loads(done.stdout)

    return run


def test_the_service_gets_only_its_own_settings(render):
    """An .env that the old system used gives the container no key, path or host of that system."""
    text, config = render(PRODUCTION, env=OLD_ENV + NEW_ENV)
    assert 'leak-marker' not in text
    assert config['services']['app']['environment'] == {
        'COORDINATOR_DATABASE': '/var/lib/youtube-whisperer/coordinator.sqlite3',
        'COORDINATOR_COLLECTOR_URL': 'http://192.0.2.1:8000',
        'COORDINATOR_MAC_URL': '',
        'COORDINATOR_CUDA_URL': '',
        'COORDINATOR_AZURE_URL': 'http://192.0.2.1:8003',
    }
    [port] = config['services']['app']['ports']
    assert (port['published'], port['target']) == ('9002', 8000)


def test_the_service_cannot_touch_the_old_system(render):
    """The project, its containers and its storage are its own, also in a folder with the old project's name."""
    _, config = render(PRODUCTION)
    assert config['name'] == 'youtube-whisperer-coordinator'
    assert set(config['services']) == {'app'}
    app = config['services']['app']
    assert 'container_name' not in app
    assert app['build']['target'] == 'runtime'
    assert [port['published'] for port in app['ports']] == ['8002']
    assert [(volume['type'], volume['source']) for volume in app['volumes']] == [('volume', 'coordinator_db')]


def test_the_dev_container_has_its_own_storage_and_no_service_address(render):
    """No address of a real service and no production volume reaches the dev container."""
    text, config = render(PRODUCTION, DEV, env=OLD_ENV + NEW_ENV)
    assert 'leak-marker' not in text and '192.0.2.1' not in text
    assert config['name'] == 'youtube-whisperer-dev'
    app = config['services']['app']
    assert app['build']['target'] == 'dev'
    assert not app.get('ports')
    assert app['restart'] == 'no'
    assert set(app['environment']) == {'CLAUDE_CONFIG_DIR', 'CODEX_HOME'}
    # The workspace is bind-mounted, so only a volume over ./assets hides the old system's default media library.
    assert {(volume['source'], volume['target']) for volume in app['volumes']} == {
        ('dev_assets', '/workspaces/youtube-whisperer/assets'),
        ('dev_db', '/var/lib/youtube-whisperer'), ('dev_persist', '/home/ubuntu/persist'),
    }
