"""Tests for the settings from the environment (DESIGN "Deployment of the coordinator")."""

from pathlib import Path

import pytest

import youtube_whisperer.config as testee

COLLECTOR = {'COORDINATOR_COLLECTOR_URL': 'http://collector.invalid:8000'}


def test_only_the_collector_is_required():
    """The defaults apply to everything else, and no transcriber is available."""
    settings = testee.Settings.from_environ(COLLECTOR)
    assert settings == testee.Settings(
        collector_url='http://collector.invalid:8000', transcriber_urls={},
        database=Path('/var/lib/youtube-whisperer/coordinator.sqlite3'), host='0.0.0.0', port=8000,
    )


def test_every_setting_is_read():
    """Each variable reaches its own field, and each transcriber keeps its own address."""
    settings = testee.Settings.from_environ({
        **COLLECTOR,
        'COORDINATOR_MAC_URL': 'http://192.0.2.1:8001',
        'COORDINATOR_CUDA_URL': 'http://192.0.2.2:8002',
        'COORDINATOR_AZURE_URL': 'http://192.0.2.3:8003',
        'COORDINATOR_DATABASE': '/owned/jobs.sqlite3',
        'COORDINATOR_HOST': '127.0.0.1',
        'COORDINATOR_PORT': '9000',
    })
    assert settings.transcriber_urls == {
        testee.Transcriber.MAC: 'http://192.0.2.1:8001',
        testee.Transcriber.CUDA: 'http://192.0.2.2:8002',
        testee.Transcriber.AZURE: 'http://192.0.2.3:8003',
    }
    assert (settings.database, settings.host, settings.port) == (Path('/owned/jobs.sqlite3'), '127.0.0.1', 9000)


def test_empty_values_count_as_unset():
    """Compose passes an unset variable as an empty string, which must not configure anything."""
    empty = dict.fromkeys((
        'COORDINATOR_MAC_URL', 'COORDINATOR_CUDA_URL', 'COORDINATOR_AZURE_URL', 'COORDINATOR_DATABASE',
        'COORDINATOR_HOST', 'COORDINATOR_PORT',
    ), '')
    assert testee.Settings.from_environ({**COLLECTOR, **empty}) == testee.Settings.from_environ(COLLECTOR)


@pytest.mark.parametrize('environ', [{}, {'COORDINATOR_COLLECTOR_URL': ''}], ids=['missing', 'empty'])
def test_a_missing_collector_is_an_error(environ):
    """Without the collector the coordinator cannot do its work, so it does not start."""
    with pytest.raises(testee.SettingsError, match='COORDINATOR_COLLECTOR_URL'):
        testee.Settings.from_environ(environ)


@pytest.mark.parametrize(('raw', 'expected'), [
    ('http://collector.invalid', 'http://collector.invalid'),
    ('https://collector.invalid/', 'https://collector.invalid'),
    ('HTTP://Collector.Invalid:8000/', 'http://collector.invalid:8000'),
    ('http://[2001:db8::1]:8000', 'http://[2001:db8::1]:8000'),
    ('http://192.0.2.1:65535', 'http://192.0.2.1:65535'),
    ('http://youtube_collector:8000', 'http://youtube_collector:8000'),
    ('http://mac', 'http://mac'),
])
def test_an_address_is_normalized(raw, expected):
    """A trailing slash and letter case do not matter, so that a path can be appended to every address."""
    assert testee.Settings.from_environ({'COORDINATOR_COLLECTOR_URL': raw}).collector_url == expected


@pytest.mark.parametrize('raw', [
    'collector.invalid:8000', 'ftp://collector.invalid', 'http://', 'http://collector.invalid/api',
    'http://collector.invalid?x=1', 'http://collector.invalid#x', 'http://collector.invalid:port',
    'http://collector.invalid:99999', 'http://collector.invalid:', 'http://[broken', ' http://collector.invalid',
    'http://collector.invalid\n', 'http://collec tor.invalid', 'http://user:owned-secret@collector.invalid',
    'http://<host>.invalid:8000', 'http://collector.invalid\\api', 'http://collector.invalid:0',
    'http://-collector.invalid', 'http://collector..invalid', 'http://192.0.2.999', 'http://192.0.2',
    'http://[fe80::1%eth 0]:8000', 'http://' + '.'.join(['a' * 63] * 4),
])
@pytest.mark.parametrize('name', [
    'COORDINATOR_COLLECTOR_URL', 'COORDINATOR_MAC_URL', 'COORDINATOR_CUDA_URL', 'COORDINATOR_AZURE_URL',
])
def test_a_malformed_address_is_refused_without_repeating_it(name, raw):
    """The message names the variable, and never its value, which could hold a password."""
    with pytest.raises(testee.SettingsError, match=name) as refused:
        testee.Settings.from_environ({**COLLECTOR, name: raw})
    assert '.invalid' not in str(refused.value) and 'owned-secret' not in str(refused.value)


@pytest.mark.parametrize('raw', ['http', '0', '65536', '-1', '80.5'])
def test_an_invalid_port_is_refused(raw):
    """Only an integer from 1 to 65535 is a port."""
    with pytest.raises(testee.SettingsError, match='COORDINATOR_PORT'):
        testee.Settings.from_environ({**COLLECTOR, 'COORDINATOR_PORT': raw})
