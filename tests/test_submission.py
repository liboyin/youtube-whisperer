"""Tests for the submission rules (DESIGN "Submission")."""

import pytest

import youtube_whisperer.submission as testee
from youtube_whisperer.config import Transcriber

VIDEO = 'dQw4w9WgXcQ'


def accept(**fields):
    """Accept an entry with valid defaults, so that a test names only the field that it is about."""
    values = {
        'url': f'https://youtu.be/{VIDEO}', 'path': None, 'language': 'en-US', 'transcriber': 'mac',
        'ignore_captions': False, 'available': {Transcriber.MAC, Transcriber.AZURE},
    }
    return testee.accept(**{**values, **fields})


def test_a_video_entry_keeps_every_choice():
    """The video, the language, the transcriber and the caption option reach the entry."""
    assert accept(language='zh-CN', transcriber='azure', ignore_captions=True) == testee.Entry(
        language=testee.Language.ZH_CN, transcriber=Transcriber.AZURE, video_id=VIDEO, ignore_captions=True,
    )


def test_a_file_entry_holds_the_normalized_path():
    """A path is stored as the transcriber stores it."""
    assert accept(url=None, path='a//./b.mp4') == testee.Entry(
        language=testee.Language.EN_US, transcriber=Transcriber.MAC, path='a/b.mp4',
    )


@pytest.mark.parametrize(('fields', 'reason'), [
    ({'path': 'a.mp4'}, 'either a video URL or a file path'),
    ({'url': None}, 'either a video URL or a file path'),
    ({'url': None, 'path': 'a.mp4', 'ignore_captions': True}, 'video URL only'),
    ({'language': 'en'}, 'en-US, zh-CN'),
    ({'language': 'en-us'}, 'en-US, zh-CN'),
    ({'transcriber': 'whisper'}, 'mac, cuda, azure'),
    ({'transcriber': 'cuda'}, 'cuda has no configured address'),
], ids=['both-sources', 'no-source', 'captions-of-a-file', 'short-language', 'language-case', 'unknown-transcriber',
        'unavailable-transcriber'])
def test_an_unacceptable_entry_is_refused_with_its_reason(fields, reason):
    """There is no default for the language or the transcriber, and no replacement for a missing machine."""
    with pytest.raises(testee.EntryRefusedError, match=reason):
        accept(**fields)


@pytest.mark.parametrize('url', [
    f'https://youtu.be/{VIDEO}', f'http://youtu.be/{VIDEO}/', f'https://www.youtube.com/watch?v={VIDEO}',
    f'https://m.youtube.com/watch?v={VIDEO}&list=PL123&t=5s', f'https://youtube.com/shorts/{VIDEO}',
    f'HTTPS://WWW.YouTube.com/watch?v={VIDEO}#here', f'  https://youtu.be/{VIDEO}\n',
])
def test_video_id_accepts_each_form_of_a_single_video(url):
    """Every form gives the same video, so two forms of one video conflict with each other."""
    assert testee.video_id(url) == VIDEO


@pytest.mark.parametrize(('url', 'reason'), [
    ('https://www.youtube.com/playlist?list=PL123', 'Playlists'),
    (f'https://www.youtube.com/live/{VIDEO}', 'Live stream'),
    ('https://www.youtube.com/@channel', 'single video'),
    ('https://www.youtube.com/channel/UC123/videos', 'single video'),
    ('https://www.youtube.com/', 'single video'),
    ('https://www.youtube.com/watch', 'exactly one valid video ID'),
    (f'https://www.youtube.com/watch?v={VIDEO}&v=aaaaaaaaaaa', 'exactly one valid video ID'),
    ('https://www.youtube.com/watch?v=short', 'exactly one valid video ID'),
    (f'https://youtu.be/{VIDEO}/more', 'exactly one valid video ID'),
    ('https://youtu.be/', 'exactly one valid video ID'),
    (f'https://example.invalid/watch?v={VIDEO}', 'Only URLs of'),
    (f'https://www.youtube.com:444/watch?v={VIDEO}', 'Only URLs of'),
    (f'https://user@www.youtube.com/watch?v={VIDEO}', 'Only URLs of'),
    (f'ftp://youtu.be/{VIDEO}', 'http and https'),
    (VIDEO, 'http and https'),
    ('https://[broken', 'malformed'),
])
def test_video_id_refuses_everything_else(url, reason):
    """The collector would refuse the URL, or would expand it into more than one video."""
    with pytest.raises(testee.EntryRefusedError, match=reason):
        testee.video_id(url)


@pytest.mark.parametrize(('path', 'normalized'), [
    ('a.mp4', 'a.mp4'), ('./a.mp4', 'a.mp4'), ('show//s1/./e1.mkv', 'show/s1/e1.mkv'), ('a/b/', 'a/b'),
    ('-dash.mp4', '-dash.mp4'), ('日本 a.b.mp4', '日本 a.b.mp4'),
])
def test_media_path_normalizes(path, normalized):
    """Two spellings of one path become equal."""
    assert testee.media_path(path) == normalized


@pytest.mark.parametrize(('path', 'reason'), [
    ('', 'empty'), ('.', 'empty'), ('/a.mp4', 'relative'), ('../a.mp4', 'hidden'), ('a/../b.mp4', 'hidden'),
    ('.staging-x/a.mp4', 'hidden'), ('a/.b.mp4', 'hidden'), ('a\\b.mp4', 'backslash'), ('a\0.mp4', 'NUL'),
    ('a.srt', 'SRT'), ('a.SRT', 'SRT'),
])
def test_media_path_refuses_what_the_transcriber_refuses(path, reason):
    """Such a path would fail at the transcriber, so it fails at once."""
    with pytest.raises(testee.EntryRefusedError, match=reason):
        testee.media_path(path)


def test_two_media_files_can_share_one_srt():
    """The suffix does not matter, and only the last one is replaced."""
    assert testee.srt_path('a/clip.mp4') == testee.srt_path('a/clip.wav') == 'a/clip.srt'
    assert testee.srt_path('a/clip.part1.mp4') == 'a/clip.part1.srt'


@pytest.mark.parametrize(('path', 'expected'), [
    (f'{VIDEO} - Title.mp4', VIDEO), ('MyRecording - Part 1.mp4', 'MyRecording'), (f'list/{VIDEO} - Title.mp4', None),
    (f'{VIDEO}.mp4', None), (f'{VIDEO}-Title.mp4', None), ('short - Title.mp4', None),
])
def test_video_id_in_name_reads_a_file_at_the_root_only(path, expected):
    """Only the staging root holds the files of single videos, and an ordinary name can look like one."""
    assert testee.video_id_in_name(path) == expected
