"""Finding a YouTube video and downloading its audio, with yt-dlp.

This used to be pytubefix. In December 2026 YouTube changed its player script
and pytubefix, newest version included, could no longer read it, which broke
every client that needs it. The one that doesn't, ANDROID_VR, was refused as a
bot or answered 403: 0 of 18 downloads worked, against 8 of 8 with yt-dlp.

If songs stop playing again, the first thing to try is a newer yt-dlp. YouTube
changes often, and a release usually follows within days.

yt-dlp runs parts of YouTube's player script to get a working URL, which needs
a JavaScript runtime. The Node that comes with nodejs-wheel-binaries is used, so
the system doesn't need one. No account or cookies are involved.
"""
import glob
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import nodejs_wheel
from yt_dlp import YoutubeDL
from yt_dlp.utils import YoutubeDLError

_log = logging.getLogger(__name__)

ATTEMPTS = 2
RETRY_DELAY = 1.0
# Some songs also come in surround sound, at a higher bitrate that would win.
FORMAT = ('bestaudio[ext=m4a][audio_channels<=2]/bestaudio[audio_channels<=2]/'
          'bestaudio')
NODE = str(Path(nodejs_wheel.__file__).parent / 'bin' / 'node')

# These say something about the video rather than about how we asked for it, so
# asking again won't help.
_TERMINAL = re.compile(r"private|members[- ]only|not available in your country|"
                       r"confirm your age|age[- ]restricted|removed|terminated|"
                       r"Unsupported URL|Incomplete YouTube ID", re.I)


class NoPlayableStream(Exception):
    """YouTube wouldn't give us this video's audio. The message says why."""


@dataclass
class Video:
    """A video that YouTube has agreed to serve."""
    video_id: str
    watch_url: str
    title: str
    author: str
    length: int  # seconds
    thumbnail_url: str
    info: dict = field(repr=False)  # what yt-dlp needs to download it


class _Quiet:
    """Sends yt-dlp's console output to the log, where it's off by default."""

    def debug(self, message):
        _log.debug("%s", message)

    info = warning = error = debug


def _downloader(path: str | None = None, **extra) -> YoutubeDL:
    options = {
        'format': FORMAT,
        'js_runtimes': {'node': {'path': NODE}},
        'noplaylist': True,
        'logger': _Quiet(),
        'noprogress': True,
        'socket_timeout': 15,
        **extra,
    }
    if path is not None:
        # % is special in yt-dlp's templates
        options.update(outtmpl=path.replace('%', '%%'), overwrites=True,
                       continuedl=False)
    return YoutubeDL(options)


def _reason(error: Exception) -> str:
    """yt-dlp's explanation without colour codes, prefix and bug-report plea."""
    text = re.sub(r'\x1b\[[0-9;]*m', '', str(error))
    text = re.sub(r'^ERROR:\s*(?:\[[^\]]+\]\s*[\w-]+:\s*)?', '', text)
    return re.split(r'; please report|\. Use --cookies', text)[0].strip()


def search(query: str, limit: int = 5) -> list[dict]:
    """The best matches as {'title', 'url'}, best first. Blocks for a second."""
    try:
        with _downloader(extract_flat=True) as ydl:
            found = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
    except YoutubeDLError as exc:
        raise NoPlayableStream(f"YouTube search failed: {_reason(exc)}") from exc
    return [{'title': entry.get('title') or 'Unknown title',
             'url': f"https://www.youtube.com/watch?v={entry['id']}"}
            for entry in found.get('entries') or []
            if entry.get('live_status') not in ('is_live', 'is_upcoming')]


def open_video(url: str) -> Video:
    """Look a video up. Takes a few seconds and blocks: call it in a thread."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with _downloader() as ydl:
                info = ydl.extract_info(url, download=False)
            break
        except YoutubeDLError as exc:
            reason = _reason(exc)
            if attempt == ATTEMPTS or _TERMINAL.search(reason):
                _log.warning("Couldn't open %s: %s", url, reason)
                raise NoPlayableStream(reason) from exc
            _log.info("Trying %s again: %s", url, reason)
            time.sleep(RETRY_DELAY)

    if 'entries' in info:
        raise NoPlayableStream("that's a playlist or channel, not a video")
    if info.get('live_status') in ('is_live', 'is_upcoming'):
        # a live stream has no end, so the download wouldn't either
        raise NoPlayableStream("live streams aren't supported")

    return Video(
        video_id=info['id'],
        watch_url=info.get('webpage_url') or url,
        title=info.get('title') or 'Unknown title',
        author=info.get('uploader') or info.get('channel') or 'Unknown artist',
        length=int(info.get('duration') or 0),
        thumbnail_url=info.get('thumbnail'),
        info=info,
    )


def fetch_audio(video: Video, path: str) -> Video:
    """Download `video`'s audio to `path`. Blocking; call it in a thread.

    Returns the handle the bytes actually came from, which may not be the one
    passed in: a song can sit in the queue for hours before it plays and the
    download URL expires, so a refused download is worth opening it afresh.

    Leaves no half-written file behind on failure.
    """
    try:
        _download(video, path)
        return video
    except YoutubeDLError as exc:
        _log.info("Reopening %s, it wouldn't download: %s",
                  video.watch_url, _reason(exc))

    fresh = open_video(video.watch_url)
    try:
        _download(fresh, path)
    except YoutubeDLError as exc:
        raise NoPlayableStream(_reason(exc)) from exc
    return fresh


def _download(video: Video, path: str) -> None:
    try:
        with _downloader(path) as ydl:
            ydl.process_ie_result(dict(video.info), download=True)
        if not os.path.exists(path) or not os.path.getsize(path):
            raise YoutubeDLError("the download came back empty")
    except Exception:
        # the file itself, and yt-dlp's .part and .ytdl leftovers
        for leftover in glob.glob(glob.escape(path) + '*'):
            try:
                os.remove(leftover)
            except OSError:
                _log.debug("Couldn't clear %s", leftover)
        raise
