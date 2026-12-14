"""Native HLS downloader.

This downloader is used where ffmpeg's HTTP/TLS fingerprint is rejected or
where a playlist has to be decoded before ffmpeg can see it.  It keeps the
recoverable ``<show>.tmp.ts`` file until a bounded remux succeeds, so a killed
process or a network failure never discards recorded media.

Reliability contract:

* A segment is marked downloaded only after its complete body has been
  received and written.  Retries therefore cannot duplicate output.
* All requests have finite connect/read timeouts and a capped retry budget.
* Playlist URIs are resolved with :func:`urllib.parse.urljoin`, matching HLS
  semantics for relative, absolute, parent-path and query-string references.
* Exceptions in the worker thread are reported to the caller; a failed worker
  can never be mistaken for a completed recording.
"""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from urllib.parse import urljoin

import m3u8

from parameters import (
    CONTAINER,
    DEBUG,
    FFMPEG_PATH,
    FFMPEG_REMUX_TIMEOUT,
    FFMPEG_STALL_TIMEOUT,
    HLS_PLAYLIST_TIMEOUT,
    HLS_SEGMENT_TIMEOUT,
    HLS_STOP_DEADLINE,
    HTTP_CONNECT_TIMEOUT,
    HTTP_RETRY_ATTEMPTS,
    HTTP_RETRY_BASE_DELAY,
    HTTP_RETRY_MAX_DELAY,
    SEGMENT_TIME,
)
from streamonitor.downloaders.recording import remux, wait_for_capture
from streamonitor.downloaders.transport import (
    RetryPolicy,
    TransferCancelled,
    TransportError,
    fetch,
    redact_url,
)

_http_lib = None
if not _http_lib:
    try:
        import pycurl_requests as requests

        _http_lib = 'pycurl'
    except ImportError:
        pass
if not _http_lib:
    try:
        import requests

        _http_lib = 'requests'
    except ImportError:
        pass
if not _http_lib:
    raise ImportError("Please install requests or pycurl package to proceed")

# A live HLS window is small.  The hard cap only protects against a malformed
# playlist that keeps growing, which would otherwise leak memory forever.
_MAX_SEGMENT_HISTORY = 4096
_MIN_PLAYLIST_WAIT = 1.0
_MAX_PLAYLIST_WAIT = 10.0


def _retry_policy(read_timeout: float) -> RetryPolicy:
    return RetryPolicy(
        attempts=max(1, HTTP_RETRY_ATTEMPTS),
        timeout=(HTTP_CONNECT_TIMEOUT, read_timeout),
        base_delay=max(0.0, HTTP_RETRY_BASE_DELAY),
        max_delay=max(0.0, HTTP_RETRY_MAX_DELAY),
    )


def _prune_history(history: OrderedDict, current: set[str], cap: int = _MAX_SEGMENT_HISTORY) -> None:
    """Drop entries the current playlist window no longer contains.

    A valid live playlist only moves forward, so forgotten segments cannot
    reappear.  The hard cap additionally protects against a malformed playlist
    whose window keeps growing.
    """
    for known in list(history):
        if known not in current:
            del history[known]
    while len(history) > cap:
        history.popitem(last=False)


def _playlist_wait(playlist) -> float:
    """Wait for a live playlist to advance without hammering the server."""
    target_duration = getattr(playlist, 'target_duration', None)
    try:
        wait = float(target_duration)
    except (TypeError, ValueError):
        wait = _MIN_PLAYLIST_WAIT
    return min(_MAX_PLAYLIST_WAIT, max(_MIN_PLAYLIST_WAIT, wait))


class _Progress:
    """One show's committed media, shared by all its reconnect attempts."""

    def __init__(self):
        self.last: tuple[int, int] | None = None
        self.urls = OrderedDict()

    def pending(self, playlist, sequenced, url):
        epoch = playlist.discontinuity_sequence or 0
        if not sequenced:
            _prune_history(self.urls, {urljoin(url, s.uri) for s in playlist.segments if s.uri})
        for segment in playlist.segments:
            epoch += int(bool(segment.discontinuity))
            # LL-HLS can list parts before the full segment has a URI. Wait
            # for it rather than fetching the playlist and committing its sequence.
            if not segment.uri:
                continue
            key = (epoch, segment.media_sequence) if sequenced else None
            media = urljoin(url, segment.uri)
            if key is not None:
                if (
                    self.last is not None
                    and key <= self.last
                    and (playlist.discontinuity_sequence is not None or key[1] <= self.last[1])
                ):
                    continue
            elif self.urls.get(media) == epoch:
                continue
            init = urljoin(url, segment.init_section.uri) if segment.init_section else None
            yield media, init, epoch, key


def _remux(self, tmpfilename, filename):
    return remux(
        tmpfilename,
        filename,
        ffmpeg=FFMPEG_PATH,
        timeout=FFMPEG_REMUX_TIMEOUT,
        logger=self.logger,
        segment_time=SEGMENT_TIME,
        debug=DEBUG,
    )


def getVideoNativeHLS(self, url, filename, m3u_processor=None):
    self.stopDownloadFlag = False
    cancel = threading.Event()
    tmpfilename = filename[: -len('.' + CONTAINER)] + '.tmp.ts'
    session = requests.Session()
    error = False
    progress = getattr(self, '_hls_history', None)
    if progress is None:
        self._hls_history = progress = _Progress()

    playlist_policy = _retry_policy(HLS_PLAYLIST_TIMEOUT)
    segment_policy = _retry_policy(HLS_SEGMENT_TIMEOUT)

    def fetch_playlist():
        body = fetch(
            session,
            url,
            headers=self.headers,
            cookies=self.cookies,
            policy=playlist_policy,
            cancel=cancel,
            logger=self.logger,
        )
        try:
            content = body.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise TransportError(f'playlist is not valid UTF-8: {exc}', url=url) from exc
        if m3u_processor:
            content = m3u_processor(content)
            if not content:
                raise TransportError('playlist decoder returned no content', url=url)
        try:
            return m3u8.loads(content), '#EXT-X-MEDIA-SEQUENCE:' in content
        except Exception as exc:  # noqa: BLE001 - malformed playlist
            raise TransportError(f'malformed playlist: {exc}', url=url) from exc

    def execute():
        nonlocal error
        last_init = None
        last_progress = time.monotonic()
        try:
            with open(tmpfilename, 'xb') as outfile:
                while not cancel.is_set():
                    playlist, sequenced = fetch_playlist()
                    if cancel.is_set():
                        return
                    if not playlist.segments:
                        # An empty live playlist means the show is over.
                        return

                    advanced = False
                    for chunk_url, init, epoch, key in progress.pending(playlist, sequenced, url):
                        if cancel.is_set():
                            return
                        self.debug('Downloading ' + redact_url(chunk_url))
                        # Buffer the complete body first: a retry must never
                        # append a partial segment to the output twice.
                        header = b''
                        if init and init != last_init:
                            header = fetch(
                                session,
                                init,
                                headers=self.headers,
                                cookies=self.cookies,
                                policy=segment_policy,
                                cancel=cancel,
                                logger=self.logger,
                            )
                        body = fetch(
                            session,
                            chunk_url,
                            headers=self.headers,
                            cookies=self.cookies,
                            policy=segment_policy,
                            cancel=cancel,
                            logger=self.logger,
                        )
                        if cancel.is_set():
                            return
                        try:
                            if header:
                                outfile.write(header)
                            outfile.write(body)
                            outfile.flush()
                        except OSError as exc:
                            raise TransportError(f'could not write segment: {exc}', url=chunk_url) from exc
                        last_init = init
                        if key is not None:
                            progress.last = key
                        else:
                            progress.urls[chunk_url] = epoch
                        advanced = True
                        last_progress = time.monotonic()

                    if playlist.is_endlist:
                        return
                    if not advanced:
                        if FFMPEG_STALL_TIMEOUT and time.monotonic() - last_progress >= FFMPEG_STALL_TIMEOUT:
                            raise TransportError('playlist stopped advancing', url=url)
                        if cancel.wait(_playlist_wait(playlist)):
                            return
        except TransferCancelled:
            # A requested stop is not an error.  Whatever was written stays in
            # the temp file and is finalized below.
            pass
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            error = True
            if isinstance(exc, TransportError):
                self.logger.error(f'HLS download failed: {exc}')
            else:
                self.logger.exception(f'HLS download failed: {exc}')

    def terminate():
        cancel.set()
        self.stopDownloadFlag = True

    process = threading.Thread(target=execute, name=f'HLS-{getattr(self, "username", "recording")}', daemon=True)
    self.stopDownload = terminate
    still_alive = False
    try:
        if not getattr(self, 'running', True) or os.path.exists(tmpfilename):
            return False
        process.start()
        still_alive = not wait_for_capture(process, cancel, HLS_STOP_DEADLINE)
        if still_alive:
            error = True
            self.logger.error(
                f'HLS downloader did not stop within {HLS_STOP_DEADLINE}s; '
                f'keeping {os.path.basename(tmpfilename)} for recovery'
            )
    finally:
        self.stopDownload = None
        close = getattr(session, 'close', None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001 - cleanup must not mask the result
                pass

    if still_alive:
        return False

    if not os.path.exists(tmpfilename):
        return False

    if os.path.getsize(tmpfilename) == 0:
        try:
            os.remove(tmpfilename)
        except OSError:
            pass
        return False

    return _remux(self, tmpfilename, filename) and not error
