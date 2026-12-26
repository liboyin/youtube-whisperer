"""Decide whether an entry of a submission is acceptable, and what its job reserves (DESIGN "Submission").

Every check is syntactic. The coordinator sees neither YouTube nor the staging share, so a video that
does not exist and a file that is missing fail the job later. The URL rules are those of
``youtube-collector`` (its ``urls.py`` at ``ad7a973``), for a single video only. The path rules are those
of ``media-transcriber`` (its ``staging.py`` at ``4d0c7b8``).
"""

import re
from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from urllib.parse import parse_qs, urlsplit

from youtube_whisperer.config import Transcriber

__all__ = ['Entry', 'EntryRefusedError', 'Language', 'accept', 'media_path', 'srt_path', 'video_id', 'video_id_in_name']

_VIDEO_ID = re.compile(r'[A-Za-z0-9_-]{11}')
_FILE_OF_VIDEO = re.compile(r'([A-Za-z0-9_-]{11}) - ')
_YOUTUBE_HOSTS = frozenset({'youtube.com', 'www.youtube.com', 'm.youtube.com'})
_SHORT_HOST = 'youtu.be'


class EntryRefusedError(ValueError):
    """An entry that cannot become a job; the message is the reason that the user sees."""


class Language(StrEnum):
    """A source language that a job can name (decision D68)."""

    EN_US = 'en-US'
    ZH_CN = 'zh-CN'


@dataclass(frozen=True)
class Entry:
    """An acceptable entry. Exactly one of ``video_id`` and ``path`` is set.

    Attributes:
        language: The source language.
        transcriber: The transcriber that the user named.
        video_id: The YouTube video, for a video URL.
        path: The normalized path relative to the staging root, for a file on the share.
        ignore_captions: Whether the collector must not fetch captions, for a video only.
    """

    language: Language
    transcriber: Transcriber
    video_id: str | None = None
    path: str | None = None
    ignore_captions: bool = False


def accept(
    *, url: str | None, path: str | None, language: str, transcriber: str, ignore_captions: bool,
    available: Collection[Transcriber],
) -> Entry:
    """Turn the fields of an entry into an ``Entry``.

    Args:
        url: A video URL, or None.
        path: A media file relative to the staging root, or None.
        language: The source language.
        transcriber: The name of a transcriber.
        ignore_captions: Whether to skip the captions of YouTube.
        available: The transcribers that have an address.

    Raises:
        EntryRefusedError: If a field is invalid, or if the transcriber is not available.
    """
    if (url is None) == (path is None):
        raise EntryRefusedError('Give either a video URL or a file path, and not both')
    if path is not None and ignore_captions:
        raise EntryRefusedError('Ignoring captions applies to a video URL only')
    if language not in Language:
        raise EntryRefusedError(f'The language must be one of {", ".join(Language)}')
    if transcriber not in Transcriber:
        raise EntryRefusedError(f'The transcriber must be one of {", ".join(Transcriber)}')
    if transcriber not in available:
        raise EntryRefusedError(f'The transcriber {transcriber} has no configured address')
    return Entry(
        language=Language(language), transcriber=Transcriber(transcriber),
        video_id=None if url is None else video_id(url), path=None if path is None else media_path(path),
        ignore_captions=ignore_captions,
    )


def video_id(url: str) -> str:
    """Return the video that a URL names. Whitespace around the URL is ignored.

    A watch URL with a ``list`` parameter names the single video, as it does for the collector.

    Raises:
        EntryRefusedError: If the URL names no single video; the message says why.
    """
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        raise EntryRefusedError('The URL is malformed') from None
    if parts.scheme.lower() not in ('http', 'https'):
        raise EntryRefusedError('Only http and https URLs are supported')
    host = parts.netloc.lower()
    segments = parts.path.removesuffix('/').split('/')[1:]
    if host == _SHORT_HOST:
        return _checked_id(segments[0] if len(segments) == 1 else '')
    if host not in _YOUTUBE_HOSTS:
        raise EntryRefusedError('Only URLs of youtube.com, www.youtube.com, m.youtube.com and youtu.be are supported')
    match segments:
        case ['watch']:
            values = parse_qs(parts.query, keep_blank_values=True).get('v', [])
            return _checked_id(values[0] if len(values) == 1 else '')
        case ['shorts', name]:
            return _checked_id(name)
        case ['playlist']:
            raise EntryRefusedError('Playlists are not supported; submit each video on its own')
        case ['live', *_]:
            raise EntryRefusedError('Live stream URLs are not supported; submit the watch URL after the stream ends')
    raise EntryRefusedError('The URL does not name a single video')


def _checked_id(name: str) -> str:
    """Return a video ID after checking its form."""
    if not _VIDEO_ID.fullmatch(name):
        raise EntryRefusedError('The URL does not hold exactly one valid video ID')
    return name


def media_path(path: str) -> str:
    """Return a media path in the normalized form that the transcriber stores, such as ``a/b.mp4`` for ``a//./b.mp4``.

    Raises:
        EntryRefusedError: If the path is not a plain relative path to a media file.
    """
    if '\0' in path or '\\' in path:
        raise EntryRefusedError('A path cannot hold a NUL character or a backslash')
    relative = PurePosixPath(path)
    if relative.is_absolute():
        raise EntryRefusedError('A path must be relative to the staging root')
    if not relative.parts:
        raise EntryRefusedError('A path cannot be empty')
    # A hidden component also covers `..`.
    if any(part.startswith('.') for part in relative.parts):
        raise EntryRefusedError('A path cannot hold `..` or a hidden folder or file')
    if relative.suffix.lower() == '.srt':
        raise EntryRefusedError('A path must name a media file, not an SRT file')
    return str(relative)


def srt_path(path: str) -> str:
    """Return the SRT path that belongs to a normalized media path. Two media files can share one."""
    return str(PurePosixPath(path).with_suffix('.srt'))


def video_id_in_name(path: str) -> str | None:
    """Return the video whose published file a normalized path can be, or None.

    The collector publishes a single video at the staging root as ``<video ID> - <title>.mp4``. An
    ordinary name can have the same form, so the result only ever conflicts with a job for that video.
    """
    match = _FILE_OF_VIDEO.match(path)
    return match[1] if match is not None and '/' not in path else None
