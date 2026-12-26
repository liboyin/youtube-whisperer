"""Coordinator settings from the environment (DESIGN "Deployment of the coordinator").

This is the only module that reads the environment. Every other component takes explicit
parameters, so tests never depend on the process environment.
"""

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Self
from urllib.parse import urlsplit

__all__ = ['DEFAULT_DATABASE', 'Settings', 'SettingsError', 'Transcriber']

# A host name as DNS and Docker use it. Docker's service names may hold underscores.
_HOST_NAME = re.compile(r'(?!-)[a-z0-9_-]{1,63}(?<!-)(?:\.(?!-)[a-z0-9_-]{1,63}(?<!-))*\.?', re.ASCII)

DEFAULT_DATABASE = Path('/var/lib/youtube-whisperer/coordinator.sqlite3')


class SettingsError(ValueError):
    """Raised when an environment variable is missing or invalid; the message names it."""


class Transcriber(StrEnum):
    """A transcriber that a job can name (decision D65). There is no default and no fallback."""

    MAC = 'mac'
    CUDA = 'cuda'
    AZURE = 'azure'


@dataclass(frozen=True)
class Settings:
    """The coordinator's settings.

    Attributes:
        collector_url: The base URL of the collector (``COORDINATOR_COLLECTOR_URL``, required).
        transcriber_urls: The base URL of each transcriber that has one (``COORDINATOR_MAC_URL``,
            ``COORDINATOR_CUDA_URL`` and ``COORDINATOR_AZURE_URL``). A transcriber that is not in
            the mapping is not available, so a job that names it is refused.
        database: The SQLite file on the named volume (``COORDINATOR_DATABASE``).
        host: The address that the HTTP server binds (``COORDINATOR_HOST``).
        port: The HTTP port inside the container (``COORDINATOR_PORT``).
    """

    collector_url: str
    transcriber_urls: Mapping[Transcriber, str] = field(default_factory=dict)
    database: Path = DEFAULT_DATABASE
    host: str = '0.0.0.0'
    port: int = 8000

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> Self:
        """Read the settings. An empty variable counts as unset and takes its default.

        Raises:
            SettingsError: If the collector's address is missing, or if any value is invalid.
        """
        collector_url = _base_url(environ, 'COORDINATOR_COLLECTOR_URL')
        if collector_url is None:
            raise SettingsError('COORDINATOR_COLLECTOR_URL must hold the address of the collector')
        transcriber_urls = {}
        for transcriber in Transcriber:
            url = _base_url(environ, f'COORDINATOR_{transcriber.name}_URL')
            if url is not None:
                transcriber_urls[transcriber] = url
        return cls(
            collector_url=collector_url,
            transcriber_urls=transcriber_urls,
            database=Path(environ.get('COORDINATOR_DATABASE') or DEFAULT_DATABASE),
            host=environ.get('COORDINATOR_HOST') or '0.0.0.0',
            port=_port(environ.get('COORDINATOR_PORT') or '8000'),
        )


def _base_url(environ: Mapping[str, str], name: str) -> str | None:
    """Return a service's base URL without a trailing slash, or None when it is unset.

    Only the form is checked, without a name lookup, because a service that is down must not stop the
    coordinator. The message does not repeat the value, which could hold a password.

    Raises:
        SettingsError: If the value is not ``http://host[:port]`` or its HTTPS form.
    """
    raw = environ.get(name, '')
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        parts = None
    # Rebuilding the address from its host and port rejects credentials, a path, a query, a
    # fragment, surrounding spaces and an empty port in one comparison.
    if parts is not None and parts.scheme in ('http', 'https') and _is_host(parts.hostname or '') and port != 0:
        host = f'[{parts.hostname}]' if ':' in (parts.hostname or '') else parts.hostname
        address = f'{parts.scheme}://{host}' + ('' if port is None else f':{port}')
        if raw.removesuffix('/').lower() == address and ' ' not in raw:
            return address
    raise SettingsError(f'{name} must be a plain address, such as http://192.0.2.1:8000')


def _is_host(host: str) -> bool:
    """Return whether a host is an IP address or a well-formed name, so that a placeholder is refused."""
    if len(host) <= 253 and _HOST_NAME.fullmatch(host) and not host.rstrip('.').rsplit('.', 1)[-1].isdigit():
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _port(raw: str) -> int:
    """Parse a TCP port.

    Raises:
        SettingsError: If the value is not an integer from 1 to 65535.
    """
    try:
        port = int(raw)
    except ValueError:
        raise SettingsError(f'COORDINATOR_PORT must be an integer, got {raw!r}') from None
    if not 1 <= port <= 65535:
        raise SettingsError(f'COORDINATOR_PORT must be from 1 to 65535, got {raw!r}')
    return port
